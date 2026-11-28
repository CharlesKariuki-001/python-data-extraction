"""
DynamicExtractor: a config-driven web scraping engine.

Instead of hardcoding scraping logic for one site, this engine takes a
small set of CSS selectors and settings, and can then scrape ANY site
that follows a "list of items, each with fields, optional next page"
shape. That is the design choice that makes this reusable across many
different freelance clients instead of rewritten from scratch each time.

Phase 2 made it resilient: pages are retried when they fail, a page that
will not load can be survived (or abort the job, your choice), the
scraper pauses politely between pages, and every step is logged.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urljoin

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from src.browser import create_context
from src.retry import RetryError, retry

logger = logging.getLogger(__name__)


@dataclass
class ResilienceSettings:
    """
    How tough the engine should be when a site is slow or flaky.
    Every value has a safe default, so a config that says nothing
    about resilience still gets sensible behaviour.
    """
    max_attempts: int = 3                 # tries per page before giving up on it
    retry_base_delay: float = 1.0         # seconds; doubles after each failure
    navigation_timeout_ms: int = 30000    # how long to wait for one page to load
    page_delay_seconds: float = 1.0       # polite pause between pages
    block_resources: bool = True          # skip images/fonts/media for speed
    blocked_resource_types: tuple = ("image", "font", "media")
    user_agent: Optional[str] = None      # None = the honest default in browser.py
    # What to do when a page still fails after all retries:
    #   "skip"  = keep everything scraped so far, stop there, report it
    #   "abort" = raise ExtractionError (carrying the partial results)
    on_page_failure: str = "skip"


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
    resilience: ResilienceSettings = field(default_factory=ResilienceSettings)
    required_fields: Optional[tuple] = None


@dataclass
class RunReport:
    """A summary of what happened during one run(): the facts, not the data."""
    pages_scraped: int = 0
    records_kept: int = 0
    records_dropped: int = 0
    blocked_requests: int = 0
    failed_urls: list = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True only if no page was given up on."""
        return not self.failed_urls


class ExtractionError(Exception):
    """Raised in 'abort' mode. Carries what was scraped before the failure."""

    def __init__(self, message: str, partial_records: list, report: RunReport):
        super().__init__(message)
        self.partial_records = partial_records
        self.report = report


class DynamicExtractor:
    def __init__(self, config: ExtractorConfig, sleep=time.sleep):
        self.config = config
        self._sleep = sleep          # swappable, so tests do not really wait
        self.last_run: Optional[RunReport] = None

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

    def validate_record(self, record: dict) -> bool:  # Column 5 (4 spaces)
        """                                           # Column 9 (8 spaces)
        A record is valid only if every REQUIRED field produced a
        non-empty value. By default every configured field is required:
        an empty field usually means a selector did not match on that
        item, and it is better to drop it than keep garbage. A config can
        name `required_fields` to mark the rest as optional (for example a
        stock badge that only some products have).
        """
        required = self.config.required_fields
        if required is None:
            required = self.config.field_selectors
        for field_name in required:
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

    def _find_next_href(self, page) -> Optional[str]:
        """The raw href of the "next page" link, or None if there is none."""
        if not self.config.next_selector:
            return None
        link = page.query_selector(self.config.next_selector)
        if not link:
            return None
        return link.get_attribute("href") or None

    @staticmethod
    def _close_quietly(page) -> None:
        try:
            page.close()
        except PlaywrightError:
            pass

    def _load_page(self, context, url: str):
        """
        ONE attempt at loading a page. Every attempt gets its own fresh
        tab. A failed load can leave a tab half-way through switching to
        the browser's error page, and a retry in that same tab collides
        with it. A new tab has no history, so a retry starts clean.
        """
        page = context.new_page()
        try:
            page.goto(url, wait_until="networkidle")
            if self.config.wait_selector:
                page.wait_for_selector(self.config.wait_selector)
            return page
        except Exception:
            self._close_quietly(page)
            raise

    def _load_page_with_retry(self, context, url: str):
        """Load a page, retrying browser/network errors with backoff."""
        s = self.config.resilience
        retrying = retry(
            max_attempts=s.max_attempts,
            base_delay=s.retry_base_delay,
            exceptions=(PlaywrightError,),   # includes Playwright timeouts
            sleep=self._sleep,
        )(self._load_page)
        return retrying(context, url)

    def run(self) -> list:
        """Scrape up to max_pages, following next_selector if provided."""
        settings = self.config.resilience
        report = RunReport()
        self.last_run = report
        all_records = []
        visited = set()
        current_url = self.config.base_url
        blocker = None

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context, blocker = create_context(browser, settings)

                for page_number in range(1, self.config.max_pages + 1):
                    # Guard: a broken "next" link pointing back at a page we
                    # already scraped would otherwise add duplicates.
                    if current_url in visited:
                        logger.warning("Already scraped %s - stopping to avoid a loop", current_url)
                        break
                    visited.add(current_url)

                    try:
                        page = self._load_page_with_retry(context, current_url)
                    except RetryError as exc:
                        report.failed_urls.append(current_url)
                        logger.error(
                            "Giving up on %s after %d attempts: %s",
                            current_url, exc.attempts, exc.last_exception,
                        )
                        if settings.on_page_failure == "abort":
                            raise ExtractionError(
                                f"Aborted: could not load {current_url}",
                                list(all_records), report,
                            ) from exc
                        # "skip": we cannot find the next link on a page that
                        # never loaded, so keep what we have and stop here.
                        break

                    try:
                        page_records = self._extract_page(page)
                        next_href = self._find_next_href(page)
                    finally:
                        self._close_quietly(page)

                    valid_records = [r for r in page_records if self.validate_record(r)]
                    dropped = len(page_records) - len(valid_records)
                    all_records.extend(valid_records)

                    report.pages_scraped += 1
                    report.records_kept += len(valid_records)
                    report.records_dropped += dropped
                    logger.info(
                        "Page %d (%s): kept %d record(s), dropped %d",
                        page_number, current_url, len(valid_records), dropped,
                    )
                    if not page_records:
                        logger.warning(
                            "Page %d matched no items for %r - check item_selector",
                            page_number, self.config.item_selector,
                        )

                    if not next_href:
                        break

                    if settings.page_delay_seconds > 0:
                        self._sleep(settings.page_delay_seconds)   # be polite
                    current_url = self.resolve_next_url(current_url, next_href)
            finally:
                if blocker is not None:
                    report.blocked_requests = blocker.blocked_count
                browser.close()

        logger.info(
            "Run finished: %d page(s), %d record(s) kept, %d dropped, %d request(s) blocked, %d page(s) failed",
            report.pages_scraped, report.records_kept, report.records_dropped,
            report.blocked_requests, len(report.failed_urls),
        )
        return all_records