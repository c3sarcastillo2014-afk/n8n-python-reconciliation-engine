"""Reconciliation rules: order -> charge -> payout -> bank deposit.

There is no shared id between the order export and the payment processor, so
orders and charges are paired by amount + date window + fuzzy customer name.
All numbers in the result are computed here; the AI layer only writes prose.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

import pandas as pd
from rapidfuzz import fuzz

ISSUE_TYPES = [
    "charge_without_order",
    "order_without_charge",
    "amount_mismatch",
    "duplicate_charge",
    "payout_missing_in_bank",
    "refund_without_order",
    "anomalous_sales_day",
]
ISSUE_LABELS = {
    "charge_without_order": "Charge without order",
    "order_without_charge": "Order without charge",
    "amount_mismatch": "Amount mismatch",
    "duplicate_charge": "Duplicate charge",
    "payout_missing_in_bank": "Payout missing in bank",
    "refund_without_order": "Refund without order",
    "anomalous_sales_day": "Anomalous sales day",
}


@dataclass
class Config:
    window_before_h: float = 2.0      # charge may be stamped slightly before the order
    window_after_h: float = 48.0      # ... or up to 2 days after
    name_min: float = 80.0            # min fuzzy score to consider a pair
    name_strict: float = 90.0         # min fuzzy score when amounts differ
    amount_tol: float = 0.01
    dup_window_h: float = 24.0
    bank_before_d: int = 1
    bank_after_d: int = 5
    transit_days: int = 2         # payouts this close to the statement end are 'in transit'
    z_threshold: float = 3.5          # robust (MAD) z-score
    paid_statuses: tuple = ("paid", "partially_refunded", "partially refunded", "refunded", "authorized")


@dataclass
class Result:
    issues: dict = field(default_factory=lambda: {t: [] for t in ISSUE_TYPES})
    matches: list = field(default_factory=list)
    daily: pd.DataFrame | None = None
    payouts: pd.DataFrame | None = None
    totals: dict = field(default_factory=dict)


def _name_score(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return max(fuzz.token_sort_ratio(a, b), fuzz.ratio(a, b))


def _block(name_key: str) -> str:
    """Cheap blocking key (first letter of first and last word) so we only fuzzy-compare plausible names."""
    parts = name_key.split()
    return (parts[0][0] + parts[-1][0]) if parts else ""


def match_orders_to_charges(orders: pd.DataFrame, charges: pd.DataFrame, cfg: Config):
    """Return list of (order_idx, charge_idx, name_score) chosen greedily by score.

    Candidates = same amount (to the cent) OR same name block, inside the date window.
    """
    by_amount: dict[int, list] = {}
    by_block: dict[str, list] = {}
    rows = list(zip(charges.index, charges["created"], charges["amount"], charges["name_key"]))
    for ci, ct, amt, nk in rows:
        by_amount.setdefault(int(round(amt * 100)), []).append((ci, ct, amt, nk))
        by_block.setdefault(_block(nk), []).append((ci, ct, amt, nk))
    before = pd.Timedelta(hours=cfg.window_before_h)
    after = pd.Timedelta(hours=cfg.window_after_h)
    edges = []
    for oi, ot, total, onk in zip(orders.index, orders["created_at"], orders["total"], orders["name_key"]):
        lo, hi = ot - before, ot + after
        seen = set()
        for ci, ct, amt, cnk in itertools.chain(by_amount.get(int(round(total * 100)), ()), by_block.get(_block(onk), ())):
            if ci in seen or ct < lo or ct > hi:
                continue
            seen.add(ci)
            ns = _name_score(onk, cnk)
            if ns < cfg.name_min:
                continue
            same_amount = abs(total - amt) <= cfg.amount_tol
            if not same_amount and ns < cfg.name_strict:
                continue
            hours = abs((ct - ot).total_seconds()) / 3600
            edges.append((ns + (50 if same_amount else 0) - hours * 0.2, oi, ci, ns))
    edges.sort(key=lambda e: -e[0])
    used_o, used_c, chosen = set(), set(), []
    for score, oi, ci, ns in edges:
        if oi in used_o or ci in used_c:
            continue
        used_o.add(oi)
        used_c.add(ci)
        chosen.append((oi, ci, ns))
    return chosen


def reconcile(orders: pd.DataFrame, stripe: pd.DataFrame, bank: pd.DataFrame, cfg: Config | None = None) -> Result:
    cfg = cfg or Config()
    res = Result()
    iss = res.issues

    paid = orders[orders["status"].isin(cfg.paid_statuses)]
    charges = stripe[stripe["type"].isin(["charge", "payment"])]
    refunds = stripe[stripe["type"].isin(["refund", "payment_refund"])]

    # 1) order <-> charge
    chosen = match_orders_to_charges(paid, charges, cfg)
    matched_o = {oi for oi, _, _ in chosen}
    matched_c = {ci for _, ci, _ in chosen}
    charge_to_order = {}
    for oi, ci, ns in chosen:
        o, c = paid.loc[oi], charges.loc[ci]
        charge_to_order[c["txn_id"]] = o["order_id"]
        diff = round(c["amount"] - o["total"], 2)
        res.matches.append({
            "order_id": o["order_id"], "order_date": o["created_at"], "order_customer": o["customer_name"],
            "order_total": o["total"], "charge_id": c["txn_id"], "charge_date": c["created"],
            "charge_customer": c["customer_name"], "charge_amount": c["amount"], "fee": c["fee"],
            "name_score": round(ns, 1), "difference": diff, "payout_id": c["payout_id"],
        })
        if abs(diff) > cfg.amount_tol:
            iss["amount_mismatch"].append({
                "key": o["order_id"], "order_id": o["order_id"], "charge_id": c["txn_id"],
                "customer": o["customer_name"], "order_total": o["total"], "charged": c["amount"],
                "difference": diff, "explanation": f"Order total {o['total']:.2f} but card was charged {c['amount']:.2f} ({diff:+.2f}).",
            })

    for oi, o in paid.iterrows():
        if oi not in matched_o:
            iss["order_without_charge"].append({
                "key": o["order_id"], "order_id": o["order_id"], "order_date": o["created_at"],
                "customer": o["customer_name"], "order_total": o["total"],
                "explanation": "Order is marked paid but no matching card charge was found within 48h.",
            })

    # 2) unmatched charges: duplicate or orphan
    same_amount: dict[int, list] = {}
    for cj, amt in zip(charges.index, charges["amount"]):
        same_amount.setdefault(int(round(amt * 100)), []).append(cj)
    for ci in charges.index.difference(list(matched_c)):
        c = charges.loc[ci]
        twin = None
        for cj in same_amount.get(int(round(c["amount"] * 100)), []):
            if cj == ci:
                continue
            d = charges.loc[cj]
            if abs((d["created"] - c["created"]).total_seconds()) > cfg.dup_window_h * 3600:
                continue
            if _name_score(c["name_key"], d["name_key"]) >= cfg.name_strict:
                if twin is None or cj in matched_c:
                    twin = cj
        if twin is not None:
            d = charges.loc[twin]
            pair = sorted([c["txn_id"], d["txn_id"]])
            iss["duplicate_charge"].append({
                "key": "|".join(pair), "charge_id": c["txn_id"], "duplicate_of": d["txn_id"],
                "customer": c["customer_name"], "amount": c["amount"], "charge_date": c["created"],
                "order_id": charge_to_order.get(d["txn_id"], ""),
                "explanation": f"Same customer and amount charged twice within {cfg.dup_window_h:.0f}h; only one order exists.",
            })
        else:
            iss["charge_without_order"].append({
                "key": c["txn_id"], "charge_id": c["txn_id"], "charge_date": c["created"],
                "customer": c["customer_name"], "amount": c["amount"],
                "explanation": "Card charge with no order of the same customer/amount around that date.",
            })
    # a duplicate pair may be reported from both sides only when neither is matched; keep one
    seen, dedup = set(), []
    for it in iss["duplicate_charge"]:
        if it["key"] not in seen:
            seen.add(it["key"])
            dedup.append(it)
    iss["duplicate_charge"] = dedup

    # 3) refunds
    for _, r in refunds.iterrows():
        if r["source"] not in charge_to_order:
            iss["refund_without_order"].append({
                "key": r["txn_id"], "refund_id": r["txn_id"], "source_charge": r["source"],
                "refund_date": r["created"], "customer": r["customer_name"], "amount": r["amount"],
                "explanation": "Refund points to a charge that is not linked to any order in this period.",
            })

    # 4) payouts -> bank
    pay = stripe[stripe["payout_id"].astype(bool)].groupby("payout_id").agg(
        payout_total=("net", "sum"), payout_date=("payout_date", "max"), txns=("txn_id", "count")
    ).reset_index()
    pay["payout_total"] = pay["payout_total"].round(2)
    deposits = bank[bank["amount"] > 0].copy()
    bank_end = bank["date"].max()
    pay_edges = []
    for pi, p in pay.iterrows():
        pdate = p["payout_date"]
        for bi, b in deposits.iterrows():
            if abs(b["amount"] - p["payout_total"]) > cfg.amount_tol:
                continue
            if pd.isna(pdate):
                days = 0
            else:
                days = (b["date"].normalize() - pdate.normalize()).days
                if days < -cfg.bank_before_d or days > cfg.bank_after_d:
                    continue
            stripe_word = "stripe" in b["description"].lower()
            pay_edges.append((abs(days) - (2 if stripe_word else 0), pi, bi))
    pay_edges.sort()
    used_p, used_b, pay_match = set(), set(), {}
    for _, pi, bi in pay_edges:
        if pi in used_p or bi in used_b:
            continue
        used_p.add(pi)
        used_b.add(bi)
        pay_match[pi] = bi
    pay["bank_date"] = None
    pay["bank_row"] = None
    pay["status"] = "matched"
    for pi, p in pay.iterrows():
        if pi in pay_match:
            b = deposits.loc[pay_match[pi]]
            pay.at[pi, "bank_date"] = b["date"]
            pay.at[pi, "bank_row"] = int(b["bank_row"])
            continue
        if pd.notna(p["payout_date"]) and p["payout_date"].normalize() + pd.Timedelta(days=cfg.transit_days) > bank_end:
            pay.at[pi, "status"] = "in_transit"
            continue
        pay.at[pi, "status"] = "missing"
        iss["payout_missing_in_bank"].append({
            "key": p["payout_id"], "payout_id": p["payout_id"], "payout_date": p["payout_date"],
            "amount": p["payout_total"], "transactions": int(p["txns"]),
            "explanation": f"Payout of {p['payout_total']:.2f} never reached the bank account (no deposit of that amount within {cfg.bank_after_d} days).",
        })
    res.payouts = pay

    # 5) anomalous days (robust z-score on daily gross sales of paid orders)
    daily = paid.groupby(paid["created_at"].dt.normalize()).agg(sales=("total", "sum"), orders=("order_id", "count"))
    daily = daily.reset_index().rename(columns={"created_at": "day"})
    med = daily["sales"].median()
    mad = (daily["sales"] - med).abs().median()
    std = daily["sales"].std(ddof=0) or 1.0
    daily["z"] = ((daily["sales"] - daily["sales"].mean()) / std).round(2)
    daily["robust_z"] = (0.6745 * (daily["sales"] - med) / mad).round(2) if mad else 0.0
    daily["anomaly"] = daily["robust_z"].abs() > cfg.z_threshold
    for _, d in daily[daily["anomaly"]].iterrows():
        kind = "spike" if d["robust_z"] > 0 else "drop"
        iss["anomalous_sales_day"].append({
            "key": d["day"].strftime("%Y-%m-%d"), "day": d["day"], "sales": round(d["sales"], 2),
            "orders": int(d["orders"]), "median_day_sales": round(med, 2), "robust_z": d["robust_z"],
            "explanation": f"Sales {kind}: {d['sales']:.2f} vs a typical day of {med:.2f} (robust z = {d['robust_z']}).",
        })
    res.daily = daily

    # 6) totals (the only numbers the AI may quote)
    amount_fields = {"amount_mismatch": "difference", "order_without_charge": "order_total",
                     "charge_without_order": "amount", "duplicate_charge": "amount",
                     "payout_missing_in_bank": "amount", "refund_without_order": "amount"}
    at_risk = {t: round(sum(abs(i[f]) for i in iss[t]), 2) for t, f in amount_fields.items()}
    matched_bank = pay[pay["status"] == "matched"]["payout_total"].sum()
    period_start = orders["created_at"].min()
    res.totals = {
        "period": period_start.strftime("%Y-%m") if pd.notna(period_start) else "",
        "currency": "USD",
        "orders": int(len(orders)),
        "paid_orders": int(len(paid)),
        "gross_sales": round(float(paid["total"].sum()), 2),
        "charges": int(len(charges)),
        "charged_total": round(float(charges["amount"].sum()), 2),
        "processor_fees": round(float(charges["fee"].sum()), 2),
        "refunds": int(len(refunds)),
        "refunds_total": round(float(-refunds["amount"].sum()), 2),
        "orders_matched": int(len(chosen)),
        "match_rate_pct": round(100 * len(chosen) / max(len(paid), 1), 1),
        "payouts": int(len(pay)),
        "payouts_total": round(float(pay["payout_total"].sum()), 2),
        "payouts_matched_in_bank": int((pay["status"] == "matched").sum()),
        "payouts_in_transit": int((pay["status"] == "in_transit").sum()),
        "bank_deposits_matched_total": round(float(matched_bank), 2),
        "issues_total": int(sum(len(v) for v in iss.values())),
        "issues_by_type": {t: len(iss[t]) for t in ISSUE_TYPES},
        "amount_at_risk_by_type": at_risk,
        "amount_at_risk_total": round(sum(at_risk.values()), 2),
        "anomalous_days": [i["key"] for i in iss["anomalous_sales_day"]],
        "rows_skipped": {
            "orders": int(orders.attrs.get("skipped_rows", 0)),
            "payments": int(stripe.attrs.get("skipped_rows", 0)),
            "bank": int(bank.attrs.get("skipped_rows", 0)),
        },
    }
    return res


def issue_keys(res: Result) -> dict:
    return {t: sorted(i["key"] for i in res.issues[t]) for t in ISSUE_TYPES}
