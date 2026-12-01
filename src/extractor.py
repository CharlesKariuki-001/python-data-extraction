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

from src.actions_and_xhr import (
    ActionError,
    XHRInterceptor,
    XHRSettings,
    action_failed_warning,
    execute_pre_extract_actions,
    xhr_empty_warning,
)
from src.browser import (
    NoHealthyProxyError,
    ProxyRotator,
    SessionExpiredError,
    SessionSettings,
    create_context,
    ensure_logged_in,
)
from src.healer import (
    BlockDetectedError,
    FallbackTracker,
    HealingSettings,
    block_warning,
    guard_page,
    records_from_jsonld,
    resolve_field_text,
    structured_fallback_warning,
)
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


WARNING_SESSION_EXPIRED = "session_expired"


@dataclass
class HttpFastSettings:
    """Settings for `mode: http_fast` (plain HTTP instead of a browser)."""
    max_concurrency: int = 5              # pages fetched at the same time
    min_interval_seconds: float = 0.25    # polite minimum gap between request starts
    page_url_template: Optional[str] = None   # e.g. "https://x.test/p?page={page}"
    first_page: int = 1                   # first {page} number when a template is used
    parser: str = "auto"                  # "auto", "bs4" or "selectolax"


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
    healing: HealingSettings = field(default_factory=HealingSettings)
    # Module 2: every one of these is off / empty unless the config sets it.
    mode: str = "browser"                                  # "browser" or "http_fast"
    pre_extract_actions: tuple = ()
    xhr_capture: Optional[XHRSettings] = None
    session: Optional[SessionSettings] = None
    proxies: tuple = ()                                    # raw specs; ${ENV_VAR} resolved at run time
    http_fast: HttpFastSettings = field(default_factory=HttpFastSettings)


@dataclass
class RunReport:
    """A summary of what happened during one run(): the facts, not the data."""
    pages_scraped: int = 0
    records_kept: int = 0
    records_dropped: int = 0
    blocked_requests: int = 0
    failed_urls: list = field(default_factory=list)
    blocked_urls: list = field(default_factory=list)   # subset of failed_urls
    warnings: list = field(default_factory=list)       # dicts with a "code" key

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
        self._current_xhr: Optional[XHRInterceptor] = None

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


    def _extract_page(self, page, fallbacks: Optional[FallbackTracker] = None) -> list:
        records = []
        items = page.query_selector_all(self.config.item_selector)
        for item in items:
            record = {}
            for field_name, spec in self.config.field_selectors.items():
                record[field_name] = resolve_field_text(item, spec, field_name, fallbacks)
            records.append(record)
        return records

    def _apply_structured_fallback(self, page, url: str, page_records: list, report) -> list:
        """
        If CSS extraction produced nothing valid and `healing.jsonld_fields`
        is configured, read the page's embedded JSON-LD product data instead.
        """
        fields = self.config.healing.jsonld_fields
        if not fields or any(self.validate_record(r) for r in page_records):
            return page_records
        try:
            html = page.content()
        except PlaywrightError as exc:
            logger.warning("Could not read HTML for JSON-LD fallback on %s: %s", url, exc)
            return page_records
        structured = records_from_jsonld(html, fields, base_url=url)
        if not structured:
            return page_records
        report.warnings.append(structured_fallback_warning(url, len(structured)))
        logger.warning("CSS selectors found nothing usable on %s; using %d JSON-LD record(s)",
                       url, len(structured))
        names = list(self.config.field_selectors)
        return [{n: r.get(n) for n in names} for r in structured]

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
        self._current_xhr = None
        try:
            if self.config.xhr_capture is not None:
                # Listen BEFORE navigating, or early API calls are missed.
                interceptor = XHRInterceptor(self.config.xhr_capture)
                interceptor.attach(page)
                self._current_xhr = interceptor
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

    def _open_context(self, browser, proxy: Optional[str] = None):
        """A browser context with the optional saved session and proxy applied."""
        kwargs = {}
        if self.config.session is not None:
            kwargs["storage_state_path"] = self.config.session.storage_state_path
        if proxy is not None:
            kwargs["proxy"] = proxy
        return create_context(browser, self.config.resilience, **kwargs)

    def _load_page_via_proxies(self, browser, rotator, contexts: dict, blockers: list, url: str):
        """
        Like _load_page_with_retry, but every attempt takes the next healthy
        proxy, so a retry goes out through a different one. A browser context
        is bound to one proxy, so there is one context per proxy, made on
        first use.
        """
        s = self.config.resilience

        def attempt(target_url: str):
            proxy = rotator.next()
            label = rotator.mask(proxy)
            if proxy not in contexts:
                context, blocker = self._open_context(browser, proxy)
                contexts[proxy] = context
                blockers.append(blocker)
            try:
                page = self._load_page(contexts[proxy], target_url)
            except PlaywrightError as exc:
                rotator.report_failure(proxy)
                clean = rotator.scrub(exc)
                logger.warning("Load via proxy %s failed: %s", label, clean)
                # Re-raise with the proxy URL and credentials removed, so nothing
                # downstream (the retry helper's own logging, reports) can print them.
                raise PlaywrightError(clean) from None
            rotator.report_success(proxy)
            logger.info("Loaded %s via proxy %s", target_url, label)
            return page

        retrying = retry(
            max_attempts=s.max_attempts,
            base_delay=s.retry_base_delay,
            exceptions=(PlaywrightError,),
            sleep=self._sleep,
        )(attempt)
        return retrying(url)

    def _harvest_xhr(self, interceptor: Optional[XHRInterceptor], url: str, report) -> list:
        """Records from captured background JSON, shaped like CSS records. [] if none."""
        if interceptor is None:
            return []
        records = interceptor.harvest()
        if not records:
            report.warnings.append(xhr_empty_warning(url, interceptor))
            logger.warning("No background JSON records on %s; falling back to the page's HTML", url)
            return []
        names = list(self.config.field_selectors)
        return [{n: r.get(n) for n in names} for r in records]

    def _run_http_fast(self) -> list:
        """`mode: http_fast`: hand the job to the plain-HTTP engine (no browser)."""
        from src.fast_http import FastHttpExtractor   # imported here: fast_http imports this module

        fast = FastHttpExtractor(self.config, sleep=self._sleep)
        try:
            return fast.run()
        finally:
            self.last_run = fast.last_run

    def run(self) -> list:
        """Scrape up to max_pages, following next_selector if provided."""
        if self.config.mode == "http_fast":
            return self._run_http_fast()

        settings = self.config.resilience
        session = self.config.session
        report = RunReport()
        self.last_run = report
        all_records = []
        visited = set()
        current_url = self.config.base_url
        blockers = []
        contexts = {}
        # Built before the browser starts, so a missing ${ENV_VAR} fails at once.
        rotator = ProxyRotator.from_specs(self.config.proxies) if self.config.proxies else None

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = None
                if rotator is None:
                    context, blocker = self._open_context(browser)
                    blockers.append(blocker)

                for page_number in range(1, self.config.max_pages + 1):
                    # Guard: a broken "next" link pointing back at a page we
                    # already scraped would otherwise add duplicates.
                    if current_url in visited:
                        logger.warning("Already scraped %s - stopping to avoid a loop", current_url)
                        break
                    visited.add(current_url)

                    self._current_xhr = None
                    try:
                        if rotator is None:
                            page = self._load_page_with_retry(context, current_url)
                        else:
                            page = self._load_page_via_proxies(
                                browser, rotator, contexts, blockers, current_url)
                    except (RetryError, NoHealthyProxyError) as exc:
                        report.failed_urls.append(current_url)
                        if isinstance(exc, RetryError):
                            detail = rotator.scrub(exc.last_exception) if rotator else exc.last_exception
                            logger.error(
                                "Giving up on %s after %d attempts: %s",
                                current_url, exc.attempts, detail,
                            )
                        else:
                            logger.error("No usable proxy for %s: %s", current_url, exc)
                        if settings.on_page_failure == "abort":
                            raise ExtractionError(
                                f"Aborted: could not load {current_url}",
                                list(all_records), report,
                            ) from exc
                        # "skip": we cannot find the next link on a page that
                        # never loaded, so keep what we have and stop here.
                        break

                    fallbacks = FallbackTracker()
                    halted = None
                    xhr = self._current_xhr
                    try:
                        if session is not None and session.logged_in_selector:
                            ensure_logged_in(page, session.logged_in_selector, current_url)
                        if self.config.pre_extract_actions:
                            execute_pre_extract_actions(page, self.config.pre_extract_actions)
                        # Background JSON first: it is the data the page itself used.
                        page_records = self._harvest_xhr(xhr, current_url, report)
                        if not page_records:
                            page_records = self._extract_page(page, fallbacks)
                        if self.config.healing.detect_blocks:
                            guard_page(page, current_url, len(page_records))
                        page_records = self._apply_structured_fallback(
                            page, current_url, page_records, report)
                        next_href = self._find_next_href(page)
                    except (BlockDetectedError, SessionExpiredError, ActionError) as exc:
                        halted = exc
                    finally:
                        self._close_quietly(page)

                    if halted is not None:
                        # A challenge page, an expired login or a failed required action
                        # is not retried and not scraped past. Marking the page failed
                        # makes report.complete False, which is what keeps an empty run
                        # from looking like "everything was removed".
                        report.failed_urls.append(current_url)
                        if isinstance(halted, BlockDetectedError):
                            label = "block page detected"
                            report.blocked_urls.append(current_url)
                            report.warnings.append(block_warning(halted))
                            logger.error("Block page detected at %s (%s)", current_url, halted.marker)
                        elif isinstance(halted, SessionExpiredError):
                            label = "saved session expired"
                            report.warnings.append({
                                "code": WARNING_SESSION_EXPIRED,
                                "url": current_url,
                                "selector": halted.selector,
                                "message": str(halted),
                            })
                            logger.error("%s", halted)
                        else:
                            label = "required page action failed"
                            report.warnings.append(action_failed_warning(halted, current_url))
                            logger.error("Page action failed at %s: %s", current_url, halted)
                        if settings.on_page_failure == "abort":
                            raise ExtractionError(
                                f"Aborted: {label} at {current_url}",
                                list(all_records), report,
                            ) from halted
                        break

                    report.warnings.extend(fallbacks.warnings(url=current_url))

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
                if blockers:
                    report.blocked_requests = sum(b.blocked_count for b in blockers)
                browser.close()

        logger.info(
            "Run finished: %d page(s), %d record(s) kept, %d dropped, %d request(s) blocked, %d page(s) failed",
            report.pages_scraped, report.records_kept, report.records_dropped,
            report.blocked_requests, len(report.failed_urls),
        )
        return all_records