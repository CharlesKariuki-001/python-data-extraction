from src.cleaner import clean_text, parse_price, clean_record, deduplicate, clean_records


def test_clean_text_collapses_whitespace():
    assert clean_text("  Hello\n\n  World  ") == "Hello World"


def test_clean_text_handles_none():
    assert clean_text(None) == ""


def test_parse_price_simple():
    assert parse_price("$19.99") == 19.99


def test_parse_price_with_commas():
    assert parse_price("KES 1,200.00") == 1200.00


def test_parse_price_no_number_returns_none():
    assert parse_price("Out of stock") is None


def test_parse_price_none_input():
    assert parse_price(None) is None


def test_clean_record_parses_price_field():
    record = {"title": "  Widget  ", "price": "$9.50"}
    cleaned = clean_record(record, price_fields=["price"])
    assert cleaned["title"] == "Widget"
    assert cleaned["price"] == "$9.50"
    assert cleaned["price_value"] == 9.50


def test_deduplicate_removes_repeats():
    records = [
        {"author": "A", "text": "x"},
        {"author": "A", "text": "x"},
        {"author": "B", "text": "y"},
    ]
    result = deduplicate(records, key_fields=["author", "text"])
    assert len(result) == 2


def test_clean_records_full_pipeline():
    records = [
        {"author": " A ", "price": "$1.00"},
        {"author": "A", "price": "$1.00"},
    ]
    result = clean_records(records, price_fields=["price"], dedupe_keys=["author", "price"])
    assert len(result) == 1
    assert result[0]["author"] == "A"
