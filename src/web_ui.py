"""
Secure web wrapper for the live demo.

    uvicorn src.web_ui:app --host 0.0.0.0 --port 7860

Endpoints
    GET  /                          the dashboard (templates/index.html)
    GET  /health                    liveness probe
    POST /api/demo-run              run one capped demo extraction, return items + counts + download links
    GET  /api/download/{id}/{fmt}   stream the xlsx / csv / json produced by a run

A visitor never types a CSS selector. They click a preset or paste one URL; when no selectors are sent the server
looks at the page and finds the repeating items, their titles and their prices by itself
(`auto_detect_selectors`), trying four layers in order until at least three items turn up:
    1. embedded data: JSON-LD (Product, JobPosting, RealEstateListing, Vehicle, ItemList) and Next.js __NEXT_DATA__
    2. repeating containers (div, article, li) and table rows, with zebra and column classes normalised away
    3. links that share a URL pattern, walked up to the card around them
    4. the same three layers once more on the page as rendered with JavaScript (DEMO_AUTO_JS_FALLBACK)

Answers a client should expect from POST /api/demo-run: 200 with the items; 400 for a bad request or unsafe URL;
403 when the target site's firewall refuses this server; 422 when no repeating list is recognised; 429 when the
visitor's 3 free trials are used (or the server is busy); 502 when the target answers with an error;
503 / 504 when the demo is busy or the target is slow. A 403 or 422 is a normal outcome for some sites, not a
failure of the demo: the dashboard turns both into a "request a free sample" card.

Safety rules enforced here (every one of them is covered by tests/test_web_ui.py):
    * a demo run never visits more than MAX_PAGES (2) pages, whatever the request says;
    * each client IP gets MAX_DEMO_TRIALS (3) free runs (HTTP 429 after that), and the whole server has a ceiling;
    * custom URLs must be public http(s) addresses: localhost, private LAN ranges, link-local and cloud
      metadata addresses are refused (HTTP 400), and the browser re-checks every request it makes,
      including redirects, with the same rules;
    * run ids are strict UUID4 values, and files are only served from inside the runs folder;
    * scraped text is untrusted, so spreadsheet cells that could be read as formulas are neutralised.

Optional DEMO_PROXY_URL (http, https or socks5) sends the demo browser through one approved network exit point,
for example a regional one. The credentials stay out of logs and responses (they are masked). A 403 is never
retried through another route: the visitor is told, and the site owner's decision stands.

The in-memory limiter keeps its counts inside one process, so run exactly ONE worker (the Dockerfile does).
"""
from __future__ import annotations

import csv
from decimal import Decimal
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
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook
from openpyxl.styles import Font
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.browser import mask_proxy, playwright_proxy
from src.healer import extract_jsonld_blocks, find_block_marker, flatten_product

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
MAX_DEMO_TRIALS = 3                             # free runs per visitor IP; never read from a request
RATE_LIMIT_RUNS = MAX_DEMO_TRIALS               # (older name, kept for readers of the tests)
RATE_LIMIT_WINDOW_S = _env_int("DEMO_TRIAL_WINDOW_HOURS", 24) * 3600
GLOBAL_WINDOW_S = 3600
GLOBAL_RUNS_PER_WINDOW = _env_int("DEMO_GLOBAL_RUNS_PER_HOUR", 120)
TRIALS_EXHAUSTED_MESSAGE = (
    "All 3 free demo trials have been used. Choose a plan below to run unlimited extractions.")
MAX_CONCURRENT_RUNS = _env_int("DEMO_MAX_CONCURRENT_RUNS", 2)
TRUSTED_PROXY_HOPS = _env_int("TRUSTED_PROXY_HOPS", 1, minimum=0)
ENABLE_PAGE_JS = os.environ.get("DEMO_ENABLE_JS", "0") == "1"
# Auto-detect mode reads the page without scripts first; if that finds no repeating items it tries once more with
# scripts on (many catalogs are built in the browser). Set DEMO_AUTO_JS_FALLBACK=0 to forbid that second try.
AUTO_JS_FALLBACK = os.environ.get("DEMO_AUTO_JS_FALLBACK", "1") == "1"

# Optional egress proxy for the demo browser. Read at call time from this module variable so it can be set from
# the environment (Render, Docker) without a code change. Never logged or returned unmasked.
DEMO_PROXY_URL = os.getenv("DEMO_PROXY_URL", "").strip()
TRIALS_HEADER = "X-Trials-Remaining"
FIREWALL_MESSAGE = (
    "This website blocks public cloud servers or requires a member login password. Request a free sample "
    "spreadsheet below and we'll extract it using our private setup.")
NO_LIST_MESSAGE = (
    "We couldn't find a repeating list of items on that page. Try pasting a category, shop, or search-results "
    "page that shows multiple items at once.")
BAD_REQUEST_MESSAGE = (
    "We couldn't read that request. Please paste a full website address (starting with http:// or https://) "
    "or choose one of the examples.")
CUSTOM_SETTINGS_MESSAGE = "One of the custom settings is missing or is not in a form we can use."
SITE_ERROR_MESSAGE = (
    "That website returned an error page, so we couldn't read it. Please check that the address opens in your "
    "own browser, then try again.")
SITE_SLOW_MESSAGE = "That website took too long to respond. Please try again in a moment."
SITE_UNREACHABLE_MESSAGE = "We couldn't open that website. Please check the address and try again."
SERVICE_DOWN_MESSAGE = "The extraction service is temporarily unavailable. Please try again later."
SOMETHING_WRONG_MESSAGE = "Something went wrong on our side. Please try again in a moment."

RUNS_ROOT = Path(os.environ.get("WEB_RUNS_DIR", "/tmp/web_runs"))
RUN_TTL_SECONDS = 3600
MAX_STORED_RUNS = 200
TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "templates" / "index.html"

NAV_TIMEOUT_MS = 15_000
JS_SETTLE_MS = 8_000                            # how long a script-built page may take to show its items
MAX_HTML_CHARS = 2_000_000                      # larger pages are cut before the detector reads them
RUN_DEADLINE_S = 45
MAX_URL_LENGTH = 2048
MAX_SELECTOR_LENGTH = 300
MAX_TITLE_LENGTH = 300
MAX_PRICE = 10_000_000_000.0                     # real-estate and vehicle prices run into the tens of millions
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
    enable_js: bool = False                         # True: always render with scripts, whatever DEMO_ENABLE_JS says
    value_is_price: bool = True                     # False: the second field is plain text (an author), not a price
    details_selector: str = ""                      # optional third field: a badge, a stock note, a location


# Public practice sites that exist for scraping demos. Add your own entries here; the keys are the
# `preset` values the dashboard sends.
PRESETS: Dict[str, Preset] = {
    "books": Preset("https://books.toscrape.com/", "article.product_pod", "h3 a", "p.price_color",
                    details_selector="p.availability"),
    "ecommerce": Preset("https://books.toscrape.com/", "article.product_pod", "h3 a", "p.price_color",
                        details_selector="p.availability"),
    # This catalog is drawn by a script, so it is always rendered with JavaScript on. It has no prices; the
    # second field is the author, kept as text.
    "dynamic_js": Preset("https://quotes.toscrape.com/js/", "div.quote", "span.text", "small.author",
                         enable_js=True, value_is_price=False, details_selector="div.tags"),
    "laptops": Preset(
        "https://webscraper.io/test-sites/e-commerce/static/computers/laptops",
        "div.thumbnail", "a.title", "h4.price", details_selector="p.description",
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
        raise UnsafeURLError("Please enter a website address.")
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        raise UnsafeURLError("That web address is too long.")
    if _CONTROL_OR_SPACE.search(url):
        raise UnsafeURLError("That web address contains spaces or unusual characters.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError("That doesn't look like a valid web address.") from exc
    if parts.scheme not in ("http", "https"):
        raise UnsafeURLError("Please enter an address that starts with http:// or https://.")
    if parts.username is not None or parts.password is not None:
        raise UnsafeURLError("Web addresses that contain a user name or password are not allowed.")
    if port not in (None, 80, 443):
        raise UnsafeURLError("Only standard website addresses are allowed (no custom port numbers).")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeURLError("That web address has no website name in it.")
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeURLError("That address belongs to a private network, so it can't be used in the public demo.")

    literal = _literal_ip(host)
    if literal is not None:
        addresses = [literal]
    else:
        lookup = resolver or _resolve_host
        try:
            resolved = lookup(host)
        except OSError as exc:
            raise UnsafeURLError("We couldn't find that website. Please check the spelling of the address.") from exc
        if not resolved:
            raise UnsafeURLError("We couldn't find that website. Please check the spelling of the address.")
        try:
            addresses = [ipaddress.ip_address(str(a).split("%", 1)[0]) for a in resolved]
        except ValueError as exc:
            raise UnsafeURLError("We couldn't find that website. Please check the spelling of the address.") from exc
    if not all(_is_public_address(a) for a in addresses):
        raise UnsafeURLError("That address belongs to a private network, so it can't be used in the public demo.")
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

    def used(self, key: str) -> int:
        """How many attempts this key currently has inside the window."""
        cutoff = self._clock() - self._window
        with self._lock:
            queue = self._hits.get(key)
            if not queue:
                return 0
            return sum(1 for stamp in queue if stamp > cutoff)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


ip_limiter = RateLimiter(RATE_LIMIT_RUNS, RATE_LIMIT_WINDOW_S)
global_limiter = RateLimiter(GLOBAL_RUNS_PER_WINDOW, GLOBAL_WINDOW_S)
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


def enforce_rate_limit(ip: str) -> int:
    """Count this attempt. Raises HTTP 429 when the visitor has used all free trials (or the server is busy).
    Returns how many free trials the visitor has left after this one."""
    allowed, retry = ip_limiter.hit(ip)
    if not allowed:
        raise HTTPException(status_code=429, detail=TRIALS_EXHAUSTED_MESSAGE,
                            headers={"Retry-After": str(retry), TRIALS_HEADER: "0"})
    allowed, retry = global_limiter.hit("all")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="The demo is very busy right now. Please try again in a few minutes.",
            headers={"Retry-After": str(retry), TRIALS_HEADER: str(max(0, MAX_DEMO_TRIALS - ip_limiter.used(ip)))},
        )
    return max(0, MAX_DEMO_TRIALS - ip_limiter.used(ip))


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
        raise HTTPException(status_code=400, detail="That download link is not valid.")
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
    """What the dashboard sends. The three selectors are optional: leave them out and the server finds them."""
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
    item_selector: Optional[str]                    # None means "find them for me" (auto-detection)
    title_selector: Optional[str]
    price_selector: Optional[str]
    max_pages: int
    enable_js: bool = False
    value_is_price: bool = True
    next_selector: Optional[str] = None
    details_selectors: Tuple[str, ...] = ()         # the optional third field (location, size, stock, badge)
    source: str = "manual"                          # preset | manual | json_ld | next_data | auto_dom | auto_table | url_cluster

    @property
    def needs_detection(self) -> bool:
        return not self.item_selector


def _clean_selector(value: Optional[str], label: str) -> str:
    if not value:
        raise DemoRunError(400, CUSTOM_SETTINGS_MESSAGE)
    if _CONTROL.search(value):
        raise DemoRunError(400, CUSTOM_SETTINGS_MESSAGE)
    if ">>" in value or _ENGINE_PREFIX.match(value):
        raise DemoRunError(400, CUSTOM_SETTINGS_MESSAGE)
    return value


def build_spec(payload: DemoRunRequest) -> ExtractionSpec:
    """Turn the request into a checked spec. Presets are fixed server-side; custom URLs are validated.
    A custom URL with no selectors is accepted and detected later; selectors are all-or-nothing."""
    name = (payload.preset or "custom").lower()
    if name != "custom":
        preset = PRESETS.get(name)
        if preset is None:
            raise DemoRunError(400, "That example is not available. Please choose one of the examples on the page, "
                                "or paste a website address.")
        return ExtractionSpec(preset.url, preset.item_selector, preset.title_selector, preset.price_selector,
                              MAX_PAGES, enable_js=preset.enable_js or ENABLE_PAGE_JS,
                              value_is_price=preset.value_is_price, source="preset",
                              details_selectors=(preset.details_selector,) if preset.details_selector else ())
    try:
        url = validate_public_url(payload.url or "")
    except UnsafeURLError as exc:
        raise DemoRunError(400, str(exc)) from exc
    given = [payload.item_selector, payload.title_selector, payload.price_selector]
    if not any(given):
        return ExtractionSpec(url, None, None, None, MAX_PAGES, enable_js=ENABLE_PAGE_JS, source="auto_dom")
    if not all(given):
        raise DemoRunError(400, "Please send just the website address and we will find the items automatically.")
    return ExtractionSpec(
        url=url,
        item_selector=_clean_selector(payload.item_selector, "Item selector"),
        title_selector=_clean_selector(payload.title_selector, "Title selector"),
        price_selector=_clean_selector(payload.price_selector, "Price selector"),
        max_pages=MAX_PAGES,
        enable_js=ENABLE_PAGE_JS,
        source="manual",
    )


# ----------------------------------------------------------------- extraction

@dataclass(frozen=True)
class RawItem:
    title: str
    price: str
    page: int
    details: str = ""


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


def _find_next_url(page, next_selector: Optional[str] = None) -> Optional[str]:
    """The next page's address if the page has an obvious next link on the same site, else None."""
    selectors = [next_selector] if next_selector else []
    selectors.append(NEXT_LINK_SELECTOR)
    link = None
    for selector in selectors:
        try:
            link = page.query_selector(selector)
        except Exception:                               # a detected selector that the browser dislikes is skipped
            link = None
        if link is not None:
            break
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
    const parts = [];
    for (const selector of (args.details || [])) {
        const d = el.querySelector(selector);
        const text = d ? (d.textContent || '').replace(/\\s+/g, ' ').trim() : '';
        if (text && !parts.includes(text)) parts.push(text);
    }
    return {
        title: t ? (t.getAttribute('title') || t.textContent || '') : '',
        price: p ? (p.textContent || '') : '',
        details: parts.join(' \u00b7 '),
    };
})"""
_SELECTOR_PROBLEM_HINTS = ("not a valid selector", "syntaxerror", "unexpected token", "invalid selector")


def _load_playwright():
    """(sync_playwright, Error, TimeoutError), imported lazily so the module works without a browser installed."""
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise DemoRunError(503, SERVICE_DOWN_MESSAGE) from exc
    return sync_playwright, PlaywrightError, PlaywrightTimeout


_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})


def _proxy_settings() -> Optional[dict]:
    """The DEMO_PROXY_URL as Playwright's proxy dict (credentials as separate fields), or None when it is unset
    or not a usable proxy URL (then it is ignored with a masked warning, never a crash)."""
    raw = (DEMO_PROXY_URL or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        usable = (parts.scheme.lower() in _PROXY_SCHEMES and bool(parts.hostname)
                  and not _CONTROL_OR_SPACE.search(raw))
        if usable:
            parts.port                                  # a malformed port raises ValueError
    except ValueError:
        usable = False
    if not usable:
        logger.warning("DEMO_PROXY_URL is set but is not a valid proxy URL; ignoring it (%s)", mask_proxy(raw))
        return None
    return playwright_proxy(raw)


def _mask_secrets(text: Any) -> str:
    """Remove the proxy URL and its credentials from text that is about to be logged."""
    cleaned = str(text)
    raw = (DEMO_PROXY_URL or "").strip()
    if raw:
        cleaned = cleaned.replace(raw, mask_proxy(raw))
        parts = urlsplit(raw)
        for secret in (parts.username, parts.password):
            if secret and len(secret) >= 4:
                cleaned = cleaned.replace(secret, "***")
    return cleaned


def _first_line(exc: BaseException) -> str:
    text = str(exc)
    return _mask_secrets(text.splitlines()[0] if text else type(exc).__name__)


def _new_page(playwright, enable_js: bool):
    """A headless Chromium page behind the request guard. The caller must close the returned browser."""
    launch_options: Dict[str, Any] = {
        "headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]}
    proxy = _proxy_settings()
    if proxy is not None:
        launch_options["proxy"] = proxy
    browser = playwright.chromium.launch(**launch_options)
    try:
        context = browser.new_context(
            user_agent=USER_AGENT, java_script_enabled=enable_js, accept_downloads=False,
            service_workers="block", viewport={"width": 1280, "height": 800})
        context.route("**/*", _make_route_guard())
        page = context.new_page()
        page.set_default_timeout(NAV_TIMEOUT_MS)
        page.set_default_navigation_timeout(NAV_TIMEOUT_MS)
    except Exception:
        browser.close()
        raise
    return browser, page


def _check_response(response) -> None:
    if response is not None and response.status in (401, 403):
        raise DemoRunError(403, FIREWALL_MESSAGE)
    if response is None or response.status >= 400:
        raise DemoRunError(502, SITE_ERROR_MESSAGE)


def _page_title(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.IGNORECASE | re.DOTALL)
    return _WHITESPACE.sub(" ", match.group(1)).strip() if match else ""


def _looks_blocked(html: str) -> bool:
    """True when a page that yielded no items is a verification or access-denied page, not an empty catalog."""
    return find_block_marker(_page_title(html), html, items_found=0) is not None


def fetch_page_html(url: str, enable_js: bool) -> str:
    """The page's HTML as the browser sees it (after scripts when enable_js). Used only to find the selectors."""
    sync_playwright, PlaywrightError, PlaywrightTimeout = _load_playwright()
    try:
        with sync_playwright() as playwright:
            browser, page = _new_page(playwright, enable_js)
            try:
                _check_response(page.goto(url, wait_until="domcontentloaded"))
                if enable_js:
                    with suppress(PlaywrightTimeout):
                        page.wait_for_selector("body", timeout=JS_SETTLE_MS)
                    with suppress(PlaywrightTimeout):
                        page.wait_for_load_state("networkidle", timeout=JS_SETTLE_MS)
                return page.content()[:MAX_HTML_CHARS]
            finally:
                browser.close()
    except DemoRunError:
        raise
    except PlaywrightTimeout as exc:
        raise DemoRunError(504, SITE_SLOW_MESSAGE) from exc
    except PlaywrightError as exc:
        logger.warning("Browser error while reading a page: %s", _first_line(exc))
        raise DemoRunError(502, SITE_UNREACHABLE_MESSAGE) from exc


def extract_items(spec: ExtractionSpec) -> List[RawItem]:
    """Open the page(s) in headless Chromium and read the title and price of every item.

    Visits at most spec.max_pages pages. Page scripts run only when spec.enable_js is set: for the dynamic_js
    preset (always), for the automatic second try on script-built pages, or when DEMO_ENABLE_JS=1. The browser
    flag --no-sandbox is needed inside most containers and is acceptable here because the container is the
    isolation boundary and every request still passes the public-address guard.
    """
    sync_playwright, PlaywrightError, PlaywrightTimeout = _load_playwright()
    deadline = time.monotonic() + RUN_DEADLINE_S
    items: List[RawItem] = []
    try:
        with sync_playwright() as playwright:
            browser, page = _new_page(playwright, spec.enable_js)
            try:
                url: Optional[str] = spec.url
                for page_number in range(1, spec.max_pages + 1):
                    if url is None or time.monotonic() > deadline:
                        break
                    _check_response(page.goto(url, wait_until="domcontentloaded"))
                    try:
                        if spec.enable_js:               # the items may still be drawn by a script: wait for them
                            with suppress(PlaywrightTimeout):
                                page.wait_for_selector(spec.item_selector, timeout=JS_SETTLE_MS)
                        rows = page.eval_on_selector_all(spec.item_selector, _COLLECT_JS, {
                            "limit": MAX_ITEMS_PER_PAGE,
                            "title": spec.title_selector,
                            "price": spec.price_selector,
                            "details": list(spec.details_selectors),
                        })
                    except PlaywrightError as exc:
                        if any(hint in str(exc).lower() for hint in _SELECTOR_PROBLEM_HINTS):
                            raise DemoRunError(400, CUSTOM_SETTINGS_MESSAGE) from exc
                        raise
                    rows = [r for r in rows if str(r.get("title", "")).strip() or str(r.get("price", "")).strip()]
                    if not rows and page_number == 1 and _looks_blocked(page.content()[:MAX_HTML_CHARS]):
                        raise DemoRunError(403, FIREWALL_MESSAGE)
                    items.extend(RawItem(str(r.get("title", "")), str(r.get("price", "")), page_number,
                                         str(r.get("details", "") or "")) for r in rows)
                    url = _find_next_url(page, spec.next_selector) if page_number < spec.max_pages else None
            finally:
                browser.close()
    except DemoRunError:
        raise
    except PlaywrightTimeout as exc:
        raise DemoRunError(504, SITE_SLOW_MESSAGE) from exc
    except PlaywrightError as exc:
        logger.warning("Browser error during a demo run: %s", _first_line(exc))
        raise DemoRunError(502, SITE_UNREACHABLE_MESSAGE) from exc
    return items


# ------------------------------------------------------- selector auto-detection
#
# Four layers, tried in order until one finds at least _MIN_CARDS items:
#   1. embedded structured data: JSON-LD (Product, JobPosting, RealEstateListing, Vehicle, ItemList) and the
#      __NEXT_DATA__ block of Next.js pages          -> source "json_ld" / "next_data"
#   2. repeating containers (div, article, li) and table rows, after class-name normalisation
#                                                    -> source "auto_dom" / "auto_table"
#   3. links that share a URL pattern, walked up to their card -> source "url_cluster"
#   4. (in resolve_spec) the same three layers again on the page as rendered with JavaScript

_PRICE_RE = re.compile(
    r"(?:[$€£¥₹₦]\s?\d|\d[\d.,\s]*\s?(?:[$€£¥₹₦]|KES|KSh|UGX|TZS|NGN|ZAR)(?![A-Za-z])|"
    r"(?<![A-Za-z])(?:KES|KSh|UGX|TZS|NGN|ZAR|RWF|USD|EUR|GBP)\.?\s?\d)", re.IGNORECASE)
_CLASS_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_CHROME_TAGS = ("nav", "header", "footer", "aside")  # page furniture: ignored when looking for items
_ALWAYS_DROP = ("script", "style", "noscript", "svg", "template", "select")
_CARD_TAGS = frozenset({"article", "li", "div", "section", "tr", "figure"})
_CLASSLESS_CARD_TAGS = frozenset({"article", "li", "tr"})
_CARD_WORDS = ("product", "item", "card", "quote", "result", "listing", "post", "entry", "tile", "pod")
_LAYOUT_RE = re.compile(r"^(?:col|row|grid|container|wrapper|span|flex|clearfix|cell|column|gutter)(?:$|[-_])")
# Modifier classes that change from one sibling to the next (zebra stripes, first/last, grid columns, counters).
# They are ignored when elements are grouped, so tr.row.odd and tr.row.even land in the same group.
_NOISE_CLASS_RE = re.compile(
    r"^(?:odd|even|alt|zebra|striped|first|last|first-child|last-child|active|selected|current|hover|focus|"
    r"open|show|item[-_]?\d+|row[-_]?\d+|col[-_].*|cols?[-_]?\d+|"
    # WordPress and Elementor stamp each card with its own status, place, category and id:
    r"status-.*|location-.*|type-.*|category-.*|tag-.*|format-.*|post-\d+|postid-\d+|"
    r"elementor-(?:element|repeater-item)-[0-9a-f]+|e-loop-item-\d+|has-post-thumbnail|hentry)$", re.IGNORECASE)
_SECONDARY_WORDS = ("author", "byline", "subtitle", "brand", "artist", "category", "meta", "desc", "summary",
                    "company", "employer", "location", "address", "city", "agency", "seller", "make", "model")
_MIN_CARDS = 3
_MIN_CARD_TEXT = 20
_MIN_ROW_TEXT = 10
_MAX_CARD_TEXT = 1500
_SAMPLE_CARDS = 12
_MAX_JSON_NODES = 200_000
_MAX_JSON_DEPTH = 14


def _classes(element) -> List[str]:
    return [c for c in (element.get("class") or []) if _CLASS_OK.match(c)]


def _stable_classes(element) -> List[str]:
    """The classes that identify what an element is, without the ones that merely say which sibling it is."""
    return [c for c in _classes(element) if not _NOISE_CLASS_RE.match(c)]


def _sig_selector(name: str, classes: List[str]) -> str:
    return name + "".join("." + c for c in classes)


def _text_of(element) -> str:
    return _WHITESPACE.sub(" ", element.get_text(" ", strip=True))


# ---- layer 1a: JSON-LD ---------------------------------------------------------------------------------------

_LD_TYPES = frozenset({"product", "jobposting", "realestatelisting", "vehicle", "car", "motorcycle", "offer"})
_LD_CONTAINER_KEYS = ("@graph", "itemListElement", "item", "mainEntity")
_LD_SECONDARY_KEYS = ("hiringOrganization", "jobLocation", "address", "location", "brand", "author", "description")
_TEXT_KEYS = ("name", "text", "value", "title", "@id", "url")


def _ld_types(node: dict) -> set:
    raw = node.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    return {str(v).rsplit("/", 1)[-1].rsplit(":", 1)[-1].lower() for v in values if isinstance(v, str) and v}


def _ld_nodes(data: Any, depth: int = 0):
    if depth > 8:
        return
    if isinstance(data, list):
        for entry in data:
            yield from _ld_nodes(entry, depth + 1)
    elif isinstance(data, dict):
        yield data
        for key in _LD_CONTAINER_KEYS:
            if key in data:
                yield from _ld_nodes(data[key], depth + 1)


def _json_text(value: Any, limit: int = 140) -> Optional[str]:
    """A JSON value as short clean text (addresses and organisations become one line), or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text = _WHITESPACE.sub(" ", value).strip()
        return text[:limit] or None
    if isinstance(value, list):
        for entry in value:
            found = _json_text(entry, limit)
            if found:
                return found
        return None
    if isinstance(value, dict):
        address = [_json_text(value.get(k), limit) for k in ("streetAddress", "addressLocality", "addressRegion")]
        address = [a for a in address if a]
        if address:
            return ", ".join(address)[:limit]
        for key in _TEXT_KEYS:
            found = _json_text(value.get(key), limit)
            if found:
                return found
        nested = value.get("address")
        return _json_text(nested, limit) if nested is not None else None
    return None


def _ld_salary(node: dict) -> Optional[str]:
    """A job's salary as text ('USD 50000-70000'), from schema.org baseSalary."""
    salary = node.get("baseSalary")
    if not isinstance(salary, dict):
        return None
    currency = _json_text(salary.get("currency"))
    value = salary.get("value")
    if isinstance(value, dict):
        low, high = value.get("minValue"), value.get("maxValue")
        if low is not None and high is not None and low != high:
            amount = f"{low}-{high}"
        else:
            amount = next((str(c) for c in (value.get("value"), low, high) if c is not None), "")
    elif value is not None:
        amount = str(value)
    else:
        return None
    amount = amount.strip()
    if not amount:
        return None
    return f"{currency} {amount}" if currency else amount


_LD_DETAIL_KEYS = ("address", "jobLocation", "location", "areaServed", "employmentType", "category", "brand")


def _ld_details(node: dict, flat: dict, exclude: set) -> str:
    parts: List[str] = []
    for key in _LD_DETAIL_KEYS:
        text = _json_text(node.get(key))
        if text:
            parts.append(text)
    rooms = _json_text(node.get("numberOfRooms"))
    if rooms:
        parts.append(f"{rooms} rooms")
    floor = node.get("floorSize")
    if isinstance(floor, dict) and floor.get("value") is not None:
        parts.append(f"{floor.get('value')} {_json_text(floor.get('unitText')) or ''}".strip())
    if flat.get("availability"):
        parts.append(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", flat["availability"]))
    distinct = []
    for part in parts:
        if part.lower() not in exclude and part not in distinct:
            distinct.append(part)
    return _DETAIL_SEPARATOR.join(distinct[:_MAX_DETAIL_SELECTORS])


def _ld_record(node: dict, base_url: Optional[str]) -> Optional[Tuple[str, Optional[str], Optional[str], str]]:
    """(title, price_text, other_text, details) for one structured-data entity, or None if it is not an item."""
    types = _ld_types(node)
    is_item = bool(types & _LD_TYPES)
    if "listitem" in types and not isinstance(node.get("item"), dict) and node.get("name"):
        is_item = True                                  # a bare list entry: name and link
    if not is_item:
        return None
    if "offer" in types and isinstance(node.get("itemOffered"), dict):
        node = {**node["itemOffered"], "offers": {k: v for k, v in node.items() if k != "itemOffered"}}
    title = _json_text(node.get("name")) or _json_text(node.get("title")) or _json_text(node.get("headline"))
    if not title:
        return None
    flat = flatten_product(node, base_url=base_url)
    price = flat.get("price")
    if price:
        currency = flat.get("currency")
        price = f"{currency} {price}" if currency else price
    else:
        price = _ld_salary(node) or (_json_text(node.get("price")) if node.get("price") is not None else None)
        if price and node.get("priceCurrency"):
            price = f"{_json_text(node.get('priceCurrency'))} {price}"
    other = None
    for key in _LD_SECONDARY_KEYS:
        other = _json_text(node.get(key))
        if other:
            break
    if not other and "listitem" in types:
        other = _json_text(node.get("url"))
    details = _ld_details(node, flat, {title.lower(), (price or "").lower()})
    return title, price, other, details


def _detect_json_ld(html: str, base_url: Optional[str]) -> Optional[dict]:
    """Layer 1a: Schema.org Product / JobPosting / RealEstateListing / Vehicle / ItemList data in the page."""
    try:
        blocks = extract_jsonld_blocks(html)
        records, seen = [], set()
        for node in _ld_nodes(blocks):
            record = _ld_record(node, base_url)
            if record is None:
                continue
            key = (record[0].lower(), record[1] or record[2] or "")
            if key not in seen:
                seen.add(key)
                records.append(record)
    except Exception:                                   # malformed structured data must never fail a run
        return None
    priced = [r for r in records if r[1]]
    if len(records) < _MIN_CARDS and not (len(records) == 2 and len(priced) == 2):
        return None
    value_is_price = len(priced) >= 0.6 * len(records)
    raw = [RawItem(title, (price or "") if value_is_price else (other or price or ""), 1, details)
           for title, price, other, details in records]
    return {
        "source": "json_ld",
        "item_selector": 'script[type="application/ld+json"]',
        "title_selector": "name",
        "price_selector": "price" if value_is_price else "description",
        "next_selector": None,
        "value_is_price": value_is_price,
        "raw_items": raw[:MAX_ITEMS_PER_PAGE],
    }


# ---- layer 1b: __NEXT_DATA__ ---------------------------------------------------------------------------------

_NEXT_DATA_RE = re.compile(r"<script\b[^>]*\bid\s*=\s*[\"']?__NEXT_DATA__[\"']?[^>]*>(.*?)</script>",
                           re.IGNORECASE | re.DOTALL)
_TITLE_KEYS = ("name", "title", "productName", "product_name", "displayName", "headline", "jobTitle",
               "job_title", "heading")
_PRICE_KEYS = ("price", "salePrice", "currentPrice", "priceValue", "listPrice", "formattedPrice", "displayPrice",
               "priceFormatted", "price_formatted", "pricing", "offers", "amount", "rent", "salary", "cost",
               "minPrice", "startingPrice")
_CURRENCY_KEYS = ("currency", "currencyCode", "priceCurrency", "currency_code")
_PRICE_PART_KEYS = ("formatted", "display", "text", "amount", "value", "price", "current", "min", "from",
                    "lowPrice")
_DETAIL_KEYS = ("location", "city", "town", "county", "address", "area", "region", "size", "floorSize", "plotSize",
                "acres", "bedrooms", "bathrooms", "stock", "availability", "status", "badge", "tag", "category",
                "type", "condition", "brand", "company", "companyName", "employer", "description")
_DETAIL_FORMATS = {"bedrooms": "{} bedrooms", "bathrooms": "{} bathrooms", "acres": "{} acres",
                   "size": "{} sq m", "floorSize": "{} sq m"}
_OTHER_KEYS = ("subtitle", "brand", "company", "companyName", "employer", "location", "city", "address",
               "category", "author", "description", "seller", "make", "model", "type", "url", "slug", "href")


def _price_text(value: Any, currency: Optional[str], depth: int = 0) -> Optional[str]:
    """A price held in JSON as text for the cleaner: '$12.99', 'USD 12.5', or None."""
    if value is None or isinstance(value, bool) or depth > 3:
        return None
    if isinstance(value, (int, float)):
        return f"{currency} {value}" if currency else str(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if currency and not _PRICE_RE.search(text) and re.fullmatch(r"[\d.,\s]+", text):
            return f"{currency} {text}"
        return text
    if isinstance(value, list):
        for entry in value:
            found = _price_text(entry, currency, depth + 1)
            if found:
                return found
        return None
    if isinstance(value, dict):
        inner = next((_json_text(value.get(k)) for k in _CURRENCY_KEYS if value.get(k)), None) or currency
        for key in _PRICE_PART_KEYS:
            found = _price_text(value.get(key), inner, depth + 1)
            if found:
                return found
    return None


def _record_list_score(dicts: list) -> Optional[Tuple[float, str, Optional[str]]]:
    """(score, title_key, price_key) if the dicts look like one catalog's records, else None."""
    counts = {key: sum(1 for d in dicts if isinstance(d.get(key), str) and len(d[key].strip()) >= 2)
              for key in _TITLE_KEYS}
    title_key = max(_TITLE_KEYS, key=lambda key: counts[key])
    if counts[title_key] < max(_MIN_CARDS, int(0.6 * len(dicts) + 0.999)):
        return None
    scalars = sum(sum(1 for v in d.values() if isinstance(v, (str, int, float)) and not isinstance(v, bool))
                  for d in dicts) / len(dicts)
    price_key = next((key for key in _PRICE_KEYS
                      if sum(1 for d in dicts if d.get(key) not in (None, "", [], {})) >= 0.5 * len(dicts)), None)
    if scalars < 3 or (scalars < 4 and price_key is None):
        return None                                     # menus and filter lists have few fields per entry
    return len(dicts) * min(scalars, 12) + (60 if price_key else 0), title_key, price_key


def _next_details(record: dict, exclude: set) -> str:
    parts: List[str] = []
    for key in _DETAIL_KEYS:
        value = record.get(key)
        if isinstance(value, bool) or value in (None, "", [], {}):
            continue
        text = _json_text(value, 60)
        if text and isinstance(value, (int, float)):
            text = _DETAIL_FORMATS[key].format(text) if key in _DETAIL_FORMATS else None
        if text and text.lower() not in exclude and text not in parts and not text.startswith(("http", "/")):
            parts.append(text)
        if len(parts) == _MAX_DETAIL_SELECTORS:
            break
    return _DETAIL_SEPARATOR.join(parts)


def _detect_next_data(html: str) -> Optional[dict]:
    """Layer 1b: the largest list of catalog-like records inside a Next.js page's __NEXT_DATA__ block."""
    match = _NEXT_DATA_RE.search(html)
    if match is None:
        return None
    try:
        data = json.loads(match.group(1), strict=False)
    except (ValueError, RecursionError):                # broken, or nested deeper than the parser allows
        return None
    best: Optional[Tuple[float, str, Optional[str], list]] = None
    stack: List[Tuple[Any, int]] = [(data, 0)]
    visited = 0
    while stack and visited < _MAX_JSON_NODES:
        node, depth = stack.pop()
        visited += 1
        children = node if isinstance(node, list) else list(node.values()) if isinstance(node, dict) else []
        if isinstance(node, list) and len(node) >= _MIN_CARDS:
            dicts = [x for x in node if isinstance(x, dict)]
            if len(dicts) >= 0.8 * len(node):
                scored = _record_list_score(dicts)
                if scored and (best is None or scored[0] > best[0]):
                    best = (*scored, dicts)
        if depth < _MAX_JSON_DEPTH:
            stack.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
    if best is None:
        return None
    _, title_key, price_key, dicts = best
    rows = []
    for record in dicts[:MAX_ITEMS_PER_PAGE]:
        title = _json_text(record.get(title_key)) or next(
            (_json_text(record.get(k)) for k in _TITLE_KEYS if _json_text(record.get(k))), None)
        if not title:
            continue
        currency = next((_json_text(record.get(k)) for k in _CURRENCY_KEYS if record.get(k)), None)
        price = _price_text(record.get(price_key), currency) if price_key else None
        other = next((_json_text(record.get(k)) for k in _OTHER_KEYS if _json_text(record.get(k))), None)
        rows.append((title, price, other, _next_details(record, {title.lower(), (price or "").lower()})))
    priced = sum(1 for _, price, _, _ in rows if price)
    if len(rows) < _MIN_CARDS:
        return None
    value_is_price = priced >= 0.5 * len(rows)
    return {
        "source": "next_data",
        "item_selector": "script#__NEXT_DATA__",
        "title_selector": title_key,
        "price_selector": price_key if value_is_price and price_key else "description",
        "next_selector": None,
        "value_is_price": value_is_price,
        "raw_items": [RawItem(title, (price or "") if value_is_price else (other or price or ""), 1, details)
                      for title, price, other, details in rows],
    }


# ---- layer 2: repeating containers and table rows ------------------------------------------------------------

def _strip_chrome(soup) -> None:
    for tag in soup.find_all(_ALWAYS_DROP):
        tag.decompose()
    for tag in soup.find_all(_CHROME_TAGS):
        if getattr(tag, "decomposed", False):
            continue
        # A header or footer inside a card belongs to the card; only page-level furniture is dropped.
        if tag.find_parent(["article", "li", "figure"]) is None:
            tag.decompose()


def _score_group(name: str, token: Optional[str], elements: list) -> Optional[float]:
    texts = [_text_of(e) for e in elements]
    lengths = sorted(len(t) for t in texts)
    median = lengths[len(lengths) // 2]
    minimum = _MIN_ROW_TEXT if name == "tr" else _MIN_CARD_TEXT
    if median < minimum or median > _MAX_CARD_TEXT:
        return None
    if sum(1 for t in texts if t) < 0.7 * len(texts):
        return None
    count = len(elements)
    price_share = sum(1 for t in texts if _PRICE_RE.search(t)) / count
    link_share = sum(1 for e in elements if e.find("a", href=True)) / count
    image_share = sum(1 for e in elements if e.find("img")) / count
    score = min(count, 50) + min(median, 200) / 20 + 6 * price_share + 3 * link_share + 1.5 * image_share
    if token and any(word in token.lower() for word in _CARD_WORDS):
        score += 3
    if token and _LAYOUT_RE.match(token):
        score -= 4
    if name in ("article", "li"):
        score += 1
    if name == "tr":
        score += 2                                      # a table row with several cells is a record
    return score


def _table_selector(table) -> str:
    """A selector for the table a row belongs to ('table#stock', 'table.listing'), or '' if it has no handle."""
    if table is None:
        return ""
    table_id = table.get("id")
    if isinstance(table_id, str) and _CLASS_OK.match(table_id):
        return f"table#{table_id}"
    classes = _stable_classes(table)
    return _sig_selector("table", classes) if classes else ""


def _best_card_group(soup) -> Optional[Tuple[str, List[Any], float]]:
    """Layer 2: the most card-like set of repeating elements, as (selector, elements, score)."""
    groups: Dict[Tuple[str, Optional[str], str], list] = {}
    for element in soup.find_all(_CARD_TAGS):
        table_key = ""
        if element.name == "tr":
            if len(element.find_all("td", recursive=False)) < 2:
                continue                                # header rows (th only) and layout rows are not records
            table_key = _table_selector(element.find_parent("table"))
        classes = _stable_classes(element)
        if classes:
            for token in classes:
                groups.setdefault((element.name, token, table_key), []).append(element)
        elif element.name in _CLASSLESS_CARD_TAGS:
            groups.setdefault((element.name, None, table_key), []).append(element)
    best, best_key = None, None
    for (name, token, table_key), elements in groups.items():
        if len(elements) < _MIN_CARDS:
            continue
        score = _score_group(name, token, elements)
        if score is None:
            continue
        depth = len(list(elements[0].parents))
        key = (score, depth)
        if best_key is None or key > best_key:
            best, best_key = (name, token, table_key, elements, score), key
    if best is None:
        return None
    name, token, table_key, elements, score = best
    if token:
        selector = _sig_selector(name, [token])
        if table_key:
            selector = f"{table_key} {selector}"
    elif table_key:
        selector = f"{table_key} {name}"
    else:
        parent = elements[0].parent
        parent_classes = _stable_classes(parent) if parent is not None else []
        selector = f"{_sig_selector(parent.name, parent_classes[:1])} > {name}" if parent_classes else name
    return selector, elements, score


def _find_card_group(soup) -> Optional[Tuple[str, List[Any]]]:
    found = _best_card_group(soup)
    return None if found is None else (found[0], found[1])


def _coverage(cards: list, found: list) -> bool:
    return len(found) >= max(1, int(0.6 * len(cards) + 0.999))


def _leaf_selector(element) -> str:
    """A selector for an element inside a card: tag and classes, or tag and position when it has no class
    (the cells of a table row, for example, are told apart by their position)."""
    classes = _stable_classes(element)
    if classes:
        return _sig_selector(element.name, classes)
    parent = element.parent
    if parent is not None:
        same = [c for c in parent.find_all(element.name, recursive=False)]
        if len(same) > 1:
            return f"{element.name}:nth-of-type({same.index(element) + 1})"
    return element.name


def _leaf_signatures(card) -> Dict[str, str]:
    """{selector: text} for the elements of a card that hold text directly (no child elements)."""
    out: Dict[str, str] = {}
    for element in card.find_all(True):
        if element.find(True) is not None:
            continue
        text = _text_of(element)
        if text:
            out.setdefault(_leaf_selector(element), text)
    return out


def _pick_title(cards: list) -> Optional[str]:
    for tag in ("h1", "h2", "h3", "h4"):
        found = [c.find(tag) for c in cards]
        found = [e for e in found if e is not None and _text_of(e)]
        if _coverage(cards, found):
            wraps_link = sum(1 for e in found if e.find("a", href=True))
            return f"{tag} a" if wraps_link >= 0.6 * len(found) else tag
    for needle in ("title", "name"):
        found = [c.select_one(f'[class*="{needle}"]') for c in cards]
        found = [e for e in found if e is not None and _text_of(e)]
        if _coverage(cards, found):
            return f'[class*="{needle}"]'
    longest = _longest_leaf(cards)
    if longest:
        return longest
    found = [c.find("a", href=True) for c in cards]
    found = [e for e in found if e is not None and _text_of(e)]
    if _coverage(cards, found):
        return "a"
    return None


def _longest_leaf(cards: list, exclude: Optional[str] = None) -> Optional[str]:
    stats: Dict[str, List[int]] = {}
    for card in cards:
        for signature, text in _leaf_signatures(card).items():
            if signature != exclude and len(text) >= 10:
                stats.setdefault(signature, []).append(len(text))
    candidates = [(sum(v) / len(v), sig) for sig, v in stats.items() if _coverage(cards, v)]
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def _pick_price(cards: list, title_selector: Optional[str]) -> Tuple[Optional[str], bool]:
    """(selector, value_is_price). A currency-looking field if there is one; otherwise a secondary text field."""
    priced: Dict[str, int] = {}
    for card in cards:
        seen = set()
        for element in card.find_all(True):
            text = _text_of(element)
            if not text or not _PRICE_RE.search(text):
                continue
            if any(child_text and _PRICE_RE.search(child_text)
                   for child_text in (_text_of(c) for c in element.find_all(True))):
                continue                                # the innermost element that shows the price
            signature = _leaf_selector(element)
            if signature not in seen:
                seen.add(signature)
                priced[signature] = priced.get(signature, 0) + 1
    ranked = sorted(priced.items(), key=lambda item: item[1], reverse=True)
    if ranked and _coverage(cards, [None] * ranked[0][1]):
        return ranked[0][0], True
    for word in _SECONDARY_WORDS:
        found = [c.select_one(f'[class*="{word}"]') for c in cards]
        found = [e for e in found if e is not None and _text_of(e)]
        if _coverage(cards, found):
            classes = _classes(found[0])
            return (_sig_selector(found[0].name, classes) if classes else f'[class*="{word}"]'), False
    second = _longest_leaf(cards, exclude=title_selector)
    if second:
        return second, False
    return title_selector, False


_DETAIL_WORDS = ("location", "address", "area", "region", "county", "town", "city", "size", "acre", "plot", "bed",
                 "bath", "stock", "availability", "status", "badge", "label", "tag", "ribbon", "flag", "meta",
                 "excerpt", "summary", "desc", "category", "brand", "company", "type", "condition", "mileage")
_CTA_PREFIXES = ("add to", "read more", "view", "learn more", "buy now", "enquire", "inquire", "quick view",
                 "compare", "wishlist", "sign in", "log in", "share", "more info", "book", "apply", "select")
_MAX_DETAIL_PART = 80
_MAX_DETAIL_SELECTORS = 3


def _is_call_to_action(text: str) -> bool:
    lowered = text.lower().strip(" »>›→")
    return lowered in ("details", "more", "more details") or lowered.startswith(_CTA_PREFIXES)


def _pick_details(cards: list, title_selector: Optional[str], price_selector: Optional[str]) -> List[str]:
    """The (up to three) short text fields of a card that are not its title or price: a location, a plot
    size, a stock note, a badge. Buttons, bare numbers and prices are left out. Fields that only some cards
    have (a badge) still count when at least a third of the cards show them."""
    stats: Dict[str, List[str]] = {}
    first_seen: Dict[str, int] = {}
    for card in cards:
        skip = {t for t in (_card_field(card, title_selector, True), _card_field(card, price_selector)) if t}
        for signature, text in _leaf_signatures(card).items():
            if (text in skip or not 2 <= len(text) <= _MAX_DETAIL_PART or _PRICE_RE.search(text)
                    or _is_call_to_action(text) or re.fullmatch(r"[\W\d_]+", text)):
                continue
            stats.setdefault(signature, []).append(text)
            first_seen.setdefault(signature, len(first_seen))
    needed = max(1, int(0.3 * len(cards) + 0.999))
    ranked = []
    for signature, texts in stats.items():
        if len(texts) < needed:
            continue
        lowered = signature.lower()
        score = len(texts) / len(cards) + 2 * any(word in lowered for word in _DETAIL_WORDS)
        score -= 0.004 * (sum(len(t) for t in texts) / len(texts))
        ranked.append((score, signature))
    best = [sig for _, sig in sorted(ranked, reverse=True)[:_MAX_DETAIL_SELECTORS]]
    return sorted(best, key=first_seen.get)              # read in the order they appear on the card


def _card_details(card, selectors: List[str]) -> str:
    parts = [_card_field(card, selector) for selector in selectors]
    return _DETAIL_SEPARATOR.join(p for p in parts if p)


def _find_next_selector(soup) -> Optional[str]:
    if soup.select_one("li.next a[href]"):
        return "li.next a"
    if soup.select_one('a[rel~="next"][href]'):
        return 'a[rel="next"]'
    for label in ("Next", "next"):
        if soup.select_one(f'a[aria-label="{label}"][href]'):
            return f'a[aria-label="{label}"]'
    for link in soup.find_all("a", href=True):
        text = _text_of(link).lower().strip(" »›>→")
        if text in ("next", "next page"):
            classes = _classes(link)
            if classes:
                return _sig_selector("a", classes)
            parent_classes = _classes(link.parent) if link.parent is not None else []
            if parent_classes:
                return f"{_sig_selector(link.parent.name, parent_classes[:1])} > a"
    return None


# ---- layer 3: links that share a URL pattern, walked up to their card ---------------------------------------------

def _looks_like_slug(segment: str) -> bool:
    return any(ch.isdigit() for ch in segment) or "-" in segment or len(segment) > 12


def _holds_other_items(node, member: Dict[int, str], own: str) -> bool:
    """True as soon as `node` contains a link to a different item (stops early: no full scan of big containers)."""
    for child in node.descendants:                      # lazily, so a huge container is abandoned at once
        if getattr(child, "name", None) == "a" and child.has_attr("href"):
            other = member.get(id(child))
            if other is not None and other != own:
                return True
    return False


def _card_for_link(anchor, member: Dict[int, str]):
    """The repeating card around one link: the highest of its next three ancestors that holds only this
    item's link. A link that wraps its whole card is its own card."""
    own = member[id(anchor)]
    best = None
    node = anchor
    for _ in range(3):
        node = node.parent
        if node is None or node.name in ("body", "html", "[document]"):
            break
        if node.name not in _CARD_TAGS:
            continue
        if _holds_other_items(node, member, own):
            break                                       # reached a container that holds several items
        if len(node.get_text(" ", strip=True)) > _MAX_CARD_TEXT:
            break
        best = node
    if best is not None:
        return best
    return anchor if len(_text_of(anchor)) >= _MIN_CARD_TEXT else None


def _cluster_cards(anchors: list, canonical: Dict[int, str]):
    member = {id(a): canonical[id(a)] for a in anchors}
    if len(set(member.values())) < _MIN_CARDS:
        return None
    cards, seen = [], set()
    for anchor in anchors:
        card = _card_for_link(anchor, member)
        if card is not None and id(card) not in seen:
            seen.add(id(card))
            cards.append(card)
    if len(cards) < _MIN_CARDS:
        return None
    majority = max({c.name for c in cards}, key=lambda tag: sum(1 for c in cards if c.name == tag))
    cards = [c for c in cards if c.name == majority]       # one kind of card, not a mixture
    if len(cards) < _MIN_CARDS:
        return None
    score = _score_group(majority, None, cards)
    return None if score is None else (cards, score)


def _card_field(card, selector: Optional[str], prefer_title_attribute: bool = False) -> str:
    element = None
    if selector:
        try:
            element = card.select_one(selector)
        except Exception:                               # a selector the parser dislikes is "not found"
            element = None
        if element is None and card.name == "a" and selector == "a":
            element = card
    if element is None:
        return ""
    if prefer_title_attribute:
        label = element.get("title")
        if isinstance(label, str) and label.strip():
            return label.strip()
    return _text_of(element)


def _find_url_cluster(soup, base_url: Optional[str]) -> Optional[dict]:
    """Layer 3: unclassed grids, listings, jobs and directories. Links whose address shares a structural prefix
    (/listing/..., /job/..., /car/..., or the same path depth with item-like endings) are grouped, then each
    link is walked up one to three levels to the card that repeats around it."""
    base_host = (urlsplit(base_url).hostname or "").lower() if base_url else ""
    anchors, canonical, segments = [], {}, {}
    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.startswith("#") or href.lower().startswith(("javascript:", "mailto:", "tel:", "data:")):
            continue
        parts = urlsplit(urljoin(base_url, href) if base_url else href)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("", "http", "https") or (base_host and host and host != base_host):
            continue
        segs = [s for s in parts.path.split("/") if s]
        if len(segs) < 2:
            continue
        anchors.append(anchor)
        canonical[id(anchor)] = parts.path.rstrip("/")
        segments[id(anchor)] = segs
    groups: Dict[Tuple[str, Any], list] = {}
    for anchor in anchors:
        segs = segments[id(anchor)]
        groups.setdefault(("prefix", segs[0].lower()), []).append(anchor)
        if _looks_like_slug(segs[-1]):
            groups.setdefault(("shape", len(segs)), []).append(anchor)
    best = None
    for (kind, value), members in groups.items():
        clustered = _cluster_cards(members, canonical)
        if clustered is None:
            continue
        cards, score = clustered
        if best is None or (score, kind == "prefix") > (best[0], best[1]):
            best = (score, kind == "prefix", kind, value, cards)
    if best is None:
        return None
    _, _, kind, value, cards = best
    sample = cards[:_SAMPLE_CARDS]
    title_selector = _pick_title(sample) or "a"
    price_selector, value_is_price = _pick_price(sample, title_selector)
    price_selector = price_selector or title_selector
    details_selectors = _pick_details(sample, title_selector, price_selector)
    rows = []
    for card in cards[:MAX_ITEMS_PER_PAGE]:
        title = _card_field(card, title_selector, prefer_title_attribute=True)
        if not title:
            first_link = card if card.name == "a" else card.find("a", href=True)
            title = _text_of(first_link) if first_link is not None else ""
        rows.append(RawItem(title, _card_field(card, price_selector), 1, _card_details(card, details_selectors)))
    return {
        "source": "url_cluster",
        "item_selector": f'a[href*="/{value}/"]' if kind == "prefix" else "a[href]",
        "title_selector": title_selector,
        "price_selector": price_selector,
        "next_selector": None,
        "value_is_price": value_is_price,
        "details_selectors": details_selectors,
        "raw_items": rows,
    }


def auto_detect_selectors(html: str, base_url: Optional[str] = None) -> Optional[dict]:
    """Find the repeating items on a page without being told where they are.

    Returns None when nothing item-like is found, otherwise a dict with:
      source          "json_ld" | "next_data" (read from embedded data), "auto_dom" | "auto_table" (found in the
                      page layout), or "url_cluster" (found through the links' address pattern)
      item_selector, title_selector, price_selector, next_selector
      value_is_price  False when the second field is plain text (an author, a company) instead of a price
      raw_items       for json_ld, next_data and url_cluster: the records themselves
    """
    if not html or not html.strip():
        return None
    html = html[:MAX_HTML_CHARS]
    for detector in (lambda: _detect_json_ld(html, base_url), lambda: _detect_next_data(html)):
        try:
            structured = detector()
        except Exception:                               # embedded data must never fail a run
            logger.exception("Reading embedded data failed")
            structured = None
        if structured is not None:
            return structured
    try:
        from bs4 import BeautifulSoup
    except ImportError:                                 # beautifulsoup4 is in requirements.txt
        logger.error("beautifulsoup4 is not installed, so selectors cannot be detected")
        return None
    try:
        soup = BeautifulSoup(html, "html.parser")
        next_selector = _find_next_selector(soup)
        _strip_chrome(soup)
        found = _best_card_group(soup)
        if found is not None:
            item_selector, elements, _score = found
            cards = elements[:_SAMPLE_CARDS]
            title_selector = _pick_title(cards)
            price_selector, value_is_price = (None, True)
            if title_selector is not None:
                price_selector, value_is_price = _pick_price(cards, title_selector)
            if title_selector is not None and price_selector is not None:
                return {
                    "source": "auto_table" if elements[0].name == "tr" else "auto_dom",
                    "item_selector": item_selector,
                    "title_selector": title_selector,
                    "price_selector": price_selector,
                    "details_selectors": _pick_details(cards, title_selector, price_selector),
                    "next_selector": next_selector,
                    "value_is_price": value_is_price,
                }
        clustered = _find_url_cluster(soup, base_url)
        if clustered is not None:
            clustered["next_selector"] = next_selector
            return clustered
    except Exception:                                   # a page the parser chokes on is "nothing found"
        logger.exception("Selector detection failed")
    return None


def resolve_spec(spec: ExtractionSpec) -> Tuple[ExtractionSpec, Optional[List[RawItem]]]:
    """Fill in the selectors of an automatic run. Returns the completed spec and, for JSON-LD pages, the records."""
    if not spec.needs_detection:
        return spec, None
    if spec.enable_js:
        modes = [True]
    else:
        modes = [False, True] if AUTO_JS_FALLBACK else [False]
    for enable_js in modes:
        html = fetch_page_html(spec.url, enable_js)
        found = auto_detect_selectors(html, base_url=spec.url)
        if found:
            break
        if _looks_blocked(html):                        # a verification page: do not try again, say so
            raise DemoRunError(403, FIREWALL_MESSAGE)
    else:
        raise DemoRunError(422, NO_LIST_MESSAGE)
    completed = replace(
        spec, item_selector=found["item_selector"], title_selector=found["title_selector"],
        price_selector=found["price_selector"], next_selector=found.get("next_selector"),
        value_is_price=found["value_is_price"], enable_js=enable_js, source=found["source"],
        details_selectors=tuple(found.get("details_selectors") or ()))
    return completed, found.get("raw_items")


# ------------------------------------------------------------------- cleaning

_WHITESPACE = re.compile(r"\s+")
_NUMBER = re.compile(r"\d(?:[\d.,\s\u00a0\u202f]*\d)?")
_CURRENCY_SYMBOLS = {"$": "USD", "£": "GBP", "€": "EUR", "¥": "JPY", "₹": "INR", "₦": "NGN"}
_CURRENCY_CODE = re.compile(r"(?<![A-Za-z])([A-Za-z]{3})(?![A-Za-z])")
_CODE_ALIASES = {"KSH": "KES"}
_KNOWN_CODES = ("KES", "KSH", "UGX", "TZS", "NGN", "ZAR", "RWF", "ETB", "GHS", "EGP", "USD", "GBP", "EUR", "JPY",
                "INR", "CAD", "AUD", "CHF", "AED", "CNY")
_KNOWN_CODE_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(_KNOWN_CODES) + r")(?![A-Za-z])", re.IGNORECASE)
# "1.995M", "450K", "1.5 million": the letter or word that follows the number
_MULTIPLIER_RE = re.compile(r"^\s?(?:(million|mln|mil|mn|thousand|billion|bn)\b|([KkMmBb])(?![A-Za-z]))",
                            re.IGNORECASE)
_MULTIPLIERS = {"k": 1_000, "thousand": 1_000, "m": 1_000_000, "million": 1_000_000, "mln": 1_000_000,
                "mil": 1_000_000, "mn": 1_000_000, "b": 1_000_000_000, "bn": 1_000_000_000,
                "billion": 1_000_000_000}
_BARE_SHORTHAND = re.compile(r"\s*\d[\d.,]*\s?[KkMm]\s*")


def parse_price(text: str) -> Tuple[Optional[float], Optional[str]]:
    """(amount, currency) from text such as '£1,299.99', '12,50 €' or 'KSh 1,200'. Amount is None if unreadable."""
    text = _WHITESPACE.sub(" ", text or "").strip()
    currency = next((code for symbol, code in _CURRENCY_SYMBOLS.items() if symbol in text), None)
    if currency is None:
        known = _KNOWN_CODE_RE.search(text)
        if known:
            code = known.group(1).upper()
            currency = _CODE_ALIASES.get(code, code)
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
    multiplier = 1
    shorthand = _MULTIPLIER_RE.match(text[number.end():])
    if shorthand and (currency is not None or _BARE_SHORTHAND.fullmatch(text)):
        multiplier = _MULTIPLIERS[(shorthand.group(1) or shorthand.group(2)).lower()]
    try:
        amount = float(round(Decimal(digits) * multiplier, 2))
    except (ValueError, ArithmeticError):
        return None, currency
    if not math.isfinite(amount) or amount < 0 or amount > MAX_PRICE:
        return None, currency
    return amount, currency


MAX_DETAILS_LENGTH = 140
_DETAIL_SEPARATOR = " \u00b7 "


def clean_details(raw: str, title: str = "", value: str = "") -> str:
    """The third column: short extra facts (location, size, stock, badge) as one tidy line.

    Parts are separated by a middle dot, repeated parts and anything that merely repeats the title or the
    price/value are dropped, and the result is cut at a word boundary."""
    text = _CONTROL.sub(" ", raw or "")
    seen = {title.lower().strip(), value.lower().strip(), ""}
    parts: List[str] = []
    for part in text.split(_DETAIL_SEPARATOR.strip()):
        part = _WHITESPACE.sub(" ", part).strip(" ,;|-")
        if part.lower() not in seen:
            seen.add(part.lower())
            parts.append(part)
    line = _DETAIL_SEPARATOR.join(parts)
    if len(line) > MAX_DETAILS_LENGTH:
        line = line[:MAX_DETAILS_LENGTH - 1].rsplit(" ", 1)[0].rstrip(" ,;|\u00b7-") + "\u2026"
    return line


@dataclass(frozen=True)
class CleanRecord:
    title: str
    price: Optional[float]
    currency: Optional[str]
    price_raw: str
    page: int
    status: str                                     # "valid" or "quarantined"
    reason: str                                     # empty for valid records
    details: str = ""                               # location, size, stock note or badge, when the card has one

    def as_dict(self) -> dict:
        return {"title": self.title, "price": self.price, "details": self.details, "currency": self.currency,
                "price_raw": self.price_raw, "page": self.page, "status": self.status, "reason": self.reason}


def clean_items(raw_items: List[RawItem], value_is_price: bool = True) -> List[CleanRecord]:
    """Normalise text, parse prices, and quarantine anything unusable instead of dropping it silently.

    With value_is_price=False (a catalog without prices, such as quotes and their authors) the second field is
    kept as plain text: it only has to be present, and no number or currency is read from it."""
    records: List[CleanRecord] = []
    seen = set()
    for raw in raw_items:
        title = _WHITESPACE.sub(" ", raw.title or "").strip()[:MAX_TITLE_LENGTH]
        value_raw = _WHITESPACE.sub(" ", raw.price or "").strip()[:60 if value_is_price else MAX_TITLE_LENGTH]
        details = clean_details(raw.details, title, value_raw)
        if value_is_price:
            price, currency = parse_price(value_raw)
        else:
            price, currency = None, None
        reason = ""
        if not title:
            reason = "missing title"
        elif not value_raw:
            reason = "missing price" if value_is_price else "missing value"
        elif value_is_price and price is None:
            reason = "unreadable price"
        else:
            identity = (title.lower(), price) if value_is_price else (title.lower(), value_raw.lower())
            if identity in seen:
                reason = "duplicate of an earlier record"
            else:
                seen.add(identity)
        if reason:
            records.append(CleanRecord(title, price, currency, value_raw, raw.page, "quarantined", reason, details))
            continue
        records.append(CleanRecord(title, price, currency, value_raw, raw.page, "valid", "", details))
    return records


# -------------------------------------------------------------------- exports

def _csv_safe(value):
    """Stop a spreadsheet from reading scraped text as a formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def write_exports(run_dir: Path, records: List[CleanRecord], stats: dict, value_is_price: bool = True) -> None:
    """Write results.xlsx, results.csv and results.json into run_dir."""
    columns = ["status", "title", "price", "details", "currency", "price_raw", "page", "reason"]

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
        (valid_sheet, ["Title", "Price", "Details", "Currency", "Raw price" if value_is_price else "Value", "Page"],
         [r for r in records if r.status == "valid"],
         lambda r: [r.title, r.price, r.details, r.currency, r.price_raw, r.page]),
        (quarantine_sheet, ["Title", "Raw price" if value_is_price else "Value", "Details", "Page", "Reason"],
         [r for r in records if r.status != "valid"],
         lambda r: [r.title, r.price_raw, r.details, r.page, r.reason]),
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
            sheet.column_dimensions[chr(64 + index)].width = 60 if header == "Title" else 36 if header == "Details" else 18
        sheet.freeze_panes = "A2"
    workbook.save(run_dir / EXPORT_FILES["xlsx"])


SOURCE_LABELS = {
    "preset": "A ready-made example",
    "json_ld": "Product data the website publishes inside the page",
    "next_data": "Catalog data built into the page",
    "auto_dom": "Repeating cards on the page",
    "auto_table": "Rows of a table on the page",
    "url_cluster": "Items that link to similar addresses",
    "manual": "Custom settings",
}


def run_demo_pipeline(spec: ExtractionSpec) -> dict:
    """Detect (if needed), extract, clean and export one capped demo run. Returns the body for /api/demo-run."""
    started = time.perf_counter()
    spec, ready_items = resolve_spec(spec)
    raw_items = ready_items if ready_items is not None else extract_items(spec)
    if not raw_items:
        raise DemoRunError(422, NO_LIST_MESSAGE)
    records = clean_items(raw_items, value_is_price=spec.value_is_price)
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
        write_exports(run_dir, records, stats, value_is_price=spec.value_is_price)
    except Exception:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    record_dicts = [r.as_dict() for r in records]
    return {
        "run_id": run_id,
        "stats": stats,
        "items": record_dicts,                          # every record, valid or quarantined (see each "status")
        "records": record_dicts,                        # the same list under its earlier name
        "count": valid,                                 # how many records are valid (the Valid sheet)
        "duration_seconds": stats["duration_s"],
        "downloads": {fmt: f"/api/download/{run_id}/{fmt}" for fmt in EXPORT_FILES},
        "detected_selectors": {
            "source": spec.source,
            "item_selector": spec.item_selector,
            "title_selector": spec.title_selector,
            "price_selector": spec.price_selector,
            "next_selector": spec.next_selector,
            "details_selector": " | ".join(spec.details_selectors),
            "value_is_price": spec.value_is_price,
            "javascript_rendered": spec.enable_js,
            "via_proxy": _proxy_settings() is not None,
            # Plain-language versions for the dashboard to show as they are:
            "source_label": SOURCE_LABELS.get(spec.source, SOURCE_LABELS["manual"]),
            "price_label": "Price" if spec.value_is_price else "Value",
            "columns": ["Title", "Price" if spec.value_is_price else "Value", "Details"],
            "summary": (f"Found {valid} item{'s' if valid != 1 else ''} using "
                        f"{SOURCE_LABELS.get(spec.source, SOURCE_LABELS['manual']).lower()}"
                        f"{' (after loading the page fully)' if spec.enable_js and spec.source != 'preset' else ''}."),
        },
    }


# ------------------------------------------------------------------------ app

app = FastAPI(title="Extraction demo", docs_url=None, redoc_url=None, openapi_url=None)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(RequestValidationError)
async def plain_request_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """A request the dashboard could not have sent: answer 400 in plain words (422 is kept for "no list found")."""
    return JSONResponse({"detail": BAD_REQUEST_MESSAGE}, status_code=400)


@app.middleware("http")
async def protective_headers(request: Request, call_next):
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return JSONResponse({"detail": "That request was too large."}, status_code=413)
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
        raise HTTPException(status_code=500, detail="The page could not be loaded. Please try again later.")
    return HTMLResponse(html)


@app.get("/health")
def health() -> dict:
    return {"status": "healthy"}


@app.post("/api/demo-run")
def demo_run(payload: DemoRunRequest, request: Request, response: Response) -> dict:
    trials_remaining = enforce_rate_limit(client_ip(request))
    trials = {TRIALS_HEADER: str(trials_remaining)}
    try:
        spec = build_spec(payload)
    except DemoRunError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message, headers=trials)

    purge_old_runs()
    if not _run_slots.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="The demo is busy with other runs. Try again in a moment.",
                            headers={"Retry-After": "10", **trials})
    try:
        result = run_demo_pipeline(spec)
    except DemoRunError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message, headers=trials)
    except Exception:
        logger.exception("Unexpected failure in a demo run")
        raise HTTPException(status_code=500, detail=SOMETHING_WRONG_MESSAGE, headers=trials)
    finally:
        _run_slots.release()
    response.headers[TRIALS_HEADER] = str(trials_remaining)
    result["trials_remaining"] = trials_remaining
    logger.info("Demo run %s finished: %s", result["run_id"], result["stats"])
    return result


@app.get("/api/download/{run_id:path}/{fmt}")
def download(run_id: str, fmt: str) -> FileResponse:
    run_id = require_run_id(run_id)
    if fmt not in EXPORT_FILES:
        raise HTTPException(status_code=400, detail="Please choose one of the download buttons shown on the page.")
    path = _export_path(run_id, fmt)
    if path is None:
        raise HTTPException(status_code=404, detail="That download was not found. Files are kept for one hour.")
    return FileResponse(path, media_type=EXPORT_MEDIA_TYPES[fmt], filename=f"extraction-{run_id[:8]}.{fmt}",
                        headers={"X-Content-Type-Options": "nosniff"})