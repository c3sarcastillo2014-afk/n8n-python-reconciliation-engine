"""Generate one month of fake, messy exports for "Sunset Trail Outfitters" (a fictional US web shop).

Writes orders.csv (Shopify-style), payments.csv (Stripe balance-style), bank.csv (semicolon bank
statement) and truth.json with every issue injected on purpose.

    python -m generator.generate --seed 7 --month 2026-11 --out data/seed7
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import string
from datetime import date, datetime, timedelta
from pathlib import Path

from faker import Faker

COUNTS = {  # injected issues per month
    "order_without_charge": 5,
    "amount_mismatch": 5,
    "charge_without_order": 4,
    "duplicate_charge": 4,
    "refund_without_order": 3,
    "payout_missing_in_bank": 3,
    "anomalous_sales_day": 2,
}


def _rid(rng, prefix, n=14):
    return prefix + "".join(rng.choices(string.ascii_letters + string.digits, k=n))


def _typo(rng, name):
    """Realistic billing-name noise: dropped/swapped letter, case, middle initial."""
    first, last = name.split(" ", 1)
    kind = rng.choice(["drop", "swap", "case", "initial", "double"])
    if kind == "drop" and len(last) > 4:
        i = rng.randrange(1, len(last) - 1)
        last = last[:i] + last[i + 1:]
    elif kind == "swap" and len(last) > 4:
        i = rng.randrange(1, len(last) - 2)
        last = last[:i] + last[i + 1] + last[i] + last[i + 2:]
    elif kind == "case":
        return f"  {first.upper()} {last.upper()} "
    elif kind == "initial":
        return f"{first} {rng.choice(string.ascii_uppercase)}. {last}"
    elif kind == "double" and len(first) > 3:
        i = rng.randrange(1, len(first) - 1)
        first = first[:i] + first[i] + first[i:]
    return f"{first} {last}"


def _fmt_order_date(rng, dt):
    return rng.choice([
        lambda d: d.strftime("%Y-%m-%d %H:%M:%S -0600"),
        lambda d: d.strftime("%m/%d/%Y %H:%M"),
        lambda d: d.strftime("%b %d, %Y %I:%M %p"),
        lambda d: d.strftime("%Y-%m-%dT%H:%M:%S"),
    ])(dt)


def _fmt_money(rng, v):
    return rng.choice([f"{v:.2f}", f"${v:,.2f}", f"{v:,.2f}", f"USD {v:.2f}"])


def generate(seed: int, month: str, out: Path, n_base_per_day: int = 10) -> dict:
    rng = random.Random(seed)
    fake = Faker("en_US")
    fake.seed_instance(seed)
    y, m = map(int, month.split("-"))
    start = date(y, m, 1)
    days = [(start + timedelta(days=i)) for i in range(31) if (start + timedelta(days=i)).month == m]

    customers = list({f"{fake.first_name()} {fake.last_name()}" for _ in range(400)})
    rng.shuffle(customers)
    customers = customers[:260]
    truth = {k: [] for k in COUNTS}

    spike_days = sorted(rng.sample(days[3:-3], COUNTS["anomalous_sales_day"]))
    truth["anomalous_sales_day"] = [d.isoformat() for d in spike_days]

    # ---- orders (all local time; the shop is in Austin, timestamps exported as UTC-6) ----
    orders = []
    num = 1001
    for d in days:
        n = n_base_per_day + rng.randint(-3, 3)
        if d in spike_days:
            n = n * 3 + rng.randint(5, 10)
        for _ in range(n):
            dt = datetime(d.year, d.month, d.day, rng.randint(7, 22), rng.randint(0, 59), rng.randint(0, 59))
            name = rng.choice(customers)
            total = round(rng.uniform(18, 260), 2)
            orders.append({"order_id": f"#{num}", "dt": dt, "name": name, "total": total, "status": "paid"})
            num += 1
    # non-paid orders (noise, NOT issues)
    for o in rng.sample(orders, 7):
        o["status"] = rng.choice(["pending", "voided"])

    # ---- charges ----
    charges = []
    paid = [o for o in orders if o["status"] == "paid"]
    for o in paid:
        cdt = o["dt"] + timedelta(seconds=rng.randint(2, 120))
        if rng.random() < 0.05:  # delayed capture
            cdt = o["dt"] + timedelta(hours=rng.randint(3, 30))
        bill = _typo(rng, o["name"]) if rng.random() < 0.3 else o["name"]
        charges.append({"id": _rid(rng, "ch_"), "type": "charge", "dt": cdt, "name": bill,
                        "amount": o["total"], "order": o["order_id"], "source": ""})

    by_order = {c["order"]: c for c in charges}
    pool = [o for o in paid if o["dt"].date() not in spike_days]
    picked = rng.sample(pool, COUNTS["order_without_charge"] + COUNTS["amount_mismatch"] + COUNTS["duplicate_charge"] + 8)
    owc = picked[:5]
    mism = picked[5:10]
    dups = picked[10:14]
    partial_refunds = picked[14:]

    for o in owc:
        charges.remove(by_order[o["order_id"]])
        truth["order_without_charge"].append(o["order_id"])
    for o in mism:
        c = by_order[o["order_id"]]
        delta = round(rng.choice([-1, 1]) * rng.uniform(3, 25), 2)
        c["amount"] = round(c["amount"] + delta, 2)
        truth["amount_mismatch"].append(o["order_id"])
    for o in dups:
        c = by_order[o["order_id"]]
        d = dict(c, id=_rid(rng, "ch_"), dt=c["dt"] + timedelta(minutes=rng.randint(1, 9)))
        charges.append(d)
        truth["duplicate_charge"].append("|".join(sorted([c["id"], d["id"]])))
    strangers = ["Evelyn Marsh", "Tobias Quill", "=HYPERLINK(\"http://example.invalid\",\"click\")", "Harper Lindqvist"]
    for name in strangers[: COUNTS["charge_without_order"]]:
        d = rng.choice([x for x in days if x not in spike_days])
        cid = _rid(rng, "ch_")
        charges.append({"id": cid, "type": "charge", "name": name, "amount": round(rng.uniform(30, 240), 2),
                        "dt": datetime(d.year, d.month, d.day, rng.randint(8, 21), rng.randint(0, 59)),
                        "order": None, "source": ""})
        truth["charge_without_order"].append(cid)

    # refunds: legit partial refunds + orphan refunds
    for o in partial_refunds:
        c = by_order[o["order_id"]]
        amt = round(rng.uniform(5, c["amount"] * 0.5), 2)
        charges.append({"id": _rid(rng, "re_"), "type": "refund", "dt": c["dt"] + timedelta(days=rng.randint(1, 6)),
                        "name": c["name"], "amount": -amt, "order": None, "source": c["id"]})
    for _ in range(COUNTS["refund_without_order"]):
        d = rng.choice(days[5:])
        rid = _rid(rng, "re_")
        charges.append({"id": rid, "type": "refund", "dt": datetime(d.year, d.month, d.day, rng.randint(9, 18), 0),
                        "name": f"{fake.first_name()} {fake.last_name()}", "amount": -round(rng.uniform(20, 150), 2),
                        "order": None, "source": _rid(rng, "ch_")})
        truth["refund_without_order"].append(rid)

    # fees, net, daily payouts (all txns of day D are paid out on D+2)
    payouts = {}
    for c in charges:
        c["fee"] = round(c["amount"] * 0.029 + 0.30, 2) if c["type"] == "charge" else 0.0
        c["net"] = round(c["amount"] - c["fee"], 2)
        pday = c["dt"].date() + timedelta(days=2)
        if pday not in payouts:
            payouts[pday] = {"id": _rid(rng, "po_"), "date": pday, "total": 0.0}
        payouts[pday]["total"] = round(payouts[pday]["total"] + c["net"], 2)
        c["payout"] = payouts[pday]["id"]
        c["payout_date"] = pday

    # ---- bank statement ----
    last_day = days[-1] + timedelta(days=4)
    in_window = [p for p in payouts.values() if p["date"] <= last_day - timedelta(days=4)]
    missing = rng.sample(sorted(in_window, key=lambda p: p["date"]), COUNTS["payout_missing_in_bank"])
    truth["payout_missing_in_bank"] = [p["id"] for p in missing]
    bank = []
    for p in payouts.values():
        if p in missing:
            continue
        bd = p["date"] + timedelta(days=rng.choice([0, 1, 1, 2]))
        if bd <= last_day:
            bank.append({"date": bd, "desc": f"STRIPE TRANSFER ST-{rng.randint(100000, 999999)}", "amount": p["total"]})
    noise = [("ACH DEBIT RENT - EASTSIDE PROPERTIES", -4200.00), ("PAYROLL GUSTO", -9875.40),
             ("SHIPPO LABELS", -612.85), ("WIRE IN - WHOLESALE ORDER RIVERBEND CO", 1850.00),
             ("AMEX AUTOPAY", -2310.12), ("INTEREST PAYMENT", 3.41)]
    for desc, amt in noise:
        d = rng.choice(days)
        bank.append({"date": d, "desc": desc, "amount": amt})
    bank.sort(key=lambda r: r["date"])

    # ---- write messy files ----
    out.mkdir(parents=True, exist_ok=True)
    order_rows = []
    for o in orders:
        order_rows.append({
            "Name": o["order_id"], "Created at": _fmt_order_date(rng, o["dt"]),
            "Billing Name": o["name"] if rng.random() > 0.1 else "  " + o["name"].lower() + " ",
            "Email": f"{o['name'].split()[0].lower()}.{o['name'].split()[-1].lower()}@example.com",
            "Financial Status": o["status"], "Total": _fmt_money(rng, o["total"]),
            "Currency": rng.choice(["USD", "usd", "USD", "US$"]),
        })
    order_rows += rng.sample(order_rows, 3)  # exact duplicate export lines
    rng.shuffle(order_rows)
    with open(out / "orders.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(order_rows[0]))
        w.writeheader()
        w.writerows(order_rows)

    stripe_rows = []
    for c in sorted(charges, key=lambda c: c["dt"]):
        utc = c["dt"] + timedelta(hours=6)
        created = str(int((utc - datetime(1970, 1, 1)).total_seconds())) if rng.random() < 0.2 else utc.strftime("%Y-%m-%d %H:%M:%S")
        stripe_rows.append({
            "id": c["id"], "Type": c["type"], "Source": c["source"] or c["id"],
            "Amount": f"{c['amount']:.2f}", "Fee": f"{c['fee']:.2f}", "Net": f"{c['net']:.2f}",
            "Currency": "usd", "Created (UTC)": created, "Customer Name": c["name"],
            "Automatic Payout ID": c["payout"], "Automatic Payout Effective At": c["payout_date"].isoformat(),
        })
    stripe_rows += rng.sample(stripe_rows, 2)  # same transaction exported twice
    with open(out / "payments.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(stripe_rows[0]))
        w.writeheader()
        w.writerows(stripe_rows)

    with open(out / "bank.csv", "w", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Posting Date", "Description", "Amount"])
        for r in bank:
            w.writerow([r["date"].strftime("%m/%d/%Y"), r["desc"], f"${r['amount']:,.2f}" if r["amount"] > 0 else f"(${-r['amount']:,.2f})"])

    meta = {"seed": seed, "month": month, "company": "Sunset Trail Outfitters (fictional)",
            "orders": len(orders), "charges_and_refunds": len(charges), "payouts": len(payouts),
            "issues_total": sum(len(v) for v in truth.values()), "issues": truth}
    (out / "truth.json").write_text(json.dumps(meta, indent=2))
    return meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--month", default="2026-11")
    ap.add_argument("--out", default="data/seed7")
    a = ap.parse_args()
    meta = generate(a.seed, a.month, Path(a.out))
    print(json.dumps({k: v for k, v in meta.items() if k != "issues"}, indent=2))


if __name__ == "__main__":
    main()
