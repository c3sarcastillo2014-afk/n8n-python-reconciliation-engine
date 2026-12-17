"""Reconciliation rules on tiny hand-made exports."""
from app.engine import reconcile
from app.loaders import load_bank, load_orders, load_stripe

ORDERS = b"""Name,Created at,Billing Name,Total,Financial Status
#1,2026-11-02 10:00,Ana Lopez,100.00,paid
#2,2026-11-02 11:00,Bob Stone,50.00,paid
#3,2026-11-03 09:00,Carla Diaz,80.00,paid
#4,2026-11-03 12:00,Dan Wu,30.00,paid
#5,2026-11-03 13:00,Eve Park,40.00,pending
"""
# ch_1 ok (typo in name), ch_2 charged 55 instead of 50, ch_3 ok + ch_3b duplicate,
# order #4 never charged, ch_x charge with no order, re_1 refund of a charge we don't know
STRIPE = b"""id,Type,Source,Amount,Fee,Net,Created (UTC),Customer Name,Automatic Payout ID,Automatic Payout Effective At
ch_1,charge,ch_1,100.00,3.20,96.80,2026-11-02 16:00:30,Ana Lopes,po_1,2026-11-04
ch_2,charge,ch_2,55.00,1.90,53.10,2026-11-02 17:01:00,Bob Stone,po_1,2026-11-04
ch_3,charge,ch_3,80.00,2.62,77.38,2026-11-03 15:00:10,Carla Diaz,po_2,2026-11-05
ch_3b,charge,ch_3b,80.00,2.62,77.38,2026-11-03 15:04:00,CARLA DIAZ,po_2,2026-11-05
ch_x,charge,ch_x,70.00,2.33,67.67,2026-11-03 20:00:00,Zed Unknown,po_2,2026-11-05
re_1,refund,ch_zzz,-20.00,0.00,-20.00,2026-11-03 21:00:00,Someone Else,po_2,2026-11-05
"""
# po_1 = 149.90 arrives, po_2 = 202.43 never arrives
BANK = b"""Posting Date;Description;Amount
11/04/2026;STRIPE TRANSFER;$149.90
11/10/2026;RENT;($900.00)
"""


def run():
    return reconcile(load_orders(ORDERS), load_stripe(STRIPE), load_bank(BANK))


def keys(res, t):
    return sorted(i["key"] for i in res.issues[t])


def test_amount_mismatch_is_reported_with_difference():
    res = run()
    assert keys(res, "amount_mismatch") == ["#2"]
    assert res.issues["amount_mismatch"][0]["difference"] == 5.0


def test_typo_name_still_matches():
    res = run()
    assert any(m["order_id"] == "#1" and m["charge_id"] == "ch_1" for m in res.matches)


def test_order_without_charge_ignores_pending_orders():
    assert keys(run(), "order_without_charge") == ["#4"]


def test_duplicate_charge_pairs_both_ids():
    assert keys(run(), "duplicate_charge") == ["ch_3|ch_3b"]


def test_charge_without_order():
    assert keys(run(), "charge_without_order") == ["ch_x"]


def test_refund_without_order():
    assert keys(run(), "refund_without_order") == ["re_1"]


def test_payout_missing_in_bank():
    res = run()
    assert keys(res, "payout_missing_in_bank") == ["po_2"]
    assert res.totals["payouts_matched_in_bank"] == 1


def test_totals_are_consistent():
    t = run().totals
    assert t["paid_orders"] == 4
    assert t["issues_by_type"]["amount_mismatch"] == 1
    assert t["issues_total"] == sum(t["issues_by_type"].values())


def test_same_name_different_amount_low_similarity_is_not_forced():
    orders = b"Name,Created at,Billing Name,Total\n#9,2026-11-02 10:00,Maria Gomez,100.00\n"
    stripe = (b"id,Type,Amount,Created (UTC),Customer Name,Automatic Payout ID\n"
              b"ch_9,charge,140.00,2026-11-02 10:01,Mario Gomes,po_9\n")
    bank = b"Date,Description,Amount\n2026-11-04,X,1.00\n"
    res = reconcile(load_orders(orders), load_stripe(stripe), load_bank(bank))
    # different amount AND imperfect name: never pair them (no invented mismatch)
    assert keys(res, "amount_mismatch") == []
    assert keys(res, "order_without_charge") == ["#9"]
    assert keys(res, "charge_without_order") == ["ch_9"]
