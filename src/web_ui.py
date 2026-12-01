"""
Secure web wrapper for the live demo.

    uvicorn src.web_ui:app --host 0.0.0.0 --port 7860

Endpoints
    GET  /                          the dashboard (templates/index.html)
    GET  /health                    liveness probe
    POST /api/demo-run              run one capped demo extraction, return stats + records + download links
    GET  /api/download/{id}/{fmt}   stream the xlsx / csv / json produced by a run

Safety rules enforced here (every one of them is covered by tests/test_web_ui.py):
    * a demo run never visits more than MAX_PAGES (2) pages, whatever the request says;
    * each client IP may start 6 runs per hour (HTTP 429), and the whole server has a global ceiling;
    * custom URLs must be public http(s) addresses: localhost, private LAN ranges, link-local and cloud
      metadata addresses are refused (HTTP 400), and the browser re-checks every request it makes,
      including redirects, with the same rules;
    * run ids are strict UUID4 values, and files are only served from inside the runs folder;
    * scraped text is untrusted, so spreadsheet cells that could be read as formulas are neutralised.

The in-memory limiter keeps its counts inside one process, so run exactly ONE worker (the Dockerfile does).
"""
from __future__ import annotations

import csv
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import socket
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook
from openpyxl.styles import Font
from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger("web_ui")


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """Read a positive integer setting from the environment; a bad value falls back to the default."""
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ settings

MAX_PAGES = 2                                   # hard cap for every web demo run; never read from a request
MAX_ITEMS_PER_PAGE = 200
RATE_LIMIT_RUNS = 6                             # runs per IP per window
RATE_LIMIT_WINDOW_S = 3600
GLOBAL_RUNS_PER_WINDOW = _env_int("DEMO_GLOBAL_RUNS_PER_HOUR", 120)
MAX_CONCURRENT_RUNS = _env_int("DEMO_MAX_CONCURRENT_RUNS", 2)
TRUSTED_PROXY_HOPS = _env_int("TRUSTED_PROXY_HOPS", 1, minimum=0)
ENABLE_PAGE_JS = os.environ.get("DEMO_ENABLE_JS", "0") == "1"

RUNS_ROOT = Path(os.environ.get("WEB_RUNS_DIR", "/tmp/web_runs"))
RUN_TTL_SECONDS = 3600
MAX_STORED_RUNS = 200
TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "templates" / "index.html"

NAV_TIMEOUT_MS = 15_000
RUN_DEADLINE_S = 45
MAX_URL_LENGTH = 2048
MAX_SELECTOR_LENGTH = 300
MAX_TITLE_LENGTH = 300
MAX_PRICE = 10_000_000.0
MAX_BODY_BYTES = 16 * 1024
USER_AGENT = "ExtractionDemo/1.0 (public demo; max 2 pages per run)"

RUN_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
ALLOWED_RESOURCE_TYPES = frozenset({"document", "xhr", "fetch", "script"})
NEXT_LINK_SELECTOR = "a[rel='next'], li.next > a, a.next, a[aria-label='Next'], a[aria-label='next']"


# ------------------------------------------------------------------- presets

@dataclass(frozen=True)
class Preset:
    url: str
    item_selector: str
    title_selector: str
    price_selector: str


# Public practice sites that exist for scraping demos. Add your own entries here; the keys are the
# `preset` values the dashboard sends.
PRESETS: Dict[str, Preset] = {
    "books": Preset("https://books.toscrape.com/", "article.product_pod", "h3 a", "p.price_color"),
    "ecommerce": Preset("https://books.toscrape.com/", "article.product_pod", "h3 a", "p.price_color"),
    "dynamic_js": Preset("https://toscrape.com", "div.quote", "span.text", "small.author"),
    "laptops": Preset(
        "https://webscraper.io/test-sites/e-commerce/static/computers/laptops",
        "div.thumbnail", "a.title", "h4.price",
    ),
}


# ------------------------------------------------------------------- errors

class UnsafeURLError(ValueError):
    """The URL is not an acceptable public address."""


class DemoRunError(Exception):
    """A run failed in a way the visitor should be told about; carries the HTTP status to answer with."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# ------------------------------------------------------------- URL validation

_BLOCKED_HOSTNAMES = frozenset({
    "localhost", "localhost.localdomain", "metadata", "metadata.google.internal", "instance-data",
})
_BLOCKED_SUFFIXES = (
    ".localhost", ".local", ".internal", ".localdomain", ".home.arpa", ".lan", ".intranet", ".corp",
)
_BLOCKED_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
    "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8",
))
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_LOOKALIKE = re.compile(r"[0-9a-fA-FxX.]+")
_CONTROL_OR_SPACE = re.compile(r"[\x00-\x20\x7f]")


def _is_public_address(ip) -> bool:
    """True only for a globally routable address. IPv6 forms that wrap an IPv4 address are unwrapped first."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.teredo is not None:
            return False
    for network in _BLOCKED_NETWORKS:
        if ip.version == network.version and ip in network:
            return False
    return bool(ip.is_global) and not ip.is_multicast


def _literal_ip(host: str):
    """Parse a host written as an IP address, including shorthand such as 127.1 or 2130706433."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if _IPV4_LOOKALIKE.fullmatch(host):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            return None
    return None


def _resolve_host(host: str) -> List[str]:
    """Every address the name resolves to (IPv4 and IPv6). Raises OSError when it does not resolve."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def validate_public_url(url: str, resolver: Optional[Callable[[str], List[str]]] = None) -> str:
    """Return the URL (without fragment) if it is a public http(s) address, else raise UnsafeURLError."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeURLError("A URL is required.")
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        raise UnsafeURLError("The URL is too long.")
    if _CONTROL_OR_SPACE.search(url):
        raise UnsafeURLError("The URL contains spaces or control characters.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError("The URL is not valid.") from exc
    if parts.scheme not in ("http", "https"):
        raise UnsafeURLError("Only http and https URLs are allowed.")
    if parts.username is not None or parts.password is not None:
        raise UnsafeURLError("URLs with a user name or password are not allowed.")
    if port not in (None, 80, 443):
        raise UnsafeURLError("Only the standard web ports (80 and 443) are allowed.")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeURLError("The URL has no host name.")
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeURLError("That URL points to an internal address.")

    literal = _literal_ip(host)
    if literal is not None:
        addresses = [literal]
    else:
        lookup = resolver or _resolve_host
        try:
            resolved = lookup(host)
        except OSError as exc:
            raise UnsafeURLError("That host name could not be resolved.") from exc
        if not resolved:
            raise UnsafeURLError("That host name could not be resolved.")
        try:
            addresses = [ipaddress.ip_address(str(a).split("%", 1)[0]) for a in resolved]
        except ValueError as exc:
            raise UnsafeURLError("That host name resolved to an invalid address.") from exc
    if not all(_is_public_address(a) for a in addresses):
        raise UnsafeURLError("That URL points to a private or internal address.")
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))


# --------------------------------------------------------------- rate limiter

class RateLimiter:
    """A sliding-window limiter kept in memory. Thread-safe; bounded number of tracked keys."""

    def __init__(self, limit: int, window_seconds: float, max_keys: int = 10_000,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._limit = limit
        self._window = window_seconds
        self._max_keys = max_keys
        self._clock = clock
        self._hits: Dict[str, deque] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> Tuple[bool, int]:
        """Record an attempt. Returns (allowed, seconds_until_a_slot_frees_up)."""
        now = self._clock()
        cutoff = now - self._window
        with self._lock:
            queue = self._hits.get(key)
            if queue is None:
                if len(self._hits) >= self._max_keys:
                    self._evict(cutoff)
                queue = self._hits[key] = deque()
            while queue and queue[0] <= cutoff:
                queue.popleft()
            if len(queue) >= self._limit:
                return False, max(1, int(math.ceil(queue[0] + self._window - now)))
            queue.append(now)
            return True, 0

    def _evict(self, cutoff: float) -> None:
        for key in [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]:
            del self._hits[key]
        if len(self._hits) >= self._max_keys:           # still full: drop the key that was quiet the longest
            del self._hits[min(self._hits, key=lambda k: self._hits[k][-1])]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


ip_limiter = RateLimiter(RATE_LIMIT_RUNS, RATE_LIMIT_WINDOW_S)
global_limiter = RateLimiter(GLOBAL_RUNS_PER_WINDOW, RATE_LIMIT_WINDOW_S)
_run_slots = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)


def client_ip(request: Request) -> str:
    """The caller's IP. Behind a proxy that appends to X-Forwarded-For, the entry TRUSTED_PROXY_HOPS from the
    right is the one the proxy itself saw; anything further left was written by the caller and is ignored."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if TRUSTED_PROXY_HOPS > 0 and forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if len(parts) >= TRUSTED_PROXY_HOPS:
            try:
                return str(ipaddress.ip_address(parts[-TRUSTED_PROXY_HOPS]))
            except ValueError:
                pass
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(ip: str) -> None:
    allowed, retry = ip_limiter.hit(ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Demo limit reached ({RATE_LIMIT_RUNS} runs per hour). Please try again later.",
            headers={"Retry-After": str(retry)},
        )
    allowed, retry = global_limiter.hit("all")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="The demo is very busy right now. Please try again later.",
            headers={"Retry-After": str(retry)},
        )


# ------------------------------------------------------------- run id and files

EXPORT_FILES = {"xlsx": "results.xlsx", "csv": "results.csv", "json": "results.json"}
EXPORT_MEDIA_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv; charset=utf-8",
    "json": "application/json",
}


def require_run_id(value: str) -> str:
    """Only a canonical lowercase UUID4 is accepted; anything else (including path pieces) is an HTTP 400."""
    if not isinstance(value, str) or not RUN_ID_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail="Invalid run id.")
    return value


def _export_path(run_id: str, fmt: str) -> Optional[Path]:
    """The file for this run and format, or None. The resolved path must stay inside RUNS_ROOT."""
    root = RUNS_ROOT.resolve()
    candidate = root / run_id / EXPORT_FILES[fmt]
    if candidate.is_symlink() or not candidate.is_file():
        return None
    resolved = candidate.resolve()
    if root not in resolved.parents:
        return None
    return resolved


def purge_old_runs(root: Optional[Path] = None, ttl: Optional[int] = None, now: Optional[float] = None,
                   max_runs: Optional[int] = None) -> int:
    """Delete run folders older than the TTL and the oldest ones beyond the cap. Returns how many were removed.
    Only folders named like a UUID4 are ever touched."""
    root = Path(root) if root is not None else RUNS_ROOT
    ttl = RUN_TTL_SECONDS if ttl is None else ttl
    now = time.time() if now is None else now
    max_runs = MAX_STORED_RUNS if max_runs is None else max_runs
    removed = 0
    try:
        found = []
        for child in root.iterdir():
            if RUN_ID_RE.fullmatch(child.name) and child.is_dir() and not child.is_symlink():
                found.append((child.stat().st_mtime, child))
    except OSError:
        return 0
    found.sort(key=lambda item: item[0])
    keep = []
    for modified, folder in found:
        if now - modified > ttl:
            shutil.rmtree(folder, ignore_errors=True)
            removed += 1
        else:
            keep.append(folder)
    for folder in keep[: max(0, len(keep) - max_runs)]:
        shutil.rmtree(folder, ignore_errors=True)
        removed += 1
    return removed


# ---------------------------------------------------------------- the request

_BLANK = ("preset", "url", "item_selector", "title_selector", "price_selector")
_ENGINE_PREFIX = re.compile(r"^\s*(?:[A-Za-z-]+\s*=|//|\()")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class DemoRunRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")       # a client-sent max_pages (or anything else) is ignored

    preset: Optional[str] = Field(default=None, max_length=64)
    url: Optional[str] = Field(default=None, max_length=MAX_URL_LENGTH)
    item_selector: Optional[str] = Field(default=None, max_length=MAX_SELECTOR_LENGTH)
    title_selector: Optional[str] = Field(default=None, max_length=MAX_SELECTOR_LENGTH)
    price_selector: Optional[str] = Field(default=None, max_length=MAX_SELECTOR_LENGTH)

    @field_validator(*_BLANK, mode="before")
    @classmethod
    def _blank_is_none(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value


@dataclass(frozen=True)
class ExtractionSpec:
    url: str
    item_selector: str
    title_selector: str
    price_selector: str
    max_pages: int


def _clean_selector(value: Optional[str], label: str) -> str:
    if not value:
        raise DemoRunError(400, f"{label} is required for a custom run.")
    if _CONTROL.search(value):
        raise DemoRunError(400, f"{label} contains invalid characters.")
    if ">>" in value or _ENGINE_PREFIX.match(value):
        raise DemoRunError(400, f"{label} must be a plain CSS selector.")
    return value


def build_spec(payload: DemoRunRequest) -> ExtractionSpec:
    """Turn the request into a checked spec. Presets are fixed server-side; custom URLs are validated."""
    name = (payload.preset or "custom").lower()
    if name != "custom":
        preset = PRESETS.get(name)
        if preset is None:
            raise DemoRunError(400, "Unknown preset. Choose one of: " + ", ".join(sorted(PRESETS)) + ", custom.")
        return ExtractionSpec(preset.url, preset.item_selector, preset.title_selector,
                              preset.price_selector, MAX_PAGES)
    try:
        url = validate_public_url(payload.url or "")
    except UnsafeURLError as exc:
        raise DemoRunError(400, f"That URL is not allowed: {exc}") from exc
    return ExtractionSpec(
        url=url,
        item_selector=_clean_selector(payload.item_selector, "Item selector"),
        title_selector=_clean_selector(payload.title_selector, "Title selector"),
        price_selector=_clean_selector(payload.price_selector, "Price selector"),
        max_pages=MAX_PAGES,
    )


# ----------------------------------------------------------------- extraction

@dataclass(frozen=True)
class RawItem:
    title: str
    price: str
    page: int


def _make_route_guard():
    """A request filter for the browser: only public http(s) addresses, only the resource types the demo needs.
    It runs for every request, including each redirect hop, so a public page cannot send the browser inward."""
    seen: Dict[str, List[str]] = {}

    def resolver(host: str) -> List[str]:
        if host not in seen:
            seen[host] = _resolve_host(host)
        return seen[host]

    def guard(route) -> None:
        request = route.request
        try:
            if request.resource_type not in ALLOWED_RESOURCE_TYPES:
                route.abort("blockedbyclient")
                return
            validate_public_url(request.url, resolver=resolver)
        except UnsafeURLError:
            route.abort("blockedbyclient")
            return
        except Exception:                               # a filter that cannot decide must refuse
            route.abort("failed")
            return
        route.continue_()

    return guard


def _find_next_url(page) -> Optional[str]:
    """The next page's address if the page has an obvious next link on the same site, else None."""
    link = page.query_selector(NEXT_LINK_SELECTOR)
    if link is None:
        return None
    href = (link.get_attribute("href") or "").strip()
    if not href:
        return None
    current = page.url
    candidate = urljoin(current, href)
    try:
        candidate = validate_public_url(candidate)
    except UnsafeURLError:
        return None
    if candidate == current or urlsplit(candidate).hostname != urlsplit(current).hostname:
        return None
    return candidate


_COLLECT_JS = """(elements, args) => elements.slice(0, args.limit).map((el) => {
    const t = el.querySelector(args.title);
    const p = el.querySelector(args.price);
    return {
        title: t ? (t.getAttribute('title') || t.textContent || '') : '',
        price: p ? (p.textContent || '') : '',
    };
})"""
_SELECTOR_PROBLEM_HINTS = ("not a valid selector", "syntaxerror", "unexpected token", "invalid selector")


def extract_items(spec: ExtractionSpec) -> List[RawItem]:
    """Open the page(s) in headless Chromium and read the title and price of every item.

    Visits at most spec.max_pages pages. JavaScript on the target page is off unless DEMO_ENABLE_JS=1, so the
    demo only reads the static page. The browser flag --no-sandbox is needed inside most containers and is
    acceptable here because the container is the isolation boundary and no page script runs by default.
    """
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise DemoRunError(503, "The browser engine is not available on this server.") from exc

    deadline = time.monotonic() + RUN_DEADLINE_S
    items: List[RawItem] = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            try:
                context = browser.new_context(
                    user_agent=USER_AGENT, java_script_enabled=ENABLE_PAGE_JS, accept_downloads=False,
                    service_workers="block", viewport={"width": 1280, "height": 800})
                context.route("**/*", _make_route_guard())
                page = context.new_page()
                page.set_default_timeout(NAV_TIMEOUT_MS)
                page.set_default_navigation_timeout(NAV_TIMEOUT_MS)
                url: Optional[str] = spec.url
                for page_number in range(1, spec.max_pages + 1):
                    if url is None or time.monotonic() > deadline:
                        break
                    response = page.goto(url, wait_until="domcontentloaded")
                    if response is None or response.status >= 400:
                        status = "no response" if response is None else f"HTTP {response.status}"
                        raise DemoRunError(502, f"The target site did not return a usable page ({status}).")
                    try:
                        rows = page.eval_on_selector_all(spec.item_selector, _COLLECT_JS, {
                            "limit": MAX_ITEMS_PER_PAGE,
                            "title": spec.title_selector,
                            "price": spec.price_selector,
                        })
                    except PlaywrightError as exc:
                        if any(hint in str(exc).lower() for hint in _SELECTOR_PROBLEM_HINTS):
                            raise DemoRunError(400, "One of the CSS selectors is not valid.") from exc
                        raise
                    items.extend(RawItem(str(r.get("title", "")), str(r.get("price", "")), page_number)
                                 for r in rows)
                    url = _find_next_url(page) if page_number < spec.max_pages else None
            finally:
                browser.close()
    except DemoRunError:
        raise
    except PlaywrightTimeout as exc:
        raise DemoRunError(504, "The target site took too long to respond.") from exc
    except PlaywrightError as exc:
        logger.warning("Browser error during a demo run: %s", str(exc).splitlines()[0] if str(exc) else exc)
        raise DemoRunError(502, "The target site could not be loaded.") from exc
    return items


# ------------------------------------------------------------------- cleaning

_WHITESPACE = re.compile(r"\s+")
_NUMBER = re.compile(r"\d(?:[\d.,\s\u00a0\u202f]*\d)?")
_CURRENCY_SYMBOLS = {"$": "USD", "£": "GBP", "€": "EUR", "¥": "JPY", "₹": "INR", "₦": "NGN"}
_CURRENCY_CODE = re.compile(r"(?<![A-Za-z])([A-Za-z]{3})(?![A-Za-z])")
_CODE_ALIASES = {"KSH": "KES"}


def parse_price(text: str) -> Tuple[Optional[float], Optional[str]]:
    """(amount, currency) from text such as '£1,299.99', '12,50 €' or 'KSh 1,200'. Amount is None if unreadable."""
    text = _WHITESPACE.sub(" ", text or "").strip()
    currency = next((code for symbol, code in _CURRENCY_SYMBOLS.items() if symbol in text), None)
    if currency is None:
        match = _CURRENCY_CODE.search(text)
        if match:
            code = match.group(1).upper()
            currency = _CODE_ALIASES.get(code, code)
    number = _NUMBER.search(text)
    if number is None:
        return None, currency
    digits = re.sub(r"[\s\u00a0\u202f]", "", number.group(0))
    if "." in digits and "," in digits:
        decimal = "." if digits.rfind(".") > digits.rfind(",") else ","
        thousands = "," if decimal == "." else "."
        digits = digits.replace(thousands, "").replace(decimal, ".")
    elif "," in digits:
        digits = digits.replace(",", ".") if re.fullmatch(r"\d+,\d{1,2}", digits) else digits.replace(",", "")
    elif digits.count(".") > 1:
        digits = digits.replace(".", "")
    try:
        amount = round(float(digits), 2)
    except ValueError:
        return None, currency
    if not math.isfinite(amount) or amount < 0 or amount > MAX_PRICE:
        return None, currency
    return amount, currency


@dataclass(frozen=True)
class CleanRecord:
    title: str
    price: Optional[float]
    currency: Optional[str]
    price_raw: str
    page: int
    status: str                                     # "valid" or "quarantined"
    reason: str                                     # empty for valid records

    def as_dict(self) -> dict:
        return {"title": self.title, "price": self.price, "currency": self.currency,
                "price_raw": self.price_raw, "page": self.page, "status": self.status, "reason": self.reason}


def clean_items(raw_items: List[RawItem]) -> List[CleanRecord]:
    """Normalise text, parse prices, and quarantine anything unusable instead of dropping it silently."""
    records: List[CleanRecord] = []
    seen = set()
    for raw in raw_items:
        title = _WHITESPACE.sub(" ", raw.title or "").strip()[:MAX_TITLE_LENGTH]
        price_raw = _WHITESPACE.sub(" ", raw.price or "").strip()[:60]
        price, currency = parse_price(price_raw)
        reason = ""
        if not title:
            reason = "missing title"
        elif not price_raw:
            reason = "missing price"
        elif price is None:
            reason = "unreadable price"
        elif (title.lower(), price) in seen:
            reason = "duplicate of an earlier record"
        if reason:
            records.append(CleanRecord(title, price, currency, price_raw, raw.page, "quarantined", reason))
            continue
        seen.add((title.lower(), price))
        records.append(CleanRecord(title, price, currency, price_raw, raw.page, "valid", ""))
    return records


# -------------------------------------------------------------------- exports

def _csv_safe(value):
    """Stop a spreadsheet from reading scraped text as a formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def write_exports(run_dir: Path, records: List[CleanRecord], stats: dict) -> None:
    """Write results.xlsx, results.csv and results.json into run_dir."""
    columns = ["status", "title", "price", "currency", "price_raw", "page", "reason"]

    with open(run_dir / EXPORT_FILES["csv"], "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for record in records:
            row = record.as_dict()
            writer.writerow([_csv_safe(row[c]) if row[c] is not None else "" for c in columns])

    document = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stats": stats,
        "records": [r.as_dict() for r in records],
    }
    with open(run_dir / EXPORT_FILES["json"], "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)

    workbook = Workbook()
    valid_sheet = workbook.active
    valid_sheet.title = "Valid"
    quarantine_sheet = workbook.create_sheet("Quarantined")
    sheets = (
        (valid_sheet, ["Title", "Price", "Currency", "Raw price", "Page"], [r for r in records if r.status == "valid"],
         lambda r: [r.title, r.price, r.currency, r.price_raw, r.page]),
        (quarantine_sheet, ["Title", "Raw price", "Page", "Reason"], [r for r in records if r.status != "valid"],
         lambda r: [r.title, r.price_raw, r.page, r.reason]),
    )
    for sheet, headers, rows, shape in sheets:
        sheet.append(headers)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for record in rows:
            sheet.append(shape(record))
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"            # always text, never a formula
        for index, header in enumerate(headers, start=1):
            sheet.column_dimensions[chr(64 + index)].width = 60 if header == "Title" else 18
        sheet.freeze_panes = "A2"
    workbook.save(run_dir / EXPORT_FILES["xlsx"])


def run_demo_pipeline(spec: ExtractionSpec) -> dict:
    """Extract, clean and export one capped demo run. Returns the JSON body for /api/demo-run."""
    started = time.perf_counter()
    raw_items = extract_items(spec)
    if not raw_items:
        raise DemoRunError(422, "No items matched the item selector on that page. Check the selectors.")
    records = clean_items(raw_items)
    valid = sum(1 for r in records if r.status == "valid")
    stats = {
        "total": len(records),
        "valid": valid,
        "quarantined": len(records) - valid,
        "duration_s": round(time.perf_counter() - started, 2),
    }

    run_id = str(uuid.uuid4())
    RUNS_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    run_dir = RUNS_ROOT / run_id
    run_dir.mkdir(mode=0o700)
    try:
        write_exports(run_dir, records, stats)
    except Exception:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    return {
        "run_id": run_id,
        "stats": stats,
        "records": [r.as_dict() for r in records],
        "downloads": {fmt: f"/api/download/{run_id}/{fmt}" for fmt in EXPORT_FILES},
    }


# ------------------------------------------------------------------------ app

app = FastAPI(title="Extraction demo", docs_url=None, redoc_url=None, openapi_url=None)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def protective_headers(request: Request, call_next):
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return JSONResponse({"detail": "Request body too large."}, status_code=413)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    try:
        html = TEMPLATE_PATH.read_text(encoding="utf-8")
    except OSError:
        logger.error("Dashboard template not found at %s", TEMPLATE_PATH)
        raise HTTPException(status_code=500, detail="The dashboard template is missing on this server.")
    return HTMLResponse(html)


@app.get("/health")
def health() -> dict:
    return {"status": "healthy"}


@app.post("/api/demo-run")
def demo_run(payload: DemoRunRequest, request: Request) -> dict:
    enforce_rate_limit(client_ip(request))
    try:
        spec = build_spec(payload)
    except DemoRunError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    purge_old_runs()
    if not _run_slots.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="The demo is busy with other runs. Try again in a moment.",
                            headers={"Retry-After": "10"})
    try:
        result = run_demo_pipeline(spec)
    except DemoRunError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except Exception:
        logger.exception("Unexpected failure in a demo run")
        raise HTTPException(status_code=500, detail="The demo run failed unexpectedly.")
    finally:
        _run_slots.release()
    logger.info("Demo run %s finished: %s", result["run_id"], result["stats"])
    return result


@app.get("/api/download/{run_id:path}/{fmt}")
def download(run_id: str, fmt: str) -> FileResponse:
    run_id = require_run_id(run_id)
    if fmt not in EXPORT_FILES:
        raise HTTPException(status_code=400, detail="Format must be xlsx, csv or json.")
    path = _export_path(run_id, fmt)
    if path is None:
        raise HTTPException(status_code=404, detail="That run was not found. Results are kept for one hour.")
    return FileResponse(path, media_type=EXPORT_MEDIA_TYPES[fmt], filename=f"extraction-{run_id[:8]}.{fmt}",
                        headers={"X-Content-Type-Options": "nosniff"})
