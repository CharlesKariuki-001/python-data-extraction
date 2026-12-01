"""Offline tests for src/healer.py and its hooks in config.py / extractor.py."""
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import src.extractor as extractor_module
from src.config import SiteConfigModel
from src.extractor import DynamicExtractor, ExtractionError, ExtractorConfig, ResilienceSettings
from src.healer import (
    BlockDetectedError,
    FallbackTracker,
    HealingSettings,
    extract_jsonld_blocks,
    find_block_marker,
    find_products,
    flatten_product,
    guard_page,
    normalize_selector_spec,
    raise_if_blocked,
    records_from_jsonld,
    resolve_field_text,
    validate_selector_spec,
)


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------

class FakeEl:
    def __init__(self, text):
        self._text = text

    def inner_text(self):
        return self._text

    def get_attribute(self, name):
        return self._text if name == "href" else None


class FakeItem:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def query_selector(self, selector):
        self.calls.append(selector)
        if selector == "!!bad!!":
            raise RuntimeError("invalid selector")
        value = self.mapping.get(selector)
        return None if value is None else FakeEl(value)


class FakePage:
    def __init__(self, items=(), title="Shop", html="<html><body></body></html>", next_href=None):
        self.items = list(items)
        self._title = title
        self._html = html
        self.next_href = next_href
        self.closed = False
        self.title_calls = 0
        self.content_calls = 0

    def query_selector_all(self, selector):
        return self.items

    def query_selector(self, selector):
        return FakeEl(self.next_href) if self.next_href else None

    def title(self):
        self.title_calls += 1
        return self._title

    def content(self):
        self.content_calls += 1
        return self._html

    def close(self):
        self.closed = True


def product_item(title="Mug", price="9.99"):
    return FakeItem({".title": title, ".price": price})


class _FakeBrowser:
    def close(self):
        pass


class _FakePlaywright:
    chromium = SimpleNamespace(launch=lambda headless=True: _FakeBrowser())


class _FakeSyncPlaywright:
    def __enter__(self):
        return _FakePlaywright()

    def __exit__(self, *exc):
        return False


def build_extractor(monkeypatch, pages, *, field_selectors=None, **config_kwargs):
    """An extractor whose page loads are served from the `pages` list."""
    monkeypatch.setattr(extractor_module, "sync_playwright", lambda: _FakeSyncPlaywright())
    monkeypatch.setattr(
        extractor_module, "create_context",
        lambda browser, settings: (object(), SimpleNamespace(blocked_count=0)),
    )
    config = ExtractorConfig(
        name="shop",
        base_url="https://shop.test/products",
        item_selector=".item",
        field_selectors=field_selectors or {"title": ".title", "price": ".price"},
        next_selector=".next",
        resilience=ResilienceSettings(page_delay_seconds=0),
        **config_kwargs,
    )
    extractor = DynamicExtractor(config, sleep=lambda s: None)
    queue = list(pages)
    extractor.loaded_urls = []

    def fake_load(context, url):
        extractor.loaded_urls.append(url)
        return queue.pop(0)

    extractor._load_page_with_retry = fake_load
    return extractor


MINIMAL = dict(
    name="shop",
    base_url="https://shop.test",
    item_selector=".item",
    field_selectors={"title": ".title", "price": ".price"},
)

PRODUCT_HTML = """<html><head>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Product", "name": "Blue Mug",
 "sku": "M-1", "url": "/p/blue-mug",
 "offers": {"@type": "Offer", "price": "12.50", "priceCurrency": "USD",
            "availability": "https://schema.org/InStock"}}
</script></head><body></body></html>"""


# --------------------------------------------------------------------------
# 1. Fallback selector chains
# --------------------------------------------------------------------------

def test_normalize_selector_spec():
    assert normalize_selector_spec(".a") == (".a",)
    assert normalize_selector_spec([".a", ".b"]) == (".a", ".b")


def test_single_string_selector_behaves_like_before():
    item = FakeItem({".price": "  $5  "})
    assert resolve_field_text(item, ".price") == "$5"
    assert item.calls == [".price"]


def test_single_string_selector_miss_and_blank_text():
    assert resolve_field_text(FakeItem({}), ".price") is None
    assert resolve_field_text(FakeItem({".price": "   "}), ".price") == ""


def test_chain_primary_hit_records_nothing():
    tracker = FallbackTracker()
    item = FakeItem({".v2": "5", ".v1": "6"})
    assert resolve_field_text(item, [".v2", ".v1"], "price", tracker) == "5"
    assert item.calls == [".v2"]
    assert len(tracker) == 0 and tracker.warnings() == []


def test_chain_falls_back_and_records_warning():
    tracker = FallbackTracker()
    for _ in range(3):
        item = FakeItem({"[itemprop='price']": "7"})
        value = resolve_field_text(
            item, [".price-v2", "[data-testid='price']", "[itemprop='price']"], "price", tracker)
        assert value == "7"
    [warning] = tracker.warnings(url="https://shop.test")
    assert warning["code"] == "selector_fallback_used"
    assert warning["field"] == "price"
    assert warning["selector"] == "[itemprop='price']"
    assert warning["primary_selector"] == ".price-v2"
    assert warning["position"] == 2
    assert warning["count"] == 3
    assert warning["url"] == "https://shop.test"


def test_chain_treats_blank_text_as_a_miss():
    item = FakeItem({".new": "   ", ".old": "8"})
    assert resolve_field_text(item, [".new", ".old"], "price", FallbackTracker()) == "8"


def test_chain_all_miss_returns_none():
    assert resolve_field_text(FakeItem({}), [".a", ".b"], "price", FallbackTracker()) is None


def test_chain_skips_invalid_fallback_but_not_invalid_primary():
    item = FakeItem({".ok": "1"})
    assert resolve_field_text(item, [".missing", "!!bad!!", ".ok"], "f", FallbackTracker()) == "1"
    with pytest.raises(RuntimeError):
        resolve_field_text(FakeItem({}), ["!!bad!!", ".ok"], "f")


def test_chain_works_without_a_tracker():
    assert resolve_field_text(FakeItem({".b": "2"}), [".a", ".b"], "f") == "2"


def test_validate_selector_spec():
    assert validate_selector_spec("f", ".a") == ".a"
    assert validate_selector_spec("f", [".a", ".b"]) == [".a", ".b"]
    for bad in ([], ["  "], [".a", ".a"], [".a", 3], 5, {"a": 1}):
        with pytest.raises(ValueError):
            validate_selector_spec("f", bad)


# --------------------------------------------------------------------------
# 2. JSON-LD
# --------------------------------------------------------------------------

def test_extract_blocks_basic_and_mime_parameters():
    html = """
    <script type="application/ld+json; charset=utf-8">{"a": 1}</script>
    <script type="text/javascript">var x = {"a": 2};</script>
    <SCRIPT TYPE="Application/LD+JSON">[{"b": 2}]</SCRIPT>"""
    assert extract_jsonld_blocks(html) == [{"a": 1}, [{"b": 2}]]


def test_extract_blocks_skips_malformed_and_empty():
    html = ('<script type="application/ld+json">{not json}</script>'
            '<script type="application/ld+json">   </script>'
            '<script type="application/ld+json">{"ok": true}</script>')
    assert extract_jsonld_blocks(html) == [{"ok": True}]
    assert extract_jsonld_blocks("") == []
    assert extract_jsonld_blocks(None) == []


def test_extract_blocks_strips_comment_and_cdata_wrappers():
    html = ('<script type="application/ld+json"><!-- {"a": 1} --></script>'
            '<script type="application/ld+json">//<![CDATA[\n{"b": 2}\n//]]></script>')
    assert extract_jsonld_blocks(html) == [{"a": 1}, {"b": 2}]


def test_extract_blocks_tolerates_raw_newlines_in_strings():
    html = '<script type="application/ld+json">{"name": "Line1\nLine2"}</script>'
    assert extract_jsonld_blocks(html) == [{"name": "Line1\nLine2"}]


def test_find_products_top_level_graph_and_type_forms():
    blocks = [
        {"@type": "Product", "name": "A"},
        {"@graph": [{"@type": "WebSite"}, {"@type": ["Thing", "schema:Product"], "name": "B"}]},
        {"@type": "https://schema.org/Product", "name": "C"},
    ]
    assert [p["name"] for p in find_products(blocks)] == ["A", "B", "C"]


def test_find_products_item_list_variants():
    blocks = [{
        "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "item": {"@type": "Product", "name": "A"}},
            {"@type": "Product", "name": "B"},
            {"@type": "ListItem", "position": 3, "url": "https://x"},
        ],
    }]
    assert [p["name"] for p in find_products(blocks)] == ["A", "B"]


def test_find_products_offer_with_item_offered_and_dedupe():
    blocks = [
        {"@type": "Offer", "price": "3", "itemOffered": {"@type": "Product", "name": "Gadget"}},
        {"@type": "Product", "name": "Dup"},
        {"@type": "Product", "name": "Dup"},
    ]
    products = find_products(blocks)
    assert [p["name"] for p in products] == ["Gadget", "Dup"]
    assert flatten_product(products[0])["price"] == "3"


def test_find_products_ignores_non_products_and_junk():
    assert find_products([{"@type": "Organization"}, "text", 5, None, []]) == []


def test_flatten_product_offer_shapes():
    simple = flatten_product({
        "name": " Mug ", "url": "/p/mug", "brand": {"@type": "Brand", "name": "Acme"},
        "image": ["https://img/1.jpg", "https://img/2.jpg"],
        "offers": {"price": 12.5, "priceCurrency": "USD",
                   "availability": "https://schema.org/OutOfStock"},
        "aggregateRating": {"ratingValue": 4.5, "reviewCount": 10},
    }, base_url="https://shop.test/list")
    assert simple["name"] == "Mug"
    assert simple["url"] == "https://shop.test/p/mug"
    assert simple["brand"] == "Acme"
    assert simple["image"] == "https://img/1.jpg"
    assert simple["price"] == "12.5"
    assert simple["currency"] == "USD"
    assert simple["availability"] == "OutOfStock"
    assert simple["rating"] == "4.5" and simple["review_count"] == "10"

    aggregate = flatten_product({"offers": {"@type": "AggregateOffer", "lowPrice": "4.00"}})
    assert aggregate["price"] == "4.00"

    several = flatten_product({"offers": [{"availability": "x"}, {"price": "9", "priceCurrency": "EUR"}]})
    assert several["price"] == "9" and several["currency"] == "EUR"

    spec = flatten_product({"offers": {"priceSpecification": {"price": "7", "priceCurrency": "GBP"}}})
    assert spec["price"] == "7" and spec["currency"] == "GBP"

    empty = flatten_product({})
    assert all(v is None for v in empty.values())


def test_records_from_jsonld_maps_config_field_names():
    records = records_from_jsonld(
        PRODUCT_HTML, {"title": "name", "price": "price", "link": "url"},
        base_url="https://shop.test/products")
    assert records == [{"title": "Blue Mug", "price": "12.50",
                        "link": "https://shop.test/p/blue-mug"}]


def test_records_from_jsonld_raw_dotted_paths_and_missing_values():
    html = ('<script type="application/ld+json">{"@type":"Product","name":"X",'
            '"offers":{"seller":{"name":"Acme"}}}</script>')
    [rec] = records_from_jsonld(html, {"seller": "offers.seller.name", "price": "price", "n": "nope.x"})
    assert rec == {"seller": "Acme", "price": None, "n": None}


def test_records_from_jsonld_drops_products_with_no_mapped_values():
    html = '<script type="application/ld+json">{"@type":"Product","sku":"1"}</script>'
    assert records_from_jsonld(html, {"title": "name"}) == []
    assert records_from_jsonld("<html></html>", {"title": "name"}) == []


# --------------------------------------------------------------------------
# 3. Block detection
# --------------------------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Just a moment...", "Attention Required! | Cloudflare", "Access Denied",
    "403 Forbidden", "Pardon Our Interruption", "Verify you are human",
])
def test_title_markers_detected(title):
    assert find_block_marker(title, "", items_found=5)[0] == "title"


@pytest.mark.parametrize("html", [
    '<div id="cf-browser-verification">', "<p>Please verify you are human</p>",
    "<p>We detected unusual traffic from your network</p>", "<h1>ACCESS DENIED</h1>",
])
def test_body_markers_detected_when_no_items(html):
    assert find_block_marker("Shop", html, items_found=0)[0] == "page"
    assert find_block_marker("Shop", html, items_found=None)[0] == "page"


def test_body_markers_ignored_when_items_were_found():
    html = "<p>Our returns policy: access denied for used goods</p>"
    assert find_block_marker("Shop", html, items_found=12) is None


def test_clean_page_not_flagged():
    assert find_block_marker("Products", "<html>All good</html>", items_found=0) is None


def test_oversized_pages_are_not_scanned_for_body_markers():
    html = ("x" * 200_001) + "access denied"
    assert find_block_marker("Shop", html, items_found=0) is None


def test_raise_if_blocked_carries_details():
    with pytest.raises(BlockDetectedError) as info:
        raise_if_blocked("Just a moment...", "", items_found=0, url="https://shop.test/p2")
    err = info.value
    assert err.url == "https://shop.test/p2"
    assert err.location == "title" and err.marker == "just a moment"
    assert "https://shop.test/p2" in str(err)
    raise_if_blocked("Shop", "<html></html>", items_found=0)   # no raise


def test_guard_page_reads_html_only_when_no_items():
    page = FakePage()
    guard_page(page, "https://shop.test", items_found=3)
    assert page.title_calls == 1 and page.content_calls == 0
    guard_page(page, "https://shop.test", items_found=0)
    assert page.content_calls == 1


def test_guard_page_raises_and_tolerates_unreadable_pages():
    with pytest.raises(BlockDetectedError):
        guard_page(FakePage(html="<div>verify you are human</div>"), "u", 0)

    class Broken(FakePage):
        def title(self):
            raise RuntimeError("closed")

        def content(self):
            raise RuntimeError("closed")

    guard_page(Broken(), "u", 0)   # must not raise


# --------------------------------------------------------------------------
# Config hooks
# --------------------------------------------------------------------------

def test_config_string_selectors_unchanged_and_healing_defaults_off():
    cfg = SiteConfigModel(**MINIMAL)
    assert cfg.field_selectors == MINIMAL["field_selectors"]
    ec = cfg.to_extractor_config()
    assert ec.field_selectors == {"title": ".title", "price": ".price"}
    assert ec.healing == HealingSettings(detect_blocks=False, jsonld_fields={})


def test_config_accepts_fallback_lists_and_passes_them_through():
    cfg = SiteConfigModel(**{**MINIMAL, "field_selectors": {
        "title": ".title",
        "price": [".price-v2", "[data-testid='price']", "[itemprop='price']"],
    }})
    ec = cfg.to_extractor_config()
    assert ec.field_selectors["price"] == [".price-v2", "[data-testid='price']", "[itemprop='price']"]
    assert ec.field_selectors["title"] == ".title"


@pytest.mark.parametrize("bad", [[], [" "], [".a", ".a"], [1], 7])
def test_config_rejects_bad_selector_values(bad):
    with pytest.raises(ValidationError):
        SiteConfigModel(**{**MINIMAL, "field_selectors": {"price": bad}})


def test_config_empty_field_selectors_message_unchanged():
    with pytest.raises(ValidationError, match="field_selectors cannot be empty"):
        SiteConfigModel(**{**MINIMAL, "field_selectors": {}})


def test_config_healing_block_defaults_and_jsonld():
    cfg = SiteConfigModel(**{**MINIMAL, "healing": {}})
    assert cfg.to_healing_settings() == HealingSettings(detect_blocks=True, jsonld_fields={})

    cfg = SiteConfigModel(**{**MINIMAL, "healing": {
        "detect_blocks": False, "jsonld_fields": {"title": "name", "price": "price"}}})
    s = cfg.to_extractor_config().healing
    assert s.detect_blocks is False and s.jsonld_enabled
    assert s.jsonld_fields == {"title": "name", "price": "price"}


def test_config_healing_rejects_unknown_keys_fields_and_missing_coverage():
    with pytest.raises(ValidationError):
        SiteConfigModel(**{**MINIMAL, "healing": {"detect_block": True}})
    with pytest.raises(ValidationError, match="unknown field"):
        SiteConfigModel(**{**MINIMAL, "healing": {"jsonld_fields": {"nope": "name"}}})
    with pytest.raises(ValidationError, match="must cover every required field"):
        SiteConfigModel(**{**MINIMAL, "healing": {"jsonld_fields": {"title": "name"}}})
    # Fine once the uncovered field is made optional
    SiteConfigModel(**{**MINIMAL, "required_fields": ["title"],
                       "healing": {"jsonld_fields": {"title": "name"}}})


# --------------------------------------------------------------------------
# Extractor integration
# --------------------------------------------------------------------------

def test_run_without_healing_never_touches_title_or_content(monkeypatch):
    page = FakePage(items=[product_item()])
    ex = build_extractor(monkeypatch, [page])
    records = ex.run()
    assert records == [{"title": "Mug", "price": "9.99"}]
    assert page.title_calls == 0 and page.content_calls == 0
    assert ex.last_run.warnings == [] and ex.last_run.blocked_urls == []
    assert ex.last_run.complete


def test_run_records_selector_fallback_warning(monkeypatch):
    items = [FakeItem({".title": "A", "[itemprop='price']": "1"}),
             FakeItem({".title": "B", "[itemprop='price']": "2"})]
    ex = build_extractor(
        monkeypatch, [FakePage(items=items)],
        field_selectors={"title": ".title", "price": [".price-v2", "[itemprop='price']"]})
    records = ex.run()
    assert [r["price"] for r in records] == ["1", "2"]
    [warning] = ex.last_run.warnings
    assert warning["code"] == "selector_fallback_used"
    assert warning["count"] == 2
    assert warning["url"] == "https://shop.test/products"
    assert ex.last_run.complete


def test_run_block_page_in_skip_mode_keeps_earlier_pages(monkeypatch):
    page1 = FakePage(items=[product_item("A", "1")], next_href="/page/2")
    page2 = FakePage(title="Just a moment...", html="<div>verify you are human</div>")
    ex = build_extractor(monkeypatch, [page1, page2], healing=HealingSettings(detect_blocks=True))
    records = ex.run()
    assert records == [{"title": "A", "price": "1"}]
    report = ex.last_run
    assert report.blocked_urls == ["https://shop.test/page/2"]
    assert report.failed_urls == ["https://shop.test/page/2"]
    assert report.complete is False
    assert report.pages_scraped == 1
    assert [w["code"] for w in report.warnings] == ["block_detected"]
    assert page2.closed and ex.loaded_urls == ["https://shop.test/products", "https://shop.test/page/2"]


def test_run_block_on_first_page_returns_nothing_and_is_incomplete(monkeypatch):
    page = FakePage(html="<p>We detected unusual traffic</p>")
    ex = build_extractor(monkeypatch, [page], healing=HealingSettings(detect_blocks=True))
    assert ex.run() == []
    assert ex.last_run.complete is False and ex.last_run.pages_scraped == 0


def test_run_block_page_in_abort_mode_raises_with_partials(monkeypatch):
    page1 = FakePage(items=[product_item("A", "1")], next_href="/page/2")
    page2 = FakePage(title="Access Denied")
    ex = build_extractor(
        monkeypatch, [page1, page2], healing=HealingSettings(detect_blocks=True))
    ex.config.resilience.on_page_failure = "abort"
    with pytest.raises(ExtractionError) as info:
        ex.run()
    assert info.value.partial_records == [{"title": "A", "price": "1"}]
    assert info.value.report.blocked_urls == ["https://shop.test/page/2"]
    assert isinstance(info.value.__cause__, BlockDetectedError)


def test_run_block_detection_off_by_default_even_for_block_looking_page(monkeypatch):
    page = FakePage(title="Access Denied")
    ex = build_extractor(monkeypatch, [page])
    assert ex.run() == []
    assert ex.last_run.complete and ex.last_run.blocked_urls == []


def test_run_real_items_on_page_with_stray_phrase_not_flagged(monkeypatch):
    page = FakePage(items=[product_item()], html="<p>unusual traffic policy</p>")
    ex = build_extractor(monkeypatch, [page], healing=HealingSettings(detect_blocks=True))
    assert len(ex.run()) == 1 and ex.last_run.complete


def test_run_uses_jsonld_when_css_finds_nothing(monkeypatch):
    page = FakePage(items=[], html=PRODUCT_HTML)
    healing = HealingSettings(jsonld_fields={"title": "name", "price": "price"})
    ex = build_extractor(monkeypatch, [page], healing=healing)
    assert ex.run() == [{"title": "Blue Mug", "price": "12.50"}]
    [warning] = ex.last_run.warnings
    assert warning["code"] == "structured_data_fallback_used" and warning["count"] == 1
    assert ex.last_run.records_kept == 1


def test_run_jsonld_used_when_css_records_are_all_invalid(monkeypatch):
    page = FakePage(items=[FakeItem({".title": "Broken"})], html=PRODUCT_HTML)
    healing = HealingSettings(jsonld_fields={"title": "name", "price": "price"})
    ex = build_extractor(monkeypatch, [page], healing=healing)
    assert ex.run() == [{"title": "Blue Mug", "price": "12.50"}]
    assert ex.last_run.records_dropped == 0


def test_run_jsonld_not_used_when_css_works(monkeypatch):
    page = FakePage(items=[product_item("Mug", "9.99")], html=PRODUCT_HTML)
    healing = HealingSettings(jsonld_fields={"title": "name", "price": "price"})
    ex = build_extractor(monkeypatch, [page], healing=healing)
    assert ex.run() == [{"title": "Mug", "price": "9.99"}]
    assert page.content_calls == 0 and ex.last_run.warnings == []


def test_run_jsonld_with_no_structured_data_leaves_page_empty(monkeypatch):
    page = FakePage(items=[], html="<html></html>")
    healing = HealingSettings(jsonld_fields={"title": "name", "price": "price"})
    ex = build_extractor(monkeypatch, [page], healing=healing)
    assert ex.run() == []
    assert ex.last_run.warnings == [] and ex.last_run.complete


def test_run_jsonld_fills_unmapped_optional_fields_with_none(monkeypatch):
    page = FakePage(items=[], html=PRODUCT_HTML)
    healing = HealingSettings(jsonld_fields={"title": "name"})
    ex = build_extractor(monkeypatch, [page], healing=healing, required_fields=("title",))
    assert ex.run() == [{"title": "Blue Mug", "price": None}]