import pytest

from app.loaders import BadFileError, load_bank, load_orders, parse_amount, parse_date, safe_text


@pytest.mark.parametrize("raw,val", [
    ("$1,234.50", 1234.5), ("1234.5", 1234.5), ("USD 12.00", 12.0), ("(45.10)", -45.1),
    ("-3.2", -3.2), ("1.234,56", 1234.56), ("12,5", 12.5), ("", None), ("abc", None),
])
def test_parse_amount(raw, val):
    assert parse_amount(raw) == val


def test_parse_dates_mixed_formats():
    a = parse_date("11/03/2026 14:22")
    b = parse_date("Nov 03, 2026 02:22 PM")
    c = parse_date("2026-11-03 14:22:00 -0600")
    assert a == b == c
    assert parse_date("1793750400").year == 2026
    assert parse_date("not a date") is None


def test_empty_file_is_rejected_with_clear_message():
    with pytest.raises(BadFileError, match="empty"):
        load_orders(b"")


def test_missing_columns_lists_what_was_found():
    with pytest.raises(BadFileError, match="missing required columns: .*total"):
        load_orders(b"Name,Created at,Billing Name\n#1,2026-11-01,Ann\n")


def test_alternative_headers_and_semicolons():
    df = load_orders(b"Order Number;Order Date;Customer Name;Order Total\n#7;2026-11-01;Ann Lee;10,50\n")
    assert df.loc[0, "total"] == 10.5 and df.loc[0, "order_id"] == "#7"


def test_duplicate_export_rows_are_dropped():
    data = b"Name,Created at,Billing Name,Total\n#1,2026-11-01,Ann,1\n#1,2026-11-01,Ann,1\n"
    assert len(load_orders(data)) == 1


def test_binary_file_rejected():
    with pytest.raises(BadFileError):
        load_bank(b"PK\x03\x04\x00\x00binary")


@pytest.mark.parametrize("v", ["=1+1", "+SUM(A1)", "-2+3", "@cmd", "=HYPERLINK(\"x\")"])
def test_formula_injection_neutralised(v):
    assert safe_text(v).startswith("'")


def test_plain_text_untouched():
    assert safe_text("Ann Lee") == "Ann Lee"
