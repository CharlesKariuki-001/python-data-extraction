"""
Healer: resilience helpers for when a site changes underneath a working config.

Three independent tools, all opt-in and all backward compatible:

1. Fallback selector chains. A field in `field_selectors` may be a single
   CSS selector (the original behaviour, unchanged) or an ordered list of
   selectors. The first one that finds non-blank text wins. When a later
   selector had to be used, a `selector_fallback_used` warning is recorded
   so the operator learns the site changed its markup.

2. Embedded structured data. Many shops publish Schema.org data in
   `<script type="application/ld+json">` blocks. When CSS selectors stop
   matching after a redesign, that data is often still intact, so it can
   serve as a structured fallback source for the same fields.

3. Soft-block / challenge page detection. If a page title or its HTML
   shows a verification or access-denied page instead of content, we raise
   `BlockDetectedError`. The engine records the page as failed (never
   retried, never scraped further) so a run that returned nothing is not
   mistaken for "every product was removed".

This module imports nothing from the rest of `src`, so both `config.py`
and `extractor.py` can import it without a circular dependency.
"""
from __future__ import annotations

import json
import logging
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union
from urllib.parse import urljoin

logger = logging.getLogger(__name__)

WARNING_SELECTOR_FALLBACK = "selector_fallback_used"
WARNING_STRUCTURED_FALLBACK = "structured_data_fallback_used"
WARNING_BLOCK_DETECTED = "block_detected"

SelectorSpec = Union[str, Sequence[str]]


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

@dataclass
class HealingSettings:
    """
    Engine-side switches. The defaults leave every behaviour OFF, so an
    extractor built without a `healing:` block runs exactly as before.
    """
    detect_blocks: bool = False
    # config field name -> path into the flattened JSON-LD product
    # (e.g. {"price": "price", "title": "name", "url": "url"}).
    # An empty dict means the structured fallback is off.
    jsonld_fields: dict = field(default_factory=dict)

    @property
    def jsonld_enabled(self) -> bool:
        return bool(self.jsonld_fields)


# --------------------------------------------------------------------------
# 1. Fallback selector chains
# --------------------------------------------------------------------------

def normalize_selector_spec(spec: SelectorSpec) -> Tuple[str, ...]:
    """A single string or a list of strings, always returned as a tuple."""
    if isinstance(spec, str):
        return (spec,)
    return tuple(spec)


def validate_selector_spec(field_name: str, spec: Any) -> Any:
    """
    Config-time check for one `field_selectors` value. A string is passed
    through untouched (exactly as before); a list must be a non-empty list
    of distinct, non-blank strings. Raises ValueError with a clear message.
    """
    if isinstance(spec, str):
        return spec
    if isinstance(spec, (list, tuple)):
        if not spec:
            raise ValueError(
                f"field_selectors[{field_name!r}] is an empty list; "
                "give at least one selector"
            )
        bad = [s for s in spec if not isinstance(s, str) or not s.strip()]
        if bad:
            raise ValueError(
                f"field_selectors[{field_name!r}] has blank or non-text "
                f"selector(s): {bad!r}"
            )
        if len(set(spec)) != len(spec):
            raise ValueError(
                f"field_selectors[{field_name!r}] repeats a selector: {list(spec)!r}"
            )
        return spec
    raise ValueError(
        f"field_selectors[{field_name!r}] must be a selector string or a list "
        f"of selector strings (got {type(spec).__name__})"
    )


class FallbackTracker:
    """
    Counts how often a field was filled by a non-primary selector during
    one page, then turns the counts into one warning per (field, selector)
    instead of one warning per item.
    """

    def __init__(self) -> None:
        self._hits: "OrderedDict[tuple, int]" = OrderedDict()

    def record(self, field_name: str, position: int, selector: str, primary: str) -> None:
        key = (field_name, position, selector, primary)
        self._hits[key] = self._hits.get(key, 0) + 1

    def __len__(self) -> int:
        return len(self._hits)

    def warnings(self, url: Optional[str] = None) -> List[dict]:
        out = []
        for (field_name, position, selector, primary), count in self._hits.items():
            out.append({
                "code": WARNING_SELECTOR_FALLBACK,
                "field": field_name,
                "selector": selector,
                "position": position,          # 0 = primary, so fallbacks are >= 1
                "primary_selector": primary,
                "count": count,
                "url": url,
                "message": (
                    f"Field {field_name!r}: primary selector {primary!r} found nothing; "
                    f"fallback #{position} {selector!r} was used for {count} item(s). "
                    "The site may have changed its markup."
                ),
            })
        return out


def resolve_field_text(
    item,
    spec: SelectorSpec,
    field_name: str = "",
    tracker: Optional[FallbackTracker] = None,
) -> Optional[str]:
    """
    Extract one field's text from `item`.

    * `spec` is a string: identical to the original engine behaviour, one
      `query_selector` call, text stripped, None when nothing matched.
    * `spec` is a list: selectors are tried in order. A selector "misses"
      if it matches nothing OR matches an element with blank text. A
      fallback selector that is itself invalid CSS is skipped, so one bad
      backup cannot take the whole page down.
    """
    if isinstance(spec, str):
        el = item.query_selector(spec)
        return el.inner_text().strip() if el else None

    for position, selector in enumerate(spec):
        try:
            el = item.query_selector(selector)
            text = el.inner_text().strip() if el else ""
        except Exception as exc:  # noqa: BLE001 - see docstring
            if position == 0:
                raise
            logger.warning("Skipping unusable fallback selector %r: %s", selector, exc)
            continue
        if not text:
            continue
        if position > 0 and tracker is not None:
            tracker.record(field_name, position, selector, spec[0])
        return text
    return None


# --------------------------------------------------------------------------
# 2. Embedded JSON-LD extraction
# --------------------------------------------------------------------------

_MAX_NODE_DEPTH = 20
_CONTAINER_KEYS = ("@graph", "itemListElement", "item", "mainEntity")


class _JsonLdCollector(HTMLParser):
    """Collects the raw text of every application/ld+json script block."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._capturing = False
        self._buffer: List[str] = []
        self.blocks: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            mime = (dict(attrs).get("type") or "").split(";")[0].strip().lower()
            if mime == "application/ld+json":
                self._capturing = True
                self._buffer = []

    def handle_data(self, data):
        if self._capturing:
            self._buffer.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._capturing:
            self.blocks.append("".join(self._buffer))
            self._capturing = False


def _clean_block(raw: str) -> str:
    text = raw.strip()
    text = re.sub(r"^(<!--|//\s*<!\[CDATA\[|/\*\s*<!\[CDATA\[\s*\*/)\s*", "", text)
    text = re.sub(r"\s*(-->|//\s*\]\]>|/\*\s*\]\]>\s*\*/)$", "", text)
    return text.strip()


def extract_jsonld_blocks(html: str) -> List[Any]:
    """
    Parse every `<script type="application/ld+json">` block in `html`.
    Malformed blocks are logged and skipped; they never raise.
    """
    if not html:
        return []
    collector = _JsonLdCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception as exc:  # noqa: BLE001 - malformed HTML must not stop a run
        logger.warning("Could not fully parse page HTML for JSON-LD: %s", exc)

    parsed: List[Any] = []
    for raw in collector.blocks:
        text = _clean_block(raw)
        if not text:
            continue
        try:
            parsed.append(json.loads(text, strict=False))
        except ValueError as exc:
            logger.warning("Skipping malformed JSON-LD block: %s", exc)
    return parsed


def _type_names(node: dict) -> set:
    raw = node.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    names = set()
    for v in values:
        if isinstance(v, str) and v:
            names.add(v.rsplit("/", 1)[-1].rsplit(":", 1)[-1].lower())
    return names


def _iter_nodes(data: Any, depth: int = 0) -> Iterator[dict]:
    """Walk lists, @graph, ItemList elements and wrapped `item`/`mainEntity` nodes."""
    if depth > _MAX_NODE_DEPTH:
        return
    if isinstance(data, list):
        for entry in data:
            yield from _iter_nodes(entry, depth + 1)
    elif isinstance(data, dict):
        yield data
        for key in _CONTAINER_KEYS:
            if key in data:
                yield from _iter_nodes(data[key], depth + 1)


def find_products(blocks: Sequence[Any]) -> List[dict]:
    """
    All Schema.org Product nodes found in the parsed blocks, in page order:
    top-level, inside @graph, and inside ItemList / ListItem wrappers. An
    Offer that names an `itemOffered` is treated as that product carrying
    that offer. Exact duplicates are dropped.
    """
    products: List[dict] = []
    seen = set()
    for node in _iter_nodes(list(blocks)):
        names = _type_names(node)
        product = None
        if "product" in names:
            product = node
        elif "offer" in names and isinstance(node.get("itemOffered"), dict):
            product = {**node["itemOffered"], "offers": node}
        if product is None:
            continue
        fingerprint = json.dumps(product, sort_keys=True, default=str)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        products.append(product)
    return products


def _text(value: Any, keys: Tuple[str, ...] = ("name", "@id", "url", "text", "value")) -> Optional[str]:
    """Turn a JSON-LD scalar / small object / list into clean text, or None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        value = value.strip()
        return value or None
    if isinstance(value, dict):
        for key in keys:
            found = _text(value.get(key), keys)
            if found:
                return found
        return None
    if isinstance(value, list):
        for entry in value:
            found = _text(entry, keys)
            if found:
                return found
    return None


def _first_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        for entry in value:
            if isinstance(entry, dict):
                return entry
    return {}


def _pick_offer(offers: Any) -> dict:
    """Offer, AggregateOffer, or a list of them: prefer one that carries a price."""
    if isinstance(offers, list):
        dicts = [o for o in offers if isinstance(o, dict)]
        for offer in dicts:
            if _text(offer.get("price")) or _text(offer.get("lowPrice")):
                return offer
        return dicts[0] if dicts else {}
    return offers if isinstance(offers, dict) else {}


def flatten_product(node: dict, base_url: Optional[str] = None) -> Dict[str, Optional[str]]:
    """
    A flat, predictable view of one Product node. Keys: name, description,
    sku, brand, image, url, price, currency, availability, rating,
    review_count. Missing values are None.
    """
    offer = _pick_offer(node.get("offers"))
    spec = _first_dict(offer.get("priceSpecification"))

    price = _text(offer.get("price")) or _text(offer.get("lowPrice")) or _text(spec.get("price"))
    currency = _text(offer.get("priceCurrency")) or _text(spec.get("priceCurrency"))
    availability = _text(offer.get("availability"))
    if availability:
        availability = availability.rstrip("/").rsplit("/", 1)[-1]

    url = _text(node.get("url")) or _text(offer.get("url"))
    if url and base_url:
        url = urljoin(base_url, url)

    rating = _first_dict(node.get("aggregateRating"))
    return {
        "name": _text(node.get("name")),
        "description": _text(node.get("description")),
        "sku": _text(node.get("sku")),
        "brand": _text(node.get("brand")),
        "image": _text(node.get("image"), keys=("url", "contentUrl")),
        "url": url,
        "price": price,
        "currency": currency,
        "availability": availability,
        "rating": _text(rating.get("ratingValue")),
        "review_count": _text(rating.get("reviewCount")) or _text(rating.get("ratingCount")),
    }


def _walk_path(node: Any, path: str) -> Any:
    current = node
    for part in path.split("."):
        if isinstance(current, list):
            if part.isdigit():
                index = int(part)
                current = current[index] if index < len(current) else None
                continue
            current = current[0] if current else None
        if isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def resolve_path(flat: Dict[str, Optional[str]], node: dict, path: str) -> Optional[str]:
    """A flattened key (`price`) wins; otherwise walk the raw node (`offers.seller.name`)."""
    if path in flat:
        return flat[path]
    return _text(_walk_path(node, path))


def records_from_jsonld(
    html: str,
    field_map: Dict[str, str],
    base_url: Optional[str] = None,
    blocks: Optional[Sequence[Any]] = None,
) -> List[dict]:
    """
    Build records shaped like CSS-extracted ones: {config_field: text}.
    `field_map` maps a config field name to a path, e.g.
    {"title": "name", "price": "price", "url": "url"}. Products that
    produce no value for any mapped field are dropped.
    """
    parsed = blocks if blocks is not None else extract_jsonld_blocks(html)
    records = []
    for node in find_products(parsed):
        flat = flatten_product(node, base_url=base_url)
        record = {name: resolve_path(flat, node, path) for name, path in field_map.items()}
        if any(v is not None for v in record.values()):
            records.append(record)
    return records


def structured_fallback_warning(url: Optional[str], count: int) -> dict:
    return {
        "code": WARNING_STRUCTURED_FALLBACK,
        "url": url,
        "count": count,
        "message": (
            f"CSS selectors produced no usable records; {count} record(s) were read "
            "from embedded JSON-LD instead. Value formats (for example price text) "
            "can differ from the CSS-extracted ones."
        ),
    }


# --------------------------------------------------------------------------
# 3. Soft-block and challenge page detection
# --------------------------------------------------------------------------

# Checked against the page title on every page (cheap, and very specific).
BLOCK_TITLE_MARKERS: Tuple[str, ...] = (
    "just a moment",
    "attention required",
    "access denied",
    "403 forbidden",
    "too many requests",
    "pardon our interruption",
    "are you a robot",
    "verify you are human",
)

# Checked against the HTML only when CSS extraction found zero items, so a
# real product page that merely mentions one of these phrases is not flagged.
BLOCK_BODY_MARKERS: Tuple[str, ...] = (
    "cf-browser-verification",
    "verify you are human",
    "unusual traffic",
    "access denied",
    "are you a robot",
    "checking your browser before accessing",
    "pardon our interruption",
)

MAX_BLOCK_SCAN_CHARS = 200_000   # challenge pages are small; skip scanning giant ones


class BlockDetectedError(Exception):
    """
    The page is a verification / access-denied page, not the real content.
    Retrying or pressing on would not help, so the engine records the page
    as failed and stops, rather than treating an empty page as "no products".
    """

    def __init__(self, message: str, *, url: Optional[str] = None,
                 location: str = "", marker: str = ""):
        super().__init__(message)
        self.url = url
        self.location = location      # "title" or "page"
        self.marker = marker


def find_block_marker(title: Optional[str], html: Optional[str], *,
                      items_found: Optional[int] = None) -> Optional[Tuple[str, str]]:
    """Return (location, marker) for the first marker found, else None."""
    lowered_title = (title or "").lower()
    for marker in BLOCK_TITLE_MARKERS:
        if marker in lowered_title:
            return ("title", marker)
    if items_found:          # the page served real items; do not second-guess it
        return None
    body = (html or "")[:MAX_BLOCK_SCAN_CHARS].lower()
    for marker in BLOCK_BODY_MARKERS:
        if marker in body:
            return ("page", marker)
    return None


def raise_if_blocked(title: Optional[str], html: Optional[str], *,
                     items_found: Optional[int] = None,
                     url: Optional[str] = None) -> None:
    hit = find_block_marker(title, html, items_found=items_found)
    if hit is None:
        return
    location, marker = hit
    raise BlockDetectedError(
        f"Block or challenge page detected at {url or 'page'} "
        f"({marker!r} found in {location})",
        url=url, location=location, marker=marker,
    )


def guard_page(page, url: str, items_found: int) -> None:
    """
    Inspect a loaded Playwright page. The title is always read; the full
    HTML only when no items were found. Failing to read the page is never
    treated as a block (the guard must not cause failures of its own).
    """
    try:
        title = page.title()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not read page title for block check: %s", exc)
        title = ""
    html = ""
    if not items_found:
        try:
            html = page.content()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not read page HTML for block check: %s", exc)
    raise_if_blocked(title, html, items_found=items_found, url=url)


def block_warning(exc: BlockDetectedError) -> dict:
    return {
        "code": WARNING_BLOCK_DETECTED,
        "url": exc.url,
        "marker": exc.marker,
        "location": exc.location,
        "message": str(exc),
    }