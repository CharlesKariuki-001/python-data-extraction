"""
A reusable, resilient extraction engine for JavaScript-rendered pages.

This isn't hardcoded to one website - the selectors, the fields to
extract, and the pagination pattern are all passed in when you create
a DynamicExtractor. That's a deliberate choice: a client's actual site
will never be quotes.toscrape.com, so a portfolio piece that only
works on one specific site proves far less than one built to be
pointed at any similar site.

Default demo target: https://quotes.toscrape.com/js/ - a public site
built specifically for practicing scraping, with no login, no personal
data, and no restrictive robots.txt. That keeps this fully within the
"public/authorized source" boundary described in the risk manual.
"""

import logging
from typing import Any
from urllib.parse import urljoin

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

logger = logging.getLogger(__name__)


class DynamicExtractor:
    def __init__(
        self,
        base_url: str,
        item_selector: str,
        field_selectors: dict[str, str],
        next_selector: str | None = None,
        headless: bool = True,
        max_pages: int = 10,
    ):
        """
        base_url:        where to start (e.g. "https://quotes.toscrape.com/js/")
        item_selector:    CSS selector matching one repeated "card" of data (e.g. ".quote")
        field_selectors:  dict of {field_name: css_selector_within_item}
                          e.g. {"quote": ".text", "author": ".author"}
        next_selector:    CSS selector for the "next page" link, or None for single-page targets
        max_pages:        hard safety limit - never scroll/paginate forever by accident
        """
        self.base_url = base_url
        self.item_selector = item_selector
        self.field_selectors = field_selectors
        self.next_selector = next_selector
        self.headless = headless
        self.max_pages = max_pages

    def validate_record(self, record: dict[str, Any]) -> bool:
        """
        A record only counts as real data if every configured field
        was actually found and isn't empty. Silently accepting
        half-empty records is exactly the "looks like success but
        isn't" bug this whole project is meant to avoid.
        """
        for field_name in self.field_selectors:
            value = record.get(field_name)
            if not value or not str(value).strip():
                return False
        return True

    @staticmethod
    def resolve_next_url(current_page_url: str, href: str | None) -> str | None:
        """
        Pulled out as its own small, pure function specifically so it
        can be tested directly without needing a real browser. This is
        also the exact fix for a real bug: resolving a relative link
        by string-concatenating a hardcoded domain breaks the moment
        the relative path doesn't match what you guessed. urljoin
        resolves correctly against whatever page you're actually on.
        """
        if not href:
            return None
        return urljoin(current_page_url, href)

    async def _extract_items_on_page(self, page) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        try:
            await page.wait_for_selector(self.item_selector, timeout=8000)
        except PlaywrightTimeout:
            logger.warning("No items found on %s within timeout", page.url)
            return results

        items = await page.locator(self.item_selector).all()
        for item in items:
            record: dict[str, Any] = {}
            for field_name, selector in self.field_selectors.items():
                try:
                    text = await item.locator(selector).text_content(timeout=2000)
                    record[field_name] = text.strip() if text else ""
                except Exception:
                    record[field_name] = ""

            if self.validate_record(record):
                results.append(record)
            else:
                logger.warning("Skipped incomplete record: %s", record)

        return results

    async def run(self) -> list[dict[str, Any]]:
        all_records: list[dict[str, Any]] = []

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=self.headless)
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            )
            page = await context.new_page()

            current_url = self.base_url
            page_number = 1

            while current_url and page_number <= self.max_pages:
                logger.info("Fetching page %s: %s", page_number, current_url)
                try:
                    await page.goto(current_url, timeout=15000)
                except PlaywrightTimeout:
                    logger.error("Navigation timed out on %s - stopping here", current_url)
                    break

                page_records = await self._extract_items_on_page(page)
                all_records.extend(page_records)
                logger.info("Page %s: %s valid records (running total: %s)",
                            page_number, len(page_records), len(all_records))

                if not self.next_selector:
                    break

                next_link = page.locator(self.next_selector)
                if await next_link.count() > 0:
                    href = await next_link.get_attribute("href")
                    current_url = self.resolve_next_url(page.url, href)
                    page_number += 1
                else:
                    logger.info("No further pagination link found - reached the last page")
                    current_url = None

            await browser.close()

        return all_records
