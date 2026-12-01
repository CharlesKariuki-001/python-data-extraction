"""
FastHttpExtractor: the plain-HTTP engine behind `mode: http_fast`.

Some pages do not need a browser: the product list is already in the HTML,
or there is a JSON endpoint behind it. Fetching those pages directly is far
cheaper than driving Chromium, so this engine does that, politely:

* a thread pool fetches several pages at once (`http_fast.max_concurrency`),
  but a shared rate limiter spaces out the request starts
  (`http_fast.min_interval_seconds`), so the site never sees a burst;
* pages are scheduled in small batches, and an empty or missing page ends the
  run, so we do not keep asking for pages that are not there;
* failed requests are retried with exponential backoff (honouring a
  Retry-After header), and the same honest user agent as the browser is sent;
* a login session saved once with `save-session` can be reused: its cookies
  are read from the storage_state file and sent only to the hosts they
  belong to (the "log in once in a browser, extract over HTTP" hand-off).

Design choice: this uses only the standard library (urllib and a
ThreadPoolExecutor), so `requirements.txt` gains nothing. The one optional
piece is an HTML parser for CSS selectors: beautifulsoup4 or selectolax,
whichever is installed (see `http_fast.parser`). JSON endpoints need neither.

It is a drop-in for DynamicExtractor: `run()` returns the same list of
{field: text} records and `last_run` is the same RunReport, so tracking,
export and alerts behave identically. Block pages, expired sessions and
failed pages are recorded exactly as the browser engine records them.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Callable, Dict, List, Optional
from urllib.parse import urlsplit

from src.actions_and_xhr import extract_records_from_json
from src.browser import (
    NoHealthyProxyError,
    ProxyConfigError,
    ProxyRotator,
    SessionExpiredError,
    resolve_proxy_specs,
    resolve_user_agent,
)
from src.extractor import (
    WARNING_SESSION_EXPIRED,
    DynamicExtractor,
    ExtractionError,
    ExtractorConfig,
    RunReport,
)
from src.healer import (
    BlockDetectedError,
    FallbackTracker,
    block_warning,
    raise_if_blocked,
    records_from_jsonld,
    resolve_field_text,
    structured_fallback_warning,
)

logger = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_RETRY_AFTER_SECONDS = 60.0


# --------------------------------------------------------------------------
# Errors and the response shape
# --------------------------------------------------------------------------

class TransportError(Exception):
    """A network-level failure (refused, timed out, reset, oversized body)."""


class ParserUnavailableError(RuntimeError):
    """No HTML parser is installed for CSS selectors."""


class _FetchFailed(Exception):
    def __init__(self, url: str, attempts: int, last: str):
        super().__init__(f"{url}: {last}")
        self.url = url
        self.attempts = attempts
        self.last = last


@dataclass
class HttpResponse:
    url: str
    status: int
    headers: Dict[str, str]          # lower-case names
    body: bytes = b""

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").lower()

    def text(self) -> str:
        match = re.search(r"charset=([\w-]+)", self.content_type)
        encoding = match.group(1) if match else "utf-8"
        try:
            return self.body.decode(encoding, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


Transport = Callable[[str, Dict[str, str], float, Optional[str]], HttpResponse]


# --------------------------------------------------------------------------
# Default transport (urllib)
# --------------------------------------------------------------------------

class _CookieSafeRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never carry a Cookie header to another host or down to http."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old, target = urlsplit(req.full_url), urlsplit(newurl)
            if ((old.hostname or "").lower() != (target.hostname or "").lower()
                    or (old.scheme == "https" and target.scheme != "https")):
                new.remove_header("Cookie")
        return new


def default_transport(url: str, headers: Dict[str, str], timeout: float,
                      proxy: Optional[str] = None) -> HttpResponse:
    handlers: list = [_CookieSafeRedirects()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        try:
            with opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_BODY_BYTES + 1)
                status, raw_headers = response.status, response.headers
        except urllib.error.HTTPError as err:       # 4xx / 5xx still carry a body
            body = err.read(MAX_BODY_BYTES + 1)
            status, raw_headers = err.code, err.headers
    except (urllib.error.URLError, OSError, HTTPException, socket.timeout) as exc:
        raise TransportError(str(exc)) from exc
    if len(body) > MAX_BODY_BYTES:
        raise TransportError(f"response larger than {MAX_BODY_BYTES} bytes")
    return HttpResponse(
        url=url, status=status,
        headers={k.lower(): v for k, v in raw_headers.items()}, body=body,
    )


# --------------------------------------------------------------------------
# Session cookies from a Playwright storage_state file
# --------------------------------------------------------------------------

def load_storage_state_cookies(path: str) -> List[dict]:
    """The cookie list from a saved storage_state file. [] if the file is absent."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        logger.warning("Session file %s does not exist; sending no saved cookies", path)
        return []
    except (OSError, ValueError) as exc:
        raise ValueError(f"Session file {path} could not be read: {exc}") from exc
    cookies = state.get("cookies", []) if isinstance(state, dict) else []
    return [c for c in cookies if isinstance(c, dict) and c.get("name") is not None]


def cookie_header_for(url: str, cookies: List[dict], now: Optional[float] = None) -> Optional[str]:
    """
    The Cookie header value for `url`, or None. A cookie is sent only if its
    domain, path, secure flag and expiry all fit this URL. A domain starting
    with "." also matches subdomains; any other domain matches that host only.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    current = time.time() if now is None else now
    chosen = []
    for cookie in cookies:
        domain = str(cookie.get("domain", "")).lower()
        if not domain:
            continue
        if domain.startswith("."):
            bare = domain[1:]
            if not (host == bare or host.endswith("." + domain[1:])):
                continue
        elif host != domain:
            continue
        cookie_path = cookie.get("path") or "/"
        if not (path == cookie_path or cookie_path == "/"
                or path.startswith(cookie_path.rstrip("/") + "/")):
            continue
        if cookie.get("secure") and parts.scheme != "https":
            continue
        expires = cookie.get("expires", -1)
        if isinstance(expires, (int, float)) and 0 < expires < current:
            continue
        chosen.append((len(cookie_path), f"{cookie['name']}={cookie.get('value', '')}"))
    if not chosen:
        return None
    chosen.sort(key=lambda pair: -pair[0])        # most specific path first
    return "; ".join(text for _, text in chosen)


# --------------------------------------------------------------------------
# Optional HTML parsers (CSS selectors)
# --------------------------------------------------------------------------

class _Element:
    """One parsed node, with the small interface the shared extraction code expects."""

    def __init__(self, node, kind: str):
        self._node = node
        self._kind = kind

    def query_selector(self, css: str) -> Optional["_Element"]:
        node = (self._node.select_one(css) if self._kind == "bs4"
                else self._node.css_first(css))
        return _Element(node, self._kind) if node is not None else None

    def query_selector_all(self, css: str) -> List["_Element"]:
        nodes = self._node.select(css) if self._kind == "bs4" else self._node.css(css)
        return [_Element(n, self._kind) for n in nodes]

    def inner_text(self) -> str:
        raw = self._node.get_text() if self._kind == "bs4" else self._node.text()
        return " ".join(raw.split())

    def get_attribute(self, name: str) -> Optional[str]:
        value = (self._node.get(name) if self._kind == "bs4"
                 else self._node.attributes.get(name))
        if isinstance(value, list):
            value = " ".join(value)
        return value


def load_html_parser(preference: str = "auto") -> Callable[[str], _Element]:
    """Return parse(html) -> root element, using beautifulsoup4 or selectolax."""
    order = ["bs4", "selectolax"] if preference == "auto" else [preference]
    for name in order:
        try:
            if name == "bs4":
                from bs4 import BeautifulSoup  # pyright: ignore[reportMissingImports]
                return lambda html: _Element(BeautifulSoup(html, "html.parser"), "bs4")
            try:
                from selectolax.lexbor import LexborHTMLParser as SelectolaxParser  # pyright: ignore[reportMissingImports]
            except ImportError:      # older selectolax releases only ship the original engine
                from selectolax.parser import HTMLParser as SelectolaxParser  # pyright: ignore[reportMissingImports]
            return lambda html: _Element(SelectolaxParser(html), "selectolax")
        except ImportError:
            continue
    raise ParserUnavailableError(
        "mode: http_fast needs an HTML parser for CSS selectors. Install one: "
        "pip install beautifulsoup4   (or selectolax). JSON endpoints do not need one."
    )


# --------------------------------------------------------------------------
# Polite rate limiting
# --------------------------------------------------------------------------

class RateLimiter:
    """Spaces request starts at least `interval` seconds apart, across all threads."""

    def __init__(self, interval: float, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self._interval = max(0.0, interval)
        self._sleep = sleep
        self._clock = clock
        self._next_slot = 0.0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        if self._interval <= 0:
            return
        with self._lock:
            now = self._clock()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval
            wait = slot - now
        if wait > 0:
            self._sleep(wait)


# --------------------------------------------------------------------------
# The extractor
# --------------------------------------------------------------------------

@dataclass
class _PageResult:
    url: str
    page_number: int
    records: List[dict] = field(default_factory=list)
    raw_count: int = 0
    next_href: Optional[str] = None
    warnings: List[dict] = field(default_factory=list)
    problem: Optional[Exception] = None      # BlockDetectedError / SessionExpiredError
    error: Optional[str] = None              # a plain failure (HTTP status, network...)
    end_of_content: bool = False             # a missing page past the last one

    @property
    def failed(self) -> bool:
        return self.problem is not None or self.error is not None


class FastHttpExtractor:
    def __init__(self, config: ExtractorConfig, *, sleep=time.sleep,
                 transport: Optional[Transport] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.config = config
        self._sleep = sleep
        self._transport = transport or default_transport
        self._clock = clock
        self.last_run: Optional[RunReport] = None
        self._validator = DynamicExtractor(config)    # one source of truth for validate_record
        self._parse: Optional[Callable[[str], _Element]] = None
        self._parse_lock = threading.Lock()
        self._rotator: Optional[ProxyRotator] = None
        self._cookies: List[dict] = []
        self._limiter = RateLimiter(config.http_fast.min_interval_seconds, sleep, clock)

    # ----- fetching ---------------------------------------------------

    def _headers_for(self, url: str) -> Dict[str, str]:
        headers = {
            "User-Agent": resolve_user_agent(self.config.resilience),
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        }
        cookie = cookie_header_for(url, self._cookies) if self._cookies else None
        if cookie:
            headers["Cookie"] = cookie
        return headers

    @staticmethod
    def _retry_after(response: HttpResponse) -> Optional[float]:
        value = response.headers.get("retry-after", "").strip()
        if value.isdigit():
            return min(float(value), MAX_RETRY_AFTER_SECONDS)
        return None

    def _fetch(self, url: str) -> HttpResponse:
        """One URL with retries and backoff. Raises _FetchFailed when it gives up."""
        s = self.config.resilience
        timeout = s.navigation_timeout_ms / 1000.0
        last = "no attempt made"
        for attempt in range(1, s.max_attempts + 1):
            self._limiter.acquire()
            proxy = self._rotator.next() if self._rotator else None   # may raise NoHealthyProxyError
            delay: Optional[float] = None
            try:
                response = self._transport(url, self._headers_for(url), timeout, proxy)
            except TransportError as exc:
                if proxy:
                    self._rotator.report_failure(proxy)
                last = self._rotator.scrub(exc) if self._rotator else str(exc)
            else:
                if proxy:
                    self._rotator.report_success(proxy)
                if response.status not in RETRY_STATUSES:
                    return response
                last = f"HTTP {response.status}"
                delay = self._retry_after(response)
            if attempt < s.max_attempts:
                self._sleep(delay if delay is not None else s.retry_base_delay * (2 ** (attempt - 1)))
        raise _FetchFailed(url, s.max_attempts, last)

    def _get_parser(self) -> Callable[[str], _Element]:
        with self._parse_lock:
            if self._parse is None:
                self._parse = load_html_parser(self.config.http_fast.parser)
            return self._parse

    # ----- one page ---------------------------------------------------

    def _fill(self, records: List[dict]) -> List[dict]:
        names = list(self.config.field_selectors)
        return [{n: r.get(n) for n in names} for r in records]

    @staticmethod
    def _title(html: str) -> str:
        match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        return " ".join(match.group(1).split()) if match else ""

    def _parse_response(self, response: HttpResponse, result: _PageResult) -> None:
        cfg = self.config
        is_json = "json" in response.content_type

        if is_json and cfg.xhr_capture is not None:
            try:
                payload = json.loads(response.text())
            except ValueError as exc:
                result.error = f"response was not valid JSON: {exc}"
                return
            records = extract_records_from_json(
                payload, cfg.xhr_capture.items_path, cfg.xhr_capture.field_map)
            result.records = self._fill(records)
            result.raw_count = len(records)
            return
        if is_json:
            result.error = ("got JSON but no xhr_capture: block is configured to map it "
                            "(set items_path and field_map)")
            return

        html = response.text()
        doc = self._get_parser()(html)
        tracker = FallbackTracker()
        items = doc.query_selector_all(cfg.item_selector)
        records = []
        for item in items:
            records.append({
                name: resolve_field_text(item, spec, name, tracker)
                for name, spec in cfg.field_selectors.items()
            })
        result.raw_count = len(records)

        session = cfg.session
        if session is not None and session.logged_in_selector:
            if doc.query_selector(session.logged_in_selector) is None:
                raise SessionExpiredError(
                    f"Saved session no longer works: {session.logged_in_selector!r} was not "
                    f"found at {response.url}. Run save-session to log in again.",
                    url=response.url, selector=session.logged_in_selector,
                )
        if cfg.healing.detect_blocks:
            raise_if_blocked(self._title(html), html, items_found=len(records), url=response.url)

        fields = cfg.healing.jsonld_fields
        if fields and not any(self._validator.validate_record(r) for r in records):
            structured = records_from_jsonld(html, fields, base_url=response.url)
            if structured:
                result.warnings.append(structured_fallback_warning(response.url, len(structured)))
                records = structured
        result.records = self._fill(records)
        result.warnings.extend(tracker.warnings(url=response.url))

        if cfg.next_selector:
            link = doc.query_selector(cfg.next_selector)
            result.next_href = (link.get_attribute("href") or None) if link else None

    def _fetch_page(self, url: str, page_number: int) -> _PageResult:
        result = _PageResult(url=url, page_number=page_number)
        template_mode = self.config.http_fast.page_url_template is not None
        try:
            response = self._fetch(url)
            status = response.status
            if status in (404, 410) and template_mode and page_number > self.config.http_fast.first_page:
                result.end_of_content = True
                return result
            if status >= 400:
                # A 403 / 401 page is often a challenge page: say so if it looks like one.
                if self.config.healing.detect_blocks and status in (401, 403, 429):
                    raise_if_blocked(self._title(response.text()), response.text(),
                                     items_found=0, url=url)
                result.error = f"HTTP {status}"
                return result
            self._parse_response(response, result)
        except _FetchFailed as exc:
            result.error = f"gave up after {exc.attempts} attempt(s): {exc.last}"
        except NoHealthyProxyError as exc:
            result.error = str(exc)
        except (BlockDetectedError, SessionExpiredError) as exc:
            result.problem = exc
        except ParserUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - a bad selector must fail the page, not the pool
            logger.exception("Could not process %s", url)
            result.error = f"could not process the page: {exc}"
        return result

    # ----- the run ----------------------------------------------------

    def _setup(self) -> None:
        cfg = self.config
        if cfg.proxies:
            resolved = resolve_proxy_specs(cfg.proxies)
            if any(p.lower().startswith("socks") for p in resolved):
                raise ProxyConfigError("mode: http_fast supports http and https proxies only")
            self._rotator = ProxyRotator(resolved)
        if cfg.session is not None:
            self._cookies = load_storage_state_cookies(cfg.session.storage_state_path)

    def _record_failure(self, result: _PageResult, report: RunReport, partial: list) -> None:
        """Record a failed page the way the browser engine does; raise in abort mode."""
        report.failed_urls.append(result.url)
        problem = result.problem
        if isinstance(problem, BlockDetectedError):
            label = "block page detected"
            report.blocked_urls.append(result.url)
            report.warnings.append(block_warning(problem))
            logger.error("Block page detected at %s (%s)", result.url, problem.marker)
        elif isinstance(problem, SessionExpiredError):
            label = "saved session expired"
            report.warnings.append({
                "code": WARNING_SESSION_EXPIRED, "url": result.url,
                "selector": problem.selector, "message": str(problem),
            })
            logger.error("%s", problem)
        else:
            label = "could not load"
            logger.error("Giving up on %s: %s", result.url, result.error)
        if self.config.resilience.on_page_failure == "abort":
            raise ExtractionError(
                f"Aborted: {label} {result.url}" if label == "could not load"
                else f"Aborted: {label} at {result.url}",
                list(partial), report,
            ) from problem

    def _accept(self, result: _PageResult, report: RunReport, records: list) -> None:
        valid = [r for r in result.records if self._validator.validate_record(r)]
        dropped = len(result.records) - len(valid)
        records.extend(valid)
        report.warnings.extend(result.warnings)
        report.pages_scraped += 1
        report.records_kept += len(valid)
        report.records_dropped += dropped
        logger.info("Page %d (%s): kept %d record(s), dropped %d",
                    result.page_number, result.url, len(valid), dropped)
        if not result.records:
            logger.warning("Page %d matched no items for %r - check item_selector",
                           result.page_number, self.config.item_selector)

    def run(self) -> list:
        """Fetch up to max_pages over plain HTTP and return the extracted records."""
        cfg = self.config
        fast = cfg.http_fast
        report = RunReport()
        self.last_run = report
        records: list = []
        self._setup()

        if fast.page_url_template:
            self._run_template(report, records)
        else:
            self._run_sequential(report, records)

        logger.info(
            "Run finished: %d page(s), %d record(s) kept, %d dropped, %d request(s) blocked, %d page(s) failed",
            report.pages_scraped, report.records_kept, report.records_dropped,
            report.blocked_requests, len(report.failed_urls),
        )
        return records

    def _run_template(self, report: RunReport, records: list) -> None:
        """Pages 1..max_pages from a URL template, fetched in concurrent batches."""
        cfg = self.config
        fast = cfg.http_fast
        numbers = range(fast.first_page, fast.first_page + cfg.max_pages)
        jobs = [(n, fast.page_url_template.replace("{page}", str(n))) for n in numbers]

        with ThreadPoolExecutor(max_workers=fast.max_concurrency) as pool:
            for start in range(0, len(jobs), fast.max_concurrency):
                batch = jobs[start:start + fast.max_concurrency]
                results = list(pool.map(lambda job: self._fetch_page(job[1], job[0]), batch))
                for result in results:
                    if result.failed:
                        self._record_failure(result, report, records)
                        return                          # "skip": keep what we have, stop here
                    if result.end_of_content:
                        logger.info("Page %d (%s) does not exist: end of results",
                                    result.page_number, result.url)
                        return
                    self._accept(result, report, records)
                    if result.raw_count == 0:
                        return                          # an empty page ends the listing

    def _run_sequential(self, report: RunReport, records: list) -> None:
        """No template: follow next_selector one page at a time."""
        cfg = self.config
        visited = set()
        current_url = cfg.base_url
        for page_number in range(1, cfg.max_pages + 1):
            if current_url in visited:
                logger.warning("Already scraped %s - stopping to avoid a loop", current_url)
                return
            visited.add(current_url)
            result = self._fetch_page(current_url, page_number)
            if result.failed:
                self._record_failure(result, report, records)
                return
            self._accept(result, report, records)
            if not result.next_href:
                return
            current_url = DynamicExtractor.resolve_next_url(current_url, result.next_href)