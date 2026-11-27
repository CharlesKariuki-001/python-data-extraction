"""
Live tests that actually launch a browser and hit the real demo site.

These are marked `integration` and skipped by default so the rest of
the suite runs fast and offline everywhere (including CI). Run them
explicitly on a machine with Playwright's browser installed:

    playwright install chromium
    pytest -v -m integration
"""
import pytest

from src.config import load_config


@pytest.mark.integration
def test_live_extraction_against_demo_site():
    from src.extractor import DynamicExtractor

    site_config = load_config("configs/quotes_demo.yaml")
    extractor = DynamicExtractor(site_config.to_extractor_config())
    records = extractor.run()

    assert len(records) > 0
    for record in records:
        assert record["text"]
        assert record["author"]
