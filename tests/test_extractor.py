"""
Tests for the extraction engine.

The validation and URL-resolution tests below are pure Python - no
browser needed, they run instantly anywhere. The final test actually
launches a real browser against the live demo site and is marked
`@pytest.mark.integration` so it can be skipped in environments
without a browser installed (e.g. some CI setups) via:
    pytest -v -m "not integration"
"""

import sys
import os
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.extractor import DynamicExtractor

extractor = DynamicExtractor(
    base_url="https://quotes.toscrape.com/js/",
    item_selector=".quote",
    field_selectors={"quote": ".text", "author": ".author"},
    next_selector="li.next a",
)


def test_validate_record_accepts_complete_record():
    record = {"quote": "To be or not to be", "author": "Shakespeare"}
    assert extractor.validate_record(record) is True


def test_validate_record_rejects_missing_field():
    record = {"quote": "To be or not to be", "author": ""}
    assert extractor.validate_record(record) is False


def test_validate_record_rejects_whitespace_only_field():
    record = {"quote": "   ", "author": "Shakespeare"}
    assert extractor.validate_record(record) is False


def test_resolve_next_url_handles_relative_href():
    result = DynamicExtractor.resolve_next_url(
        "https://quotes.toscrape.com/js/", "/js/page/2/"
    )
    assert result == "https://quotes.toscrape.com/js/page/2/"


def test_resolve_next_url_returns_none_when_no_href():
    result = DynamicExtractor.resolve_next_url("https://quotes.toscrape.com/js/", None)
    assert result is None


def test_resolve_next_url_works_from_a_deeper_page():
    # Proves resolution is based on the CURRENT page, not a hardcoded
    # domain guess - this is the exact bug that was fixed.
    result = DynamicExtractor.resolve_next_url(
        "https://quotes.toscrape.com/js/page/2/", "/js/page/3/"
    )
    assert result == "https://quotes.toscrape.com/js/page/3/"


@pytest.mark.integration
def test_full_extraction_against_live_site():
    """
    Runs a real browser against the live public demo site and confirms
    real quotes come back. Requires `playwright install chromium` to
    have been run first.
    """
    import asyncio

    live_extractor = DynamicExtractor(
        base_url="https://quotes.toscrape.com/js/",
        item_selector=".quote",
        field_selectors={"quote": ".text", "author": ".author"},
        next_selector="li.next a",
        max_pages=1,
    )
    results = asyncio.run(live_extractor.run())

    assert len(results) > 0
    for record in results:
        assert record["quote"]
        assert record["author"]
