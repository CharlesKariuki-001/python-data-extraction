"""
DynamicExtractor: a config-driven web scraping engine.

Instead of hardcoding scraping logic for one site, this engine takes a
small set of CSS selectors and settings, and can then scrape ANY site
that follows a "list of items, each with fields, optional next page"
shape. That is the design choice that makes this reusable across many
different freelance clients instead of rewritten from scratch each time.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright


@dataclass
class ExtractorConfig:
    """Everything the engine needs to know about ONE target site."""
    name: str
    base_url: str
    item_selector: str
    field_selectors: dict
    next_selector: Optional[str] = None
    max_pages: int = 5
    wait_selector: Optional[str] = None


class DynamicExtractor:
    def __init__(self, config: ExtractorConfig):
        self.config = config

    @staticmethod
    def resolve_next_url(current_url: str, href: str) -> str:
        """
        Turn a (possibly relative) href found on the page into a full,
        correct absolute URL, relative to the CURRENT page's url.

        This fixes a real bug from an earlier draft of this project:
        hardcoding or string-concatenating a domain breaks the moment a
        site uses a subdomain (e.g. quotes.toscrape.com vs toscrape.com).
        urljoin handles this correctly in every case, including when the
        href is already a full absolute URL.
        """
        return urljoin(current_url, href)

    def validate_record(self, record: dict) -> bool:
        """
        A record is valid only if every configured field produced a
        non-empty value. Empty/missing fields usually mean a selector
        did not match on that particular item - better to drop it and
        keep going than silently keep garbage data in the output.
        """
        for field_name in self.config.field_selectors:
            value = record.get(field_name)
            if value is None or str(value).strip() == "":
                return False
        return True

    def _extract_page(self, page) -> list:
        records = []
        items = page.query_selector_all(self.config.item_selector)
        for item in items:
            record = {}
            for field_name, selector in self.config.field_selectors.items():
                el = item.query_selector(selector)
                record[field_name] = el.inner_text().strip() if el else None
            records.append(record)
        return records

    def run(self) -> list:
        """Scrape up to max_pages, following next_selector if provided."""
        all_records = []
        current_url = self.config.base_url

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()

            for _ in range(self.config.max_pages):
                page.goto(current_url, wait_until="networkidle")
                if self.config.wait_selector:
                    page.wait_for_selector(self.config.wait_selector, timeout=10000)

                page_records = self._extract_page(page)
                valid_records = [r for r in page_records if self.validate_record(r)]
                all_records.extend(valid_records)

                if not self.config.next_selector:
                    break

                next_link = page.query_selector(self.config.next_selector)
                if not next_link:
                    break

                href = next_link.get_attribute("href")
                if not href:
                    break

                current_url = self.resolve_next_url(current_url, href)

            browser.close()

        return all_records
