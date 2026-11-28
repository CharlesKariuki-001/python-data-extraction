"""
DataCleaner: takes raw scraped records and makes them consistent.

Real scraped data is messy: extra whitespace and newlines, "$19.99"
instead of 19.99, duplicate items when a site's pagination overlaps.
This layer fixes that BEFORE the data goes anywhere - export file,
database, or a client's inbox.
"""
from __future__ import annotations

import re

PRICE_PATTERN = re.compile(r"[\d,]+\.?\d*")


def clean_text(value):
    """Collapse whitespace and newlines into single spaces, then strip the ends."""
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    return re.sub(r"\s+", " ", value).strip()


def parse_price(value):
    """
    Pull the first number out of a messy price string.

    "$19.99" -> 19.99
    "KES 1,200.00" -> 1200.0

    Commas are removed before the number is read, so they act as
    thousands separators. "19,99" becomes 1999.0, not 19.99.
    Returns None when no number is present. It never invents a price.
    """
    if not value:
        return None
    text = value if isinstance(value, str) else str(value)
    match = PRICE_PATTERN.search(text.replace(",", ""))
    if not match:
        return None
    try:
        return float(match.group())
    except ValueError:
        return None


def clean_record(record, price_fields=None):
    """
    Clean every text field. For each name in price_fields, also store
    a float under "<field>_value". The original string is kept.
    """
    price_fields = price_fields or []
    cleaned = {}
    for key, value in record.items():
        cleaned_value = clean_text(value) if isinstance(value, str) else value
        cleaned[key] = cleaned_value
        if key in price_fields:
            cleaned[f"{key}_value"] = parse_price(cleaned_value)
    return cleaned


def deduplicate(records, key_fields):
    """
    Drop duplicate records using key_fields, for example
    ["author", "text"] or ["sku"]. The first copy of each key is kept.
    """
    seen = set()
    unique = []
    for record in records:
        key = tuple(record.get(f) for f in key_fields)
        if key not in seen:
            seen.add(key)
            unique.append(record)
    return unique


def clean_records(records, price_fields=None, dedupe_keys=None):
    """Clean each record, then dedupe when key fields were given."""
    cleaned = [clean_record(r, price_fields) for r in records]
    if dedupe_keys:
        cleaned = deduplicate(cleaned, dedupe_keys)
    return cleaned