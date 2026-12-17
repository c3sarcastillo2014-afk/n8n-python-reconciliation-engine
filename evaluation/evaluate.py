"""Compare engine output with truth.json: recall (coverage) and precision per issue type.

    python -m evaluation.evaluate --seeds 7 21 42
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.engine import ISSUE_TYPES, issue_keys, reconcile
from app.loaders import load_bank, load_orders, load_stripe
from generator.generate import generate

AMOUNT_TYPES = {"charge_without_order", "order_without_charge", "amount_mismatch",
                "duplicate_charge", "payout_missing_in_bank", "refund_without_order"}


def evaluate_dir(d: Path) -> dict:
    truth = json.loads((d / "truth.json").read_text())["issues"]
    res = reconcile(load_orders((d / "orders.csv").read_bytes()),
                    load_stripe((d / "payments.csv").read_bytes()),
                    load_bank((d / "bank.csv").read_bytes()))
    found = issue_keys(res)
    rows = {}
    for t in ISSUE_TYPES:
        exp, got = set(truth.get(t, [])), set(found[t])
        rows[t] = {"expected": len(exp), "found": len(got & exp), "invented": sorted(got - exp), "missed": sorted(exp - got)}
    exp_n = sum(r["expected"] for r in rows.values())
    hit_n = sum(r["found"] for r in rows.values())
    inv_n = sum(len(r["invented"]) for r in rows.values())
    return {
        "expected": exp_n, "found": hit_n, "invented": inv_n,
        "invented_amount_issues": sum(len(rows[t]["invented"]) for t in AMOUNT_TYPES),
        "recall_pct": round(100 * hit_n / max(exp_n, 1), 1),
        "precision_pct": round(100 * hit_n / max(hit_n + inv_n, 1), 1),
        "by_type": rows,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, nargs="+", default=[7, 21, 42])
    ap.add_argument("--month", default="2026-11")
    ap.add_argument("--out", default="data")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    results = {}
    for s in a.seeds:
        d = Path(a.out) / f"seed{s}"
        generate(s, a.month, d)
        results[s] = evaluate_dir(d)
    if a.json:
        print(json.dumps(results, indent=2, default=str))
        return
    print("| seed | expected | found | invented | invented (amount types) | recall | precision |")
    print("|---|---|---|---|---|---|---|")
    for s, r in results.items():
        print(f"| {s} | {r['expected']} | {r['found']} | {r['invented']} | {r['invented_amount_issues']} | {r['recall_pct']}% | {r['precision_pct']}% |")
    for s, r in results.items():
        for t, row in r["by_type"].items():
            if row["missed"] or row["invented"]:
                print(f"seed {s} {t}: missed={row['missed']} invented={row['invented']}")


if __name__ == "__main__":
    main()
