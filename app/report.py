"""Excel report (openpyxl) with matplotlib charts. Every text cell is formula-injection safe."""
from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
from openpyxl import Workbook  # noqa: E402
from openpyxl.cell import WriteOnlyCell  # noqa: E402
from openpyxl.drawing.image import Image as XLImage  # noqa: E402
from openpyxl.styles import Font, PatternFill  # noqa: E402
from openpyxl.utils import get_column_letter  # noqa: E402

from .engine import ISSUE_LABELS, ISSUE_TYPES, Result  # noqa: E402
from .loaders import safe_text  # noqa: E402

BLUE, ORANGE, RED, GREY, INK, INK2 = "#257de0", "#f47230", "#ec4647", "#b9b9b9", "#191919", "#666666"
HEADER_FILL = PatternFill("solid", fgColor="00404E")
HEADER_FONT = Font(bold=True, color="FFFFFF")
MONEY = '#,##0.00;[Red]-#,##0.00'
MONEY_COLS = {"order_total", "charged", "difference", "amount", "sales", "median_day_sales",
              "charge_amount", "fee", "payout_total"}
SHEET_NAMES = {t: ISSUE_LABELS[t][:31] for t in ISSUE_TYPES}


def _cell(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    if isinstance(v, pd.Timestamp):
        return v.to_pydatetime()
    if isinstance(v, (int, float, datetime)):
        return v
    if hasattr(v, "item"):  # numpy scalar
        return v.item()
    return safe_text(v)


def _style_axes(ax):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GREY)
    ax.tick_params(colors=INK2, labelsize=8)
    ax.grid(axis="y", color="#ececec", linewidth=0.8)
    ax.set_axisbelow(True)


def _png(fig) -> io.BytesIO:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf


def chart_daily_sales(res: Result) -> io.BytesIO:
    d = res.daily
    fig, ax = plt.subplots(figsize=(8, 3.2))
    colors = [ORANGE if a else BLUE for a in d["anomaly"]]
    ax.bar(d["day"], d["sales"], color=colors, width=0.8, edgecolor="white", linewidth=1)
    for _, r in d[d["anomaly"]].iterrows():
        ax.annotate(f"{r['day']:%b %d}\n${r['sales']:,.0f}", (r["day"], r["sales"]), xytext=(0, 4),
                    textcoords="offset points", ha="center", fontsize=8, color=INK)
    ax.axhline(d["sales"].median(), color=INK2, linewidth=1, linestyle="--")
    ax.text(d["day"].iloc[0], d["sales"].median(), " typical day", va="bottom", fontsize=8, color=INK2)
    ax.set_title("Daily sales (paid orders) - orange = anomalous day", loc="left", fontsize=10, color=INK)
    ax.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("${x:,.0f}"))
    _style_axes(ax)
    fig.autofmt_xdate()
    return _png(fig)


def chart_issues(res: Result) -> io.BytesIO:
    labels = [ISSUE_LABELS[t] for t in ISSUE_TYPES][::-1]
    vals = [len(res.issues[t]) for t in ISSUE_TYPES][::-1]
    fig, ax = plt.subplots(figsize=(6, 3.2))
    ax.barh(labels, vals, color=BLUE, height=0.6)
    for i, v in enumerate(vals):
        ax.text(v + 0.1, i, str(v), va="center", fontsize=8, color=INK)
    ax.set_title("Issues found by type", loc="left", fontsize=10, color=INK)
    _style_axes(ax)
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color="#ececec")
    return _png(fig)


def chart_payouts(res: Result) -> io.BytesIO:
    p = res.payouts.sort_values("payout_date")
    cmap = {"matched": BLUE, "missing": RED, "in_transit": GREY}
    fig, ax = plt.subplots(figsize=(8, 3.2))
    ax.bar(p["payout_date"], p["payout_total"], color=[cmap[s] for s in p["status"]], width=0.8,
           edgecolor="white", linewidth=1)
    for _, r in p[p["status"] == "missing"].iterrows():
        ax.annotate(f"missing\n${r['payout_total']:,.0f}", (r["payout_date"], r["payout_total"]), xytext=(0, 4),
                    textcoords="offset points", ha="center", fontsize=8, color=INK)
    handles = [plt.Rectangle((0, 0), 1, 1, color=c) for c in cmap.values()]
    ax.legend(handles, ["reached bank", "missing in bank", "in transit"], frameon=False, fontsize=8, loc="upper left")
    ax.set_title("Processor payouts vs bank deposits", loc="left", fontsize=10, color=INK)
    ax.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("${x:,.0f}"))
    _style_axes(ax)
    fig.autofmt_xdate()
    return _png(fig)


def _hdr(ws, text):
    c = WriteOnlyCell(ws, value=text)
    c.fill, c.font = HEADER_FILL, HEADER_FONT
    return c


def _write_table(ws, rows: list[dict], empty_msg: str = "No issues of this type."):
    """Write-only (streaming) sheet: header + filter + frozen first row + money formats."""
    if not rows:
        c = WriteOnlyCell(ws, value=empty_msg)
        c.font = Font(italic=True, color="666666")
        ws.append([c])
        return
    cols = [c for c in rows[0].keys() if c != "key"]
    for j, c in enumerate(cols, 1):
        width = max([len(str(c))] + [len(str(_cell(r.get(c)) or "")) for r in rows[:200]])
        ws.column_dimensions[get_column_letter(j)].width = min(max(10, width + 2), 70)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(rows) + 1}"
    ws.append([_hdr(ws, c.replace("_", " ").title()) for c in cols])
    for r in rows:
        out = []
        for c in cols:
            cell = WriteOnlyCell(ws, value=_cell(r.get(c)))
            if c in MONEY_COLS:
                cell.number_format = MONEY
            elif isinstance(cell.value, datetime):
                cell.number_format = "yyyy-mm-dd hh:mm"
            out.append(cell)
        ws.append(out)


def build_report(res: Result, path: Path, company: str = "Sunset Trail Outfitters") -> Path:
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Summary")
    t = res.totals
    for col, w in zip("ABCD", (34, 14, 16, 4)):
        ws.column_dimensions[col].width = w
    title = WriteOnlyCell(ws, value=safe_text(f"{company} - payment reconciliation {t['period']}"))
    title.font = Font(bold=True, size=14)
    note = WriteOnlyCell(ws, value="Generated automatically. Every figure is computed by the reconciliation engine.")
    note.font = Font(italic=True, color="666666")
    ws.append([title])
    ws.append([note])
    ws.append([])
    kpis = [
        ("Orders (all statuses)", t["orders"], None), ("Paid orders", t["paid_orders"], None),
        ("Gross sales", t["gross_sales"], MONEY), ("Card charges", t["charges"], None),
        ("Charged total", t["charged_total"], MONEY), ("Processor fees", t["processor_fees"], MONEY),
        ("Refunds total", t["refunds_total"], MONEY), ("Orders matched to a charge", t["orders_matched"], None),
        ("Match rate %", t["match_rate_pct"], "0.0"), ("Payouts", t["payouts"], None),
        ("Payouts total", t["payouts_total"], MONEY), ("Payouts found in bank", t["payouts_matched_in_bank"], None),
        ("Payouts in transit", t["payouts_in_transit"], None), ("Issues found", t["issues_total"], None),
        ("Amount at risk", t["amount_at_risk_total"], MONEY),
    ]
    ws.append([_hdr(ws, "Metric"), _hdr(ws, "Value")])
    for k, v, fmt in kpis:
        cell = WriteOnlyCell(ws, value=v)
        if fmt:
            cell.number_format = fmt
        ws.append([k, cell])
    ws.append([])
    ws.append([_hdr(ws, "Issue type (one sheet each)"), _hdr(ws, "Count"), _hdr(ws, "Amount at risk")])
    for typ in ISSUE_TYPES:
        cell = WriteOnlyCell(ws, value=t["amount_at_risk_by_type"].get(typ))
        cell.number_format = MONEY
        ws.append([ISSUE_LABELS[typ], len(res.issues[typ]), cell])
    ws.add_image(XLImage(chart_daily_sales(res)), "F2")
    ws.add_image(XLImage(chart_payouts(res)), "F20")
    ws.add_image(XLImage(chart_issues(res)), "F38")

    for typ in ISSUE_TYPES:
        _write_table(wb.create_sheet(SHEET_NAMES[typ]), res.issues[typ])
    _write_table(wb.create_sheet("Matched orders"), res.matches, empty_msg="No matches.")
    pay_rows = res.payouts.rename(columns={"payout_total": "amount"}).to_dict("records")
    _write_table(wb.create_sheet("Payouts"), pay_rows, empty_msg="No payouts.")
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path
