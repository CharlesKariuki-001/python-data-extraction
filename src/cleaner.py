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
    """Collapse whitespace/newlines into single spaces, strip the ends."""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def parse_price(value):
    """
    Extract a numeric price from a messy string like '$19.99',
    'KES 1,200.00', or '19,99'. Returns None if no number is found -
    it never guesses a value that was not actually there.
    """
    if not value:
        return None
    match = PRICE_PATTERN.search(value.replace(",", ""))
    if not match:
        return None
    try:
        return float(match.group())
    except ValueError:
        return None


def clean_record(record, price_fields=None):
    """
    Clean every text field, and additionally parse any field named in
    price_fields into a float stored under '<field>_value' (keeping the
    original string too, since clients often want to see both).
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
    Remove duplicate records based on the values of key_fields (e.g.
    ['author', 'text'] for quotes, or ['sku'] for products). Keeps the
    FIRST occurrence of each unique key.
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
    """Full cleaning pipeline: clean each record, then dedupe if asked."""
    cleaned = [clean_record(r, price_fields) for r in records]
    if dedupe_keys:
        cleaned = deduplicate(cleaned, dedupe_keys)
    return cleaned
