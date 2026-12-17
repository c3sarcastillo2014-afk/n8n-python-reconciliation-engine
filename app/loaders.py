"""Load messy CSV exports (orders, Stripe balance, bank) into clean DataFrames."""
from __future__ import annotations

import io
import re
import unicodedata
from datetime import datetime, timezone

import pandas as pd
from dateutil import parser as dtparser


class BadFileError(ValueError):
    """Raised when an uploaded file cannot be used. The message is shown to the uploader."""


# canonical column -> accepted header aliases (compared after normalising case/spaces/punctuation)
ORDER_COLUMNS = {
    "order_id": ["name", "order id", "order", "order number", "order no", "order_id", "id"],
    "created_at": ["created at", "order date", "date", "created", "processed at", "created_at"],
    "customer_name": ["billing name", "customer name", "customer", "buyer", "shipping name"],
    "email": ["email", "customer email", "e-mail"],
    "total": ["total", "order total", "total price", "amount", "grand total"],
    "currency": ["currency", "currency code"],
    "status": ["financial status", "payment status", "status"],
}
ORDER_REQUIRED = ["order_id", "created_at", "customer_name", "total"]

STRIPE_COLUMNS = {
    "txn_id": ["id", "balance transaction id", "transaction id", "txn id"],
    "type": ["type", "reporting category", "transaction type"],
    "created": ["created (utc)", "created", "created utc", "date", "created at"],
    "amount": ["amount", "gross", "gross amount"],
    "fee": ["fee", "fees", "stripe fee"],
    "net": ["net", "net amount"],
    "currency": ["currency"],
    "customer_name": ["customer name", "billing name", "card name", "customer", "name"],
    "source": ["source", "source id", "charge id", "source charge"],
    "payout_id": ["automatic payout id", "payout id", "payout"],
    "payout_date": ["automatic payout effective at", "payout date", "payout effective at", "available on"],
}
STRIPE_REQUIRED = ["txn_id", "type", "created", "amount", "customer_name", "payout_id"]

BANK_COLUMNS = {
    "date": ["date", "posting date", "transaction date", "posted date", "booking date"],
    "description": ["description", "memo", "details", "narrative", "payee"],
    "amount": ["amount", "credit", "deposit", "value"],
}
BANK_REQUIRED = ["date", "description", "amount"]

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _norm_header(h: str) -> str:
    h = str(h).replace("\ufeff", "").strip().lower()
    h = re.sub(r"[_\-]+", " ", h)
    return re.sub(r"\s+", " ", h)


def read_csv_bytes(data: bytes, label: str, nrows: int | None = None) -> pd.DataFrame:
    if not data or not data.strip():
        raise BadFileError(f"The {label} file is empty.")
    text = None
    if nrows:  # quick validation: only look at the first rows
        data = data[: 256 * 1024]
        data = data[: data.rfind(b"\n") + 1] or data
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if "\x00" in text[:4096]:
        raise BadFileError(f"The {label} file looks binary, not a CSV export.")
    first = text.splitlines()[0] if text.splitlines() else ""
    # pick the separator that splits the header line the most
    sep = max([",", ";", "\t", "|"], key=lambda s: first.count(s))
    if first.count(sep) == 0:
        raise BadFileError(f"The {label} file has a single column; expected a CSV export with headers.")
    try:
        df = pd.read_csv(io.StringIO(text), sep=sep, dtype=str, keep_default_na=False, skipinitialspace=True, nrows=nrows)
    except Exception as exc:  # pandas parser errors
        raise BadFileError(f"The {label} file could not be parsed as CSV ({type(exc).__name__}).") from exc
    if df.empty:
        raise BadFileError(f"The {label} file has headers but no rows.")
    return df


def map_columns(df: pd.DataFrame, spec: dict, required: list, label: str) -> pd.DataFrame:
    headers = {_norm_header(c): c for c in df.columns}
    out = {}
    used = set()
    for canon, aliases in spec.items():
        for alias in aliases + [canon.replace("_", " ")]:
            src = headers.get(alias)
            if src is not None and src not in used:
                out[canon] = df[src]
                used.add(src)
                break
    missing = [c for c in required if c not in out]
    if missing:
        raise BadFileError(
            f"The {label} file is missing required columns: {', '.join(missing)}. "
            f"Columns found: {', '.join(map(str, df.columns))}."
        )
    res = pd.DataFrame(out)
    for canon in spec:
        if canon not in res:
            res[canon] = ""
    return res


_AMOUNT_JUNK = re.compile(r"[^0-9,.\-]")


def parse_amount(v) -> float | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    if "-" in s:
        neg = True
    s = _AMOUNT_JUNK.sub("", s).replace("-", "")
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):  # 1.234,56
            s = s.replace(".", "").replace(",", ".")
        else:  # 1,234.56
            s = s.replace(",", "")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = s.replace(",", ".") if len(tail) in (1, 2) and head.count(",") == 0 else s.replace(",", "")
    try:
        val = round(float(s), 2)
    except ValueError:
        return None
    return -val if neg else val


def parse_date(v) -> pd.Timestamp | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{9,11}(\.\d+)?", s):  # unix seconds
        return pd.Timestamp(datetime.fromtimestamp(float(s), tz=timezone.utc).replace(tzinfo=None))
    try:
        d = dtparser.parse(s, dayfirst=False)
    except (ValueError, OverflowError):
        return None
    if d.tzinfo is not None:  # keep the wall-clock time the export shows
        d = d.replace(tzinfo=None)
    return pd.Timestamp(d)


def norm_name(v) -> str:
    s = unicodedata.normalize("NFKD", str(v or "")).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z ]+", " ", s).lower()
    s = re.sub(r"\b(mr|mrs|ms|dr|jr|sr|md|phd|dds)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_currency(v) -> str:
    s = re.sub(r"[^A-Za-z$]", "", str(v or "")).upper()
    if s in ("", "$", "US$", "USD", "US"):
        return "USD"
    return s[:3]


def safe_text(v) -> str:
    """Neutralise spreadsheet formula injection (cells starting with = + - @)."""
    s = "" if v is None else str(v)
    if s and s[0] in _FORMULA_START:
        return "'" + s
    return s


def load_orders(data: bytes) -> pd.DataFrame:
    df = map_columns(read_csv_bytes(data, "orders"), ORDER_COLUMNS, ORDER_REQUIRED, "orders")
    df = df.drop_duplicates()
    df["order_id"] = df["order_id"].astype(str).str.strip()
    df["created_at"] = df["created_at"].map(parse_date)
    df["total"] = df["total"].map(parse_amount)
    df["currency"] = df["currency"].map(norm_currency)
    df["status"] = df["status"].astype(str).str.strip().str.lower().replace("", "paid")
    df["customer_name"] = df["customer_name"].astype(str).str.strip()
    df["name_key"] = df["customer_name"].map(norm_name)
    bad = df["created_at"].isna() | df["total"].isna() | (df["order_id"] == "")
    df = df[~bad].drop_duplicates(subset=["order_id"]).reset_index(drop=True)
    if df.empty:
        raise BadFileError("The orders file has no usable rows (dates or totals could not be read).")
    df.attrs["skipped_rows"] = int(bad.sum())
    return df


def load_stripe(data: bytes) -> pd.DataFrame:
    df = map_columns(read_csv_bytes(data, "payments"), STRIPE_COLUMNS, STRIPE_REQUIRED, "payments")
    df["txn_id"] = df["txn_id"].astype(str).str.strip()
    df = df.drop_duplicates(subset=["txn_id"])
    df["type"] = df["type"].astype(str).str.strip().str.lower()
    df["created"] = df["created"].map(parse_date)
    df["amount"] = df["amount"].map(parse_amount)
    df["fee"] = df["fee"].map(parse_amount).fillna(0.0)
    net = df["net"].map(parse_amount)
    df["net"] = net.where(net.notna(), df["amount"] - df["fee"])
    df["currency"] = df["currency"].map(norm_currency)
    df["customer_name"] = df["customer_name"].astype(str).str.strip()
    df["name_key"] = df["customer_name"].map(norm_name)
    df["source"] = df["source"].astype(str).str.strip()
    df["payout_id"] = df["payout_id"].astype(str).str.strip()
    df["payout_date"] = df["payout_date"].map(parse_date)
    bad = df["created"].isna() | df["amount"].isna()
    df = df[~bad].reset_index(drop=True)
    if df.empty:
        raise BadFileError("The payments file has no usable rows (dates or amounts could not be read).")
    df.attrs["skipped_rows"] = int(bad.sum())
    return df


def load_bank(data: bytes) -> pd.DataFrame:
    df = map_columns(read_csv_bytes(data, "bank"), BANK_COLUMNS, BANK_REQUIRED, "bank")
    df = df.drop_duplicates()
    df["date"] = df["date"].map(parse_date)
    df["amount"] = df["amount"].map(parse_amount)
    df["description"] = df["description"].astype(str).str.strip()
    bad = df["date"].isna() | df["amount"].isna()
    df = df[~bad].reset_index(drop=True)
    if df.empty:
        raise BadFileError("The bank file has no usable rows (dates or amounts could not be read).")
    df["bank_row"] = range(1, len(df) + 1)
    df.attrs["skipped_rows"] = int(bad.sum())
    return df


_SPECS = {
    "orders": (ORDER_COLUMNS, ORDER_REQUIRED, "created_at", "total"),
    "payments": (STRIPE_COLUMNS, STRIPE_REQUIRED, "created", "amount"),
    "bank": (BANK_COLUMNS, BANK_REQUIRED, "date", "amount"),
}


def quick_validate(data: bytes, kind: str) -> None:
    """Cheap upfront check (headers + first rows) so the uploader gets an instant, clear error."""
    spec, req, date_col, amount_col = _SPECS[kind]
    df = map_columns(read_csv_bytes(data, kind, nrows=200), spec, req, kind)
    ok = df[date_col].map(parse_date).notna() & df[amount_col].map(parse_amount).notna()
    if not ok.any():
        raise BadFileError(f"The {kind} file has no readable dates/amounts in its first rows.")
