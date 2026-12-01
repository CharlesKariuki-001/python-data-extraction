"""
Offline tests for Hardening Module 2: pre-extract actions, background JSON
capture, authorized session reuse, the proxy pool and the plain-HTTP mode.

Nothing here touches the internet or a real browser. Playwright objects are
small fakes; the http_fast tests talk to a throwaway local HTTP server.
"""
import importlib.util
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Error as PlaywrightError
from pydantic import ValidationError

import src.extractor as extractor_module
from src.actions_and_xhr import (
    ActionError,
    XHRInterceptor,
    XHRSettings,
    execute_pre_extract_actions,
    extract_records_from_json,
    get_path,
    validate_actions,
    value_to_text,
)
from src.browser import (
    NoHealthyProxyError,
    ProxyConfigError,
    ProxyRotator,
    SessionExpiredError,
    SessionSettings,
    capture_session,
    create_context,
    ensure_logged_in,
    main as browser_main,
    mask_proxy,
    playwright_proxy,
    resolve_proxy_specs,
    validate_proxy_specs,
    validate_storage_state_path,
)
from src.config import SiteConfigModel
from src.extractor import (
    DynamicExtractor,
    ExtractionError,
    ExtractorConfig,
    HttpFastSettings,
    ResilienceSettings,
)
from src.fast_http import (
    FastHttpExtractor,
    HttpResponse,
    RateLimiter,
    TransportError,
    cookie_header_for,
    load_storage_state_cookies,
)

PARSERS = [name for name in ("bs4", "selectolax") if importlib.util.find_spec(name)]
needs_parser = pytest.mark.skipif(not PARSERS, reason="needs beautifulsoup4 or selectolax")
parser_names = pytest.mark.parametrize("parser", PARSERS or ["auto"])


# ==========================================================================
# Fakes for Playwright
# ==========================================================================

class FakeElement:
    def __init__(self, page, selector, text=""):
        self.page, self.selector, self.text = page, selector, text

    def click(self, timeout=None):
        if self.selector in self.page.click_errors:
            raise PlaywrightError("element is not clickable")
        self.page.calls.append(("element.click", self.selector))

    def inner_text(self):
        return self.text

    def get_attribute(self, name):
        return self.text if name == "href" else None


class FakeResponse:
    def __init__(self, url, body, status=200, content_type="application/json"):
        self.url, self._body, self.status = url, body, status
        self.headers = {"content-type": content_type} if content_type else {}

    def text(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body if isinstance(self._body, str) else json.dumps(self._body)


class FakePage:
    """A loaded page. `elements` maps a selector to the text of the element it finds."""

    def __init__(self, items=(), elements=None, responses=(), title="Shop",
                 html="<html></html>", click_errors=(), wait_errors=(), goto_error=None):
        self.items = list(items)
        self.elements = dict(elements or {})
        self.responses = list(responses)
        self._title, self._html = title, html
        self.click_errors, self.wait_errors = set(click_errors), set(wait_errors)
        self.goto_error = goto_error
        self.handlers = []
        self.calls = []
        self.closed = False

    # events and navigation
    def on(self, event, handler):
        self.calls.append(("on", event))
        self.handlers.append(handler)

    def goto(self, url, wait_until=None):
        self.calls.append(("goto", url))
        if self.goto_error:
            raise self.goto_error
        for response in self.responses:
            for handler in self.handlers:
                handler(response)

    # actions
    def evaluate(self, script):
        self.calls.append(("evaluate", "scroll"))

    def wait_for_timeout(self, ms):
        self.calls.append(("wait_ms", ms))

    def click(self, selector, timeout=None):
        if selector in self.click_errors:
            raise PlaywrightError("click timed out")
        self.calls.append(("click", selector))

    def wait_for_selector(self, selector, timeout=None):
        if selector in self.wait_errors:
            raise PlaywrightError("wait timed out")
        self.calls.append(("wait_for", selector, timeout))

    # reading
    def query_selector(self, selector):
        self.calls.append(("query", selector))
        if selector in self.elements:
            return FakeElement(self, selector, self.elements[selector])
        return None

    def query_selector_all(self, selector):
        return self.items

    def title(self):
        return self._title

    def content(self):
        return self._html

    def close(self):
        self.closed = True


class FakeItem:
    def __init__(self, mapping):
        self.mapping = mapping

    def query_selector(self, selector):
        value = self.mapping.get(selector)
        return None if value is None else FakeElement(None, selector, value)


def product_item(title="Mug", price="9.99"):
    return FakeItem({".title": title, ".price": price})


class FakeContext:
    def __init__(self, pages, proxy=None, fail=False):
        self.pages, self.proxy, self.fail = list(pages), proxy, fail

    def new_page(self):
        if self.fail:
            raise PlaywrightError(f"proxy connection failed ({self.proxy})")
        return self.pages.pop(0)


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


BASE = "https://shop.test/products"


def build_browser_extractor(monkeypatch, make_context, **config_kwargs):
    """
    An extractor wired to fake contexts. `make_context(kwargs)` receives the
    keyword arguments create_context was given (storage_state_path, proxy)
    and returns a FakeContext. Returns (extractor, list_of_those_kwargs).
    """
    created = []

    def fake_create_context(browser, settings, **kwargs):
        created.append(kwargs)
        return make_context(kwargs), SimpleNamespace(blocked_count=0)

    monkeypatch.setattr(extractor_module, "sync_playwright", lambda: _FakeSyncPlaywright())
    monkeypatch.setattr(extractor_module, "create_context", fake_create_context)
    config = ExtractorConfig(
        name="shop", base_url=BASE, item_selector=".item",
        field_selectors=config_kwargs.pop("field_selectors", {"title": ".title", "price": ".price"}),
        next_selector=config_kwargs.pop("next_selector", ".next"),
        resilience=config_kwargs.pop("resilience", ResilienceSettings(page_delay_seconds=0)),
        **config_kwargs,
    )
    return DynamicExtractor(config, sleep=lambda s: None), created


# ==========================================================================
# 1. Pre-extract actions
# ==========================================================================

def test_validate_actions_fills_defaults_and_rejects_bad_input():
    cleaned = validate_actions([
        {"action": "scroll_to_bottom"},
        {"action": "click", "selector": ".show-price-btn", "optional": True},
        {"action": "wait_for", "selector": ".dynamic-price", "timeout_ms": 5000},
        {"action": "wait_ms", "ms": 1000},
    ])
    assert cleaned[0] == {"action": "scroll_to_bottom", "steps": 3, "delay_ms": 500}
    assert cleaned[1]["optional"] is True and cleaned[1]["timeout_ms"] == 5000
    assert cleaned[2]["optional"] is False
    assert validate_actions(None) == [] and validate_actions([]) == []

    for bad in (
        "scroll", [5], [{"action": "teleport"}], [{"action": "click"}],
        [{"action": "click", "selector": " "}], [{"action": "wait_ms", "ms": -1}],
        [{"action": "wait_ms", "ms": True}], [{"action": "scroll_to_bottom", "steps": 0}],
        [{"action": "click", "selector": ".a", "colour": "red"}],
        [{"action": "click", "selector": ".a", "optional": "yes"}],
        [{"action": "wait_ms", "ms": 1}] * 31,
    ):
        with pytest.raises(ValueError):
            validate_actions(bad)


def test_actions_run_in_order_on_a_mocked_page():
    page = FakePage(elements={".show-price-btn": "", ".dynamic-price": "$5"})
    results = execute_pre_extract_actions(page, validate_actions([
        {"action": "scroll_to_bottom", "steps": 2, "delay_ms": 300},
        {"action": "click", "selector": ".show-price-btn", "optional": True},
        {"action": "wait_for", "selector": ".dynamic-price", "timeout_ms": 4000},
        {"action": "wait_ms", "ms": 750},
    ]))
    assert page.calls == [
        ("evaluate", "scroll"), ("wait_ms", 300),
        ("evaluate", "scroll"), ("wait_ms", 300),
        ("query", ".show-price-btn"), ("element.click", ".show-price-btn"),
        ("wait_for", ".dynamic-price", 4000),
        ("wait_ms", 750),
    ]
    assert [r["status"] for r in results] == ["done"] * 4
    assert [r["index"] for r in results] == [1, 2, 3, 4]


def test_scroll_with_zero_delay_does_not_wait():
    page = FakePage()
    execute_pre_extract_actions(page, validate_actions(
        [{"action": "scroll_to_bottom", "steps": 2, "delay_ms": 0}]))
    assert page.calls == [("evaluate", "scroll")] * 2


def test_optional_click_on_a_missing_element_is_skipped():
    page = FakePage()
    [result] = execute_pre_extract_actions(page, validate_actions(
        [{"action": "click", "selector": ".nope", "optional": True}]))
    assert result["status"] == "skipped"
    assert ("element.click", ".nope") not in page.calls


def test_optional_click_that_errors_is_skipped_but_required_click_raises():
    page = FakePage(elements={".btn": ""}, click_errors={".btn"})
    [result] = execute_pre_extract_actions(page, validate_actions(
        [{"action": "click", "selector": ".btn", "optional": True}]))
    assert result["status"] == "skipped"
    with pytest.raises(ActionError) as info:
        execute_pre_extract_actions(page, validate_actions([{"action": "click", "selector": ".btn"}]))
    assert info.value.action == "click" and info.value.selector == ".btn"


def test_wait_for_timeout_raises_unless_optional():
    page = FakePage(wait_errors={".price"})
    with pytest.raises(ActionError):
        execute_pre_extract_actions(page, validate_actions([{"action": "wait_for", "selector": ".price"}]))
    [result] = execute_pre_extract_actions(page, validate_actions(
        [{"action": "wait_for", "selector": ".price", "optional": True}]))
    assert result["status"] == "skipped"


def test_a_failed_required_action_stops_the_remaining_actions():
    page = FakePage(click_errors={".btn"}, elements={".btn": ""})
    with pytest.raises(ActionError):
        execute_pre_extract_actions(page, validate_actions([
            {"action": "click", "selector": ".btn"}, {"action": "wait_ms", "ms": 10}]))
    assert ("wait_ms", 10) not in page.calls


def test_actions_are_logged(caplog):
    caplog.set_level(logging.INFO)
    execute_pre_extract_actions(FakePage(), validate_actions([{"action": "wait_ms", "ms": 5}]))
    assert "pre_extract_action 1/1 wait_ms -> done" in caplog.text


# ==========================================================================
# 2. XHR / JSON interception
# ==========================================================================

PRODUCTS_PAYLOAD = {"data": {"products": [
    {"name": "Blue Mug", "pricing": {"amount": 19.99, "currency": "USD"}},
    {"name": "Red Mug", "pricing": {"amount": 24}},
    "not an object",
    {"name": "Free Gift", "pricing": {"amount": 0}},
]}}
XHR_SETTINGS = XHRSettings(
    url_pattern="/api/v1/products", items_path="data.products",
    field_map={"title": "name", "price": "pricing.amount"},
)


def test_get_path_and_value_to_text():
    data = {"a": {"b": [{"c": 5}, {"c": 6}]}, "n": None}
    assert get_path(data, "a.b.1.c") == 6
    assert get_path(data, "a.b.9.c") is None
    assert get_path(data, "a.x") is None and get_path(data, "n.deeper") is None
    assert get_path(data, "") is data
    assert value_to_text(19.99) == "19.99" and value_to_text(True) == "true"
    assert value_to_text("  x ") == "x" and value_to_text("  ") is None and value_to_text(None) is None
    assert value_to_text({"b": 1, "a": 2}) == '{"a":2,"b":1}'


def test_extract_records_from_json_shapes():
    fmap = {"title": "name"}
    assert extract_records_from_json([{"name": "A"}, {"name": "B"}], "", fmap) == [
        {"title": "A"}, {"title": "B"}]
    assert extract_records_from_json({"results": {"name": "Solo"}}, "results", fmap) == [{"title": "Solo"}]
    assert extract_records_from_json({"results": "nope"}, "results", fmap) == []
    assert extract_records_from_json({}, "missing.path", fmap) == []


def test_interceptor_extracts_nested_prices_from_a_background_response():
    page = FakePage()
    interceptor = XHRInterceptor(XHR_SETTINGS)
    interceptor.attach(page)
    assert page.calls == [("on", "response")]          # attached before any navigation

    for handler in page.handlers:
        handler(FakeResponse("https://shop.test/api/v1/products?page=1", PRODUCTS_PAYLOAD))
    records = interceptor.harvest()
    assert records == [
        {"title": "Blue Mug", "price": "19.99"},
        {"title": "Red Mug", "price": "24"},
        {"title": "Free Gift", "price": "0"},
    ]


def test_interceptor_filters_by_url_status_and_content_type():
    interceptor = XHRInterceptor(XHR_SETTINGS)
    for response in (
        FakeResponse("https://shop.test/api/v2/other", PRODUCTS_PAYLOAD),
        FakeResponse("https://shop.test/api/v1/products", PRODUCTS_PAYLOAD, status=500),
        FakeResponse("https://shop.test/api/v1/products", "<html>", content_type="text/html"),
    ):
        interceptor._on_response(response)
    assert interceptor.harvest() == [] and interceptor.matched_count == 0
    interceptor._on_response(FakeResponse("https://shop.test/api/v1/products", PRODUCTS_PAYLOAD, content_type=None))
    assert len(interceptor.harvest()) == 3          # a missing content type is still tried


def test_interceptor_supports_regex_patterns_and_invalid_regex_as_plain_text():
    regex = XHRInterceptor(XHRSettings(url_pattern=r"/api/v\d+/products", field_map={"t": "name"}))
    assert regex.matches_url("https://x.test/api/v7/products?x=1")
    assert not regex.matches_url("https://x.test/api/vX/products")
    odd = XHRInterceptor(XHRSettings(url_pattern="/search?q=(", field_map={"t": "name"}))
    assert odd.matches_url("https://x.test/search?q=(a") and not odd.matches_url("https://x.test/other")


def test_interceptor_survives_malformed_bodies_and_dedupes_repeats():
    interceptor = XHRInterceptor(XHR_SETTINGS)
    interceptor._on_response(FakeResponse("https://shop.test/api/v1/products", "{not json"))
    interceptor._on_response(FakeResponse("https://shop.test/api/v1/products", RuntimeError("body gone")))
    good = {"data": {"products": [{"name": "A", "pricing": {"amount": 1}}]}}
    interceptor._on_response(FakeResponse("https://shop.test/api/v1/products", good))
    interceptor._on_response(FakeResponse("https://shop.test/api/v1/products", good))   # page fired it twice
    assert interceptor.harvest() == [{"title": "A", "price": "1"}]
    assert interceptor.parse_failures == 2


def test_interceptor_listener_never_raises():
    interceptor = XHRInterceptor(XHR_SETTINGS)
    interceptor._on_response(object())     # no url / headers at all
    assert interceptor.harvest() == []


def test_xhr_records_flow_through_the_extractor_pipeline(monkeypatch):
    page = FakePage(
        items=[], elements={},
        responses=[FakeResponse("https://shop.test/api/v1/products?page=1", PRODUCTS_PAYLOAD)],
    )
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([page]), xhr_capture=XHR_SETTINGS)
    records = ex.run()
    assert records == [
        {"title": "Blue Mug", "price": "19.99"},
        {"title": "Red Mug", "price": "24"},
        {"title": "Free Gift", "price": "0"},
    ]
    assert ex.last_run.records_kept == 3 and ex.last_run.complete
    # listener was attached before navigation
    assert [c[0] for c in page.calls[:2]] == ["on", "goto"]


def test_xhr_records_are_cleaned_and_validated_like_css_records(monkeypatch):
    payload = {"data": {"products": [{"name": "Good", "pricing": {"amount": 5}}, {"name": "No price"}]}}
    page = FakePage(responses=[FakeResponse("https://shop.test/api/v1/products", payload)])
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([page]), xhr_capture=XHR_SETTINGS)
    assert ex.run() == [{"title": "Good", "price": "5"}]
    assert ex.last_run.records_dropped == 1


def test_html_is_used_when_no_background_json_arrives(monkeypatch):
    page = FakePage(items=[product_item("Mug", "9.99")], responses=[])
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([page]), xhr_capture=XHR_SETTINGS)
    assert ex.run() == [{"title": "Mug", "price": "9.99"}]
    assert [w["code"] for w in ex.last_run.warnings] == ["xhr_capture_empty"]


def test_without_xhr_capture_nothing_is_attached(monkeypatch):
    page = FakePage(items=[product_item()])
    ex, _ = build_browser_extractor(monkeypatch, lambda kw: FakeContext([page]))
    ex.run()
    assert ("on", "response") not in page.calls


# ==========================================================================
# 3. Pre-extract actions inside a run
# ==========================================================================

def test_actions_run_after_load_and_before_items_are_read(monkeypatch):
    page = FakePage(items=[product_item()], elements={".more": ""})
    actions = tuple(validate_actions([
        {"action": "scroll_to_bottom", "steps": 1, "delay_ms": 0},
        {"action": "click", "selector": ".more", "optional": True},
    ]))
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([page]), pre_extract_actions=actions)
    assert ex.run() == [{"title": "Mug", "price": "9.99"}]
    names = [c[0] for c in page.calls]
    assert names.index("goto") < names.index("evaluate") < names.index("element.click")


def test_a_failed_required_action_fails_the_page_and_holds_back_removals(monkeypatch):
    page = FakePage(items=[product_item()], click_errors={".more"}, elements={".more": ""})
    actions = tuple(validate_actions([{"action": "click", "selector": ".more"}]))
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([page]), pre_extract_actions=actions)
    assert ex.run() == []
    report = ex.last_run
    assert report.failed_urls == [BASE] and report.complete is False and report.blocked_urls == []
    assert [w["code"] for w in report.warnings] == ["action_failed"]


def test_a_failed_required_action_aborts_in_abort_mode(monkeypatch):
    page = FakePage(click_errors={".more"})
    actions = tuple(validate_actions([{"action": "click", "selector": ".more"}]))
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([page]), pre_extract_actions=actions,
        resilience=ResilienceSettings(page_delay_seconds=0, on_page_failure="abort"))
    with pytest.raises(ExtractionError) as info:
        ex.run()
    assert isinstance(info.value.__cause__, ActionError)


# ==========================================================================
# 4. Session state and the expiry guard
# ==========================================================================

class FakeBrowserForContext:
    def __init__(self):
        self.kwargs = None
        self.context = SimpleNamespace(
            set_default_timeout=lambda ms: None,
            set_default_navigation_timeout=lambda ms: None,
            route=lambda pattern, handler: None,
        )

    def new_context(self, **kwargs):
        self.kwargs = kwargs
        return self.context


def test_create_context_without_extras_is_unchanged():
    browser = FakeBrowserForContext()
    create_context(browser, ResilienceSettings(user_agent="UA/1"))
    assert browser.kwargs == {"user_agent": "UA/1"}


def test_storage_state_is_passed_to_new_context_when_the_file_exists(tmp_path):
    state = tmp_path / "state.json"
    state.write_text("{}")
    browser = FakeBrowserForContext()
    create_context(browser, ResilienceSettings(user_agent="UA/1"), storage_state_path=str(state))
    assert browser.kwargs["storage_state"] == str(state)


def test_a_missing_session_file_is_skipped_with_a_warning(tmp_path, caplog):
    browser = FakeBrowserForContext()
    create_context(browser, ResilienceSettings(user_agent="UA/1"),
                   storage_state_path=str(tmp_path / "absent.json"))
    assert "storage_state" not in browser.kwargs
    assert "does not exist yet" in caplog.text


def test_create_context_passes_the_proxy_with_credentials_separated():
    browser = FakeBrowserForContext()
    create_context(browser, ResilienceSettings(user_agent="UA/1"),
                   proxy="http://user:p%40ss@proxy.test:8080")
    assert browser.kwargs["proxy"] == {
        "server": "http://proxy.test:8080", "username": "user", "password": "p@ss"}


def test_ensure_logged_in_raises_session_expired_when_the_marker_is_missing():
    ensure_logged_in(FakePage(elements={"#account-menu": ""}), "#account-menu", BASE)   # fine
    ensure_logged_in(FakePage(), None, BASE)                                              # nothing to check
    with pytest.raises(SessionExpiredError) as info:
        ensure_logged_in(FakePage(), "#account-menu", BASE)
    assert info.value.selector == "#account-menu" and info.value.url == BASE
    assert "save-session" in str(info.value)


def test_run_passes_the_session_file_to_create_context_and_proceeds_when_logged_in(monkeypatch):
    session = SessionSettings("sessions/portal.json", logged_in_selector="#account-menu")
    page = FakePage(items=[product_item()], elements={"#account-menu": ""})
    ex, created = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([page]), session=session)
    assert ex.run() == [{"title": "Mug", "price": "9.99"}]
    assert created == [{"storage_state_path": "sessions/portal.json"}]
    assert ex.last_run.complete


def test_an_expired_session_fails_the_page_and_holds_back_removals(monkeypatch):
    session = SessionSettings("sessions/portal.json", logged_in_selector="#account-menu")
    page = FakePage(items=[product_item()])          # login page: no #account-menu
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([page]), session=session)
    assert ex.run() == []
    report = ex.last_run
    assert report.failed_urls == [BASE] and report.complete is False
    assert report.blocked_urls == []
    [warning] = report.warnings
    assert warning["code"] == "session_expired" and "save-session" in warning["message"]
    assert page.closed


def test_an_expired_session_aborts_in_abort_mode(monkeypatch):
    session = SessionSettings("sessions/portal.json", logged_in_selector="#account-menu")
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([FakePage()]), session=session,
        resilience=ResilienceSettings(page_delay_seconds=0, on_page_failure="abort"))
    with pytest.raises(ExtractionError) as info:
        ex.run()
    assert isinstance(info.value.__cause__, SessionExpiredError)
    assert "session expired" in str(info.value)


def test_no_logged_in_selector_means_no_check(monkeypatch):
    session = SessionSettings("sessions/portal.json")
    page = FakePage(items=[product_item()])
    ex, _ = build_browser_extractor(monkeypatch, lambda kw: FakeContext([page]), session=session)
    assert len(ex.run()) == 1


def test_storage_state_path_must_stay_inside_sessions():
    assert validate_storage_state_path("sessions/client_portal_state.json") == "sessions/client_portal_state.json"
    assert validate_storage_state_path("sessions\\a\\b.json") == "sessions/a/b.json"
    for bad in ("", "  ", "/etc/state.json", "../sessions/x.json", "sessions/../x.json",
                "state.json", "sessions/state.txt", "other/state.json", "C:/sessions/x.json", "sessions"):
        with pytest.raises(ValueError):
            validate_storage_state_path(bad)


YAML_WITH_SESSION = """
name: shop
base_url: https://shop.test
item_selector: .item
field_selectors: {title: .title, price: .price}
session:
  storage_state_path: sessions/portal.json
  login_url: https://shop.test/login
"""


class _FakeSaveSession:
    """A stand-in for sync_playwright() that records what capture_session does."""

    def __init__(self, order):
        self.order, self.launch_kwargs, self.visited = order, None, None
        outer = self

        class Page:
            def goto(self, url):
                outer.visited = url
                outer.order.append("goto")

        class Context:
            def new_page(self):
                return Page()

            def storage_state(self, path):
                outer.order.append("storage_state")
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write('{"cookies": []}')

        class Browser:
            def new_context(self, **kwargs):
                return Context()

            def close(self):
                outer.order.append("close")

        def launch(**kwargs):
            outer.launch_kwargs = kwargs
            return Browser()

        self.p = SimpleNamespace(chromium=SimpleNamespace(launch=launch))

    def __call__(self):
        return self

    def __enter__(self):
        return self.p

    def __exit__(self, *exc):
        return False


def test_save_session_opens_a_headed_browser_and_saves_after_enter(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "shop.yaml").write_text(YAML_WITH_SESSION)
    order, out = [], []
    fake = _FakeSaveSession(order)

    path = capture_session(
        "shop.yaml", input_fn=lambda prompt: order.append("enter") or "",
        out=out.append, playwright_factory=fake)

    assert fake.launch_kwargs == {"headless": False}
    assert fake.visited == "https://shop.test/login"
    assert order == ["goto", "enter", "storage_state", "close"]       # saved only after Enter
    assert path.as_posix() == "sessions/portal.json" and path.exists()
    assert (tmp_path / "sessions" / ".gitignore").read_text().startswith("*")
    assert any("Session saved" in line for line in out)


def test_save_session_falls_back_to_base_url_and_needs_a_session_block(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.yaml").write_text(YAML_WITH_SESSION.replace("  login_url: https://shop.test/login\n", ""))
    fake = _FakeSaveSession([])
    capture_session("a.yaml", input_fn=lambda p: "", out=lambda m: None, playwright_factory=fake)
    assert fake.visited == "https://shop.test"

    (tmp_path / "b.yaml").write_text(YAML_WITH_SESSION.split("session:")[0])
    with pytest.raises(ValueError, match="no session"):
        capture_session("b.yaml", input_fn=lambda p: "", out=lambda m: None, playwright_factory=fake)
    assert browser_main(["save-session", "b.yaml"]) == 2


# ==========================================================================
# 5. Proxy pool
# ==========================================================================

P1, P2, P3 = ("http://u:pw1secret@p1.test:8080", "http://u:pw2secret@p2.test:8080", "http://p3.test:3128")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_rotator_round_robins_through_the_pool():
    rotator = ProxyRotator([P1, P2, P3])
    assert [rotator.next() for _ in range(6)] == [P1, P2, P3, P1, P2, P3]
    assert len(rotator) == 3


def test_rotator_benches_a_proxy_after_two_failures_in_a_row():
    rotator = ProxyRotator([P1, P2])
    rotator.report_failure(P1)
    assert [rotator.next() for _ in range(2)] == [P1, P2]      # one failure: still in the pool
    rotator.report_failure(P1)                                   # second in a row: benched
    assert [rotator.next() for _ in range(4)] == [P2, P2, P2, P2]
    assert rotator.status()[0]["benched"] is True


def test_a_success_resets_the_failure_count():
    rotator = ProxyRotator([P1, P2])
    rotator.report_failure(P1)
    rotator.report_success(P1)
    rotator.report_failure(P1)
    assert P1 in [rotator.next(), rotator.next()]


def test_benched_proxies_rejoin_after_the_bench_time():
    clock = Clock()
    rotator = ProxyRotator([P1, P2], bench_seconds=60, clock=clock)
    rotator.report_failure(P1)
    rotator.report_failure(P1)
    assert [rotator.next() for _ in range(2)] == [P2, P2]
    clock.now += 61
    assert P1 in [rotator.next(), rotator.next()]
    rotator.report_failure(P1)             # a fresh start: one failure does not bench it again
    assert P1 in [rotator.next(), rotator.next()]


def test_all_proxies_benched_raises():
    rotator = ProxyRotator([P1])
    rotator.report_failure(P1)
    rotator.report_failure(P1)
    with pytest.raises(NoHealthyProxyError):
        rotator.next()


def test_an_empty_pool_is_rejected():
    with pytest.raises(ProxyConfigError):
        ProxyRotator([])


def test_proxy_credentials_are_masked_everywhere():
    assert mask_proxy(P1) == "http://***@p1.test:8080"
    assert mask_proxy(P3) == "http://p3.test:3128"
    rotator = ProxyRotator([P1, P2])
    assert "pw1secret" not in repr(rotator) and "pw2secret" not in repr(rotator)
    assert "pw1secret" not in str(rotator.status())
    scrubbed = rotator.scrub(f"connect to {P1} failed; auth pw2secret rejected")
    assert "pw1secret" not in scrubbed and "pw2secret" not in scrubbed
    assert "http://***@p1.test:8080" in scrubbed


def test_benching_is_logged_without_the_password(caplog):
    caplog.set_level(logging.DEBUG)
    rotator = ProxyRotator([P1, P2])
    rotator.report_failure(P1)
    rotator.report_failure(P1)
    assert "Benched proxy http://***@p1.test:8080" in caplog.text
    assert "pw1secret" not in caplog.text


def test_proxy_specs_resolve_from_the_environment():
    env = {"PX_USER": "alice", "PX_PASS": "s3cret!", "PX_FULL": "http://bob:pw@h.test:1"}
    assert resolve_proxy_specs(
        ["http://${PX_USER}:${PX_PASS}@proxy.test:8080", "${PX_FULL}"], env,
    ) == ["http://alice:s3cret!@proxy.test:8080", "http://bob:pw@h.test:1"]
    with pytest.raises(ProxyConfigError) as info:
        resolve_proxy_specs(["http://${PX_USER}:${NOPE}@h:1", "${ALSO_NOPE}"], env)
    assert "NOPE" in str(info.value) and "ALSO_NOPE" in str(info.value)
    assert "alice" not in str(info.value)
    with pytest.raises(ProxyConfigError):
        resolve_proxy_specs(["${PX_USER}"], env)          # resolves to "alice": not a URL


def test_rotator_from_specs_reads_the_real_environment(monkeypatch):
    monkeypatch.setenv("PX_PASS", "envpassword")
    rotator = ProxyRotator.from_specs(["http://u:${PX_PASS}@p.test:1"])
    assert rotator.next() == "http://u:envpassword@p.test:1"
    assert "envpassword" not in repr(rotator)


def test_validate_proxy_specs():
    assert validate_proxy_specs(None) == []
    ok = ["${PROXY_1}", "http://${U}:${P}@h.test:8080", "https://h.test:1", "socks5://h.test:1080"]
    assert validate_proxy_specs(ok) == ok
    for bad in ("x", [""], ["ftp://h"], ["proxy.test:8080"], ["http://user:literal@h.test:1"],
                ["http://${U}:literal@h.test:1"], ["${lower}"], ["${A}", "${A}"], [5]):
        with pytest.raises(ValueError):
            validate_proxy_specs(bad)


def test_playwright_proxy_dict():
    assert playwright_proxy("http://p3.test:3128") == {"server": "http://p3.test:3128"}
    assert playwright_proxy(P1) == {"server": "http://p1.test:8080", "username": "u", "password": "pw1secret"}


def test_browser_run_rotates_proxies_across_retries_and_never_logs_passwords(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("PX_PASS", "hunter2password")
    spec1 = "http://u:${PX_PASS}@p1.test:8080"
    spec2 = "http://u:${PX_PASS}@p2.test:8080"
    good = FakePage(items=[product_item()])

    def make(kwargs):
        proxy = kwargs["proxy"]
        return FakeContext([good] if "p2.test" in proxy else [], proxy=proxy, fail="p1.test" in proxy)

    ex, created = build_browser_extractor(monkeypatch, make, proxies=(spec1, spec2))
    assert ex.run() == [{"title": "Mug", "price": "9.99"}]
    assert [c["proxy"].split("@")[1] for c in created] == ["p1.test:8080", "p2.test:8080"]
    assert "Loaded " in caplog.text and "via proxy http://***@p2.test:8080" in caplog.text
    assert "hunter2password" not in caplog.text


def test_browser_run_fails_the_page_when_every_proxy_is_benched(monkeypatch, caplog):
    monkeypatch.setenv("PX_PASS", "hunter2password")
    ex, _ = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([], proxy=kw["proxy"], fail=True),
        proxies=("http://u:${PX_PASS}@p1.test:8080",),
        resilience=ResilienceSettings(page_delay_seconds=0, max_attempts=4))
    assert ex.run() == []
    assert ex.last_run.failed_urls == [BASE] and not ex.last_run.complete
    assert "hunter2password" not in caplog.text


def test_a_missing_proxy_variable_fails_before_the_browser_starts(monkeypatch):
    monkeypatch.delenv("PX_MISSING", raising=False)
    ex, created = build_browser_extractor(
        monkeypatch, lambda kw: FakeContext([]), proxies=("http://u:${PX_MISSING}@p.test:1",))
    with pytest.raises(ProxyConfigError, match="PX_MISSING"):
        ex.run()
    assert created == []


# ==========================================================================
# 6. Config schema
# ==========================================================================

MINIMAL = dict(
    name="shop", base_url="https://shop.test", item_selector=".item",
    field_selectors={"title": ".title", "price": ".price"},
)


def test_existing_configs_get_safe_defaults():
    cfg = SiteConfigModel(**MINIMAL)
    assert cfg.mode == "browser" and cfg.pre_extract_actions == [] and cfg.proxies == []
    assert cfg.xhr_capture is None and cfg.session is None and cfg.http_fast is None
    ec = cfg.to_extractor_config()
    assert ec.mode == "browser" and ec.pre_extract_actions == () and ec.proxies == ()
    assert ec.xhr_capture is None and ec.session is None and ec.http_fast == HttpFastSettings()


def test_full_deep_extraction_config_round_trips():
    cfg = SiteConfigModel(**MINIMAL, **{
        "pre_extract_actions": [
            {"action": "scroll_to_bottom", "steps": 3, "delay_ms": 500},
            {"action": "click", "selector": ".show-price-btn", "optional": True},
            {"action": "wait_for", "selector": ".dynamic-price", "timeout_ms": 5000},
            {"action": "wait_ms", "ms": 1000},
        ],
        "xhr_capture": {"url_pattern": "/api/v1/products", "items_path": "data.items",
                        "field_map": {"title": "name", "price": "pricing.amount"}},
        "session": {"storage_state_path": "sessions/client_portal_state.json",
                    "logged_in_selector": "#account-menu"},
        "proxies": ["${PROXY_1}", "http://${PX_USER}:${PX_PASS}@h.test:8080"],
    })
    ec = cfg.to_extractor_config()
    assert [a["action"] for a in ec.pre_extract_actions] == [
        "scroll_to_bottom", "click", "wait_for", "wait_ms"]
    assert ec.xhr_capture == XHRSettings(
        url_pattern="/api/v1/products", items_path="data.items",
        field_map={"title": "name", "price": "pricing.amount"})
    assert ec.session == SessionSettings(
        "sessions/client_portal_state.json", "#account-menu", None)
    assert ec.proxies == ("${PROXY_1}", "http://${PX_USER}:${PX_PASS}@h.test:8080")


@pytest.mark.parametrize("override", [
    {"mode": "turbo"},
    {"pre_extract_actions": [{"action": "teleport"}]},
    {"xhr_capture": {"url_pattern": "", "field_map": {"title": "name"}}},
    {"xhr_capture": {"url_pattern": "/a", "field_map": {}}},
    {"xhr_capture": {"url_pattern": "/a", "field_map": {"title": "name"}}},                 # misses price
    {"xhr_capture": {"url_pattern": "/a", "field_map": {"title": "n", "price": "p", "ghost": "g"}}},
    {"xhr_capture": {"url_pattern": "/a", "items_path": ".bad", "field_map": {"title": "n", "price": "p"}}},
    {"xhr_capture": {"url_pattern": "/a", "field_map": {"title": "n", "price": "p"}, "extra": 1}},
    {"session": {"storage_state_path": "/abs/state.json"}},
    {"session": {"storage_state_path": "sessions/s.json", "logged_in_selector": " "}},
    {"session": {"storage_state_path": "sessions/s.json", "login_url": "ftp://x"}},
    {"session": {}},
    {"proxies": ["http://user:literal@h.test:1"]},
    {"proxies": ["nonsense"]},
    {"http_fast": {"max_concurrency": 2}},                                                  # needs mode: http_fast
])
def test_bad_deep_extraction_settings_are_rejected(override):
    with pytest.raises(ValidationError):
        SiteConfigModel(**{**MINIMAL, **override})


def test_xhr_field_map_only_needs_to_cover_required_fields():
    SiteConfigModel(**MINIMAL, required_fields=["title"],
                    xhr_capture={"url_pattern": "/a", "field_map": {"title": "name"}})


def test_http_fast_config_and_its_restrictions():
    cfg = SiteConfigModel(**MINIMAL, mode="http_fast", http_fast={
        "max_concurrency": 8, "min_interval_seconds": 0.5,
        "page_url_template": "https://shop.test/p?page={page}", "first_page": 0, "parser": "bs4"})
    ec = cfg.to_extractor_config()
    assert ec.mode == "http_fast"
    assert ec.http_fast == HttpFastSettings(8, 0.5, "https://shop.test/p?page={page}", 0, "bs4")
    SiteConfigModel(**MINIMAL, mode="http_fast")        # no block at all is fine

    for bad in (
        {"pre_extract_actions": [{"action": "wait_ms", "ms": 5}]},
        {"wait_selector": ".x"},
        {"http_fast": {"page_url_template": "https://x/p"}},                    # no {page}
        {"http_fast": {"page_url_template": "/p?page={page}"}},                 # not absolute
        {"http_fast": {"max_concurrency": 0}},
        {"http_fast": {"max_concurrency": 51}},
        {"http_fast": {"parser": "lxml"}},
        {"http_fast": {"page_url_template": "https://x/p?page={page}"}, "next_selector": ".next"},
    ):
        with pytest.raises(ValidationError):
            SiteConfigModel(**{**MINIMAL, "mode": "http_fast", **bad})


# ==========================================================================
# 7. http_fast mode against a local mock server
# ==========================================================================

def listing(page, count=2, title="Shop", extra=""):
    rows = "".join(
        f'<div class="item"><span class="title">Item {page}-{i}</span>'
        f'<span class="price">${page}{i}.00</span></div>' for i in range(count))
    return f"<html><head><title>{title}</title></head><body>{extra}{rows}</body></html>"


def expected_rows(page, count=2):
    return [{"title": f"Item {page}-{i}", "price": f"${page}{i}.00"} for i in range(count)]


class ServerState:
    def __init__(self):
        self.lock = threading.Lock()
        self.inflight = 0
        self.max_inflight = 0
        self.log = []                 # (path, headers)
        self.flaky_hits = 0
        self.offsite_cookie = "unset"


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    state = ServerState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type="text/html; charset=utf-8", headers=()):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            number = int(query.get("page", ["1"])[0])
            with state.lock:
                state.inflight += 1
                state.max_inflight = max(state.max_inflight, state.inflight)
                state.log.append((self.path, dict(self.headers)))
            try:
                time.sleep(0.08)           # long enough for concurrent requests to overlap
                self.route(parts.path, number)
            finally:
                with state.lock:
                    state.inflight -= 1

        def route(self, path, number):
            if path == "/shop":
                if number <= 3:
                    self._send(200, listing(number))
                else:
                    self._send(404, "<html><title>Not found</title></html>")
            elif path == "/short":
                self._send(200, listing(number) if number <= 2 else listing(number, count=0))
            elif path == "/flaky":
                with state.lock:
                    state.flaky_hits += 1
                    first_two = state.flaky_hits <= 2
                if first_two:
                    self._send(503, "busy", headers=[("Retry-After", "0")])
                else:
                    self._send(200, listing(1))
            elif path == "/always503":
                self._send(503, "busy")
            elif path == "/private":
                cookie = self.headers.get("Cookie", "")
                menu = '<div id="account-menu">me</div>' if "session=abc" in cookie else ""
                self._send(200, listing(1, extra=menu))
            elif path == "/to-offsite":
                self._send(302, "", headers=[("Location", f"http://localhost:{self.server.server_port}/echo")])
            elif path == "/echo":
                with state.lock:
                    state.offsite_cookie = self.headers.get("Cookie")
                self._send(200, listing(1))
            elif path == "/api/products":
                if number <= 2:
                    body = {"data": {"products": [
                        {"name": f"API {number}-{i}", "pricing": {"amount": number * 10 + i}} for i in range(2)]}}
                    self._send(200, json.dumps(body), content_type="application/json")
                else:
                    self._send(404, "{}", content_type="application/json")
            elif path == "/json-no-mapping":
                self._send(200, "[]", content_type="application/json")
            elif path == "/challenge":
                self._send(200, "<html><head><title>Just a moment...</title></head><body>"
                                "<div id='cf-browser-verification'></div></body></html>")
            elif path == "/forbidden":
                self._send(403, "<html><head><title>Access Denied</title></head></html>")
            elif path == "/plain403":
                self._send(403, "<html><head><title>Nope</title></head></html>")
            elif path.startswith("/seq/"):
                n = int(path.rsplit("/", 1)[1])
                link = f'<a class="next" href="/seq/{n + 1}">next</a>' if n < 3 else ""
                self._send(200, listing(n, extra=link))
            elif path == "/loop":
                self._send(200, listing(1, extra='<a class="next" href="/loop">again</a>'))
            elif path == "/broken-selector":
                self._send(200, listing(1))
            else:
                self._send(404, "missing")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state.base = f"http://127.0.0.1:{httpd.server_port}"
    yield state
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def http_config(url, *, template=None, concurrency=5, parser="auto", max_pages=5,
                interval=0.0, **overrides):
    return ExtractorConfig(
        name="shop", base_url=url, item_selector=".item",
        field_selectors=overrides.pop("field_selectors", {"title": ".title", "price": ".price"}),
        next_selector=overrides.pop("next_selector", None),
        max_pages=max_pages,
        resilience=overrides.pop("resilience", ResilienceSettings(
            max_attempts=3, retry_base_delay=0.0, page_delay_seconds=0, navigation_timeout_ms=5000)),
        mode="http_fast",
        http_fast=HttpFastSettings(
            max_concurrency=concurrency, min_interval_seconds=interval,
            page_url_template=template, parser=parser),
        **overrides,
    )


def fast(config, **kwargs):
    return FastHttpExtractor(config, sleep=lambda s: None, **kwargs)


@needs_parser
@parser_names
def test_concurrent_multi_page_extraction_in_page_order(server, parser):
    config = http_config(f"{server.base}/shop?page=1", parser=parser, concurrency=3,
                         template=f"{server.base}/shop?page={{page}}", max_pages=3)
    ex = fast(config)
    records = ex.run()
    assert records == expected_rows(1) + expected_rows(2) + expected_rows(3)
    assert 2 <= server.max_inflight <= 3                  # overlapped, but never beyond the limit
    report = ex.last_run
    assert (report.pages_scraped, report.records_kept, report.records_dropped) == (3, 6, 0)
    assert report.complete and report.warnings == []


@needs_parser
def test_concurrency_limit_of_one_never_overlaps(server):
    config = http_config(f"{server.base}/shop", concurrency=1, max_pages=3,
                         template=f"{server.base}/shop?page={{page}}")
    assert len(fast(config).run()) == 6
    assert server.max_inflight == 1


@needs_parser
def test_a_missing_page_past_the_end_stops_cleanly_without_a_failure(server):
    config = http_config(f"{server.base}/shop", concurrency=2, max_pages=6,
                         template=f"{server.base}/shop?page={{page}}")
    ex = fast(config)
    assert ex.run() == expected_rows(1) + expected_rows(2) + expected_rows(3)
    assert ex.last_run.complete and ex.last_run.failed_urls == []
    pages_asked = {p for p, _ in server.log}
    assert "/shop?page=5" not in pages_asked and "/shop?page=6" not in pages_asked   # no needless requests


@needs_parser
def test_an_empty_page_ends_the_listing(server):
    config = http_config(f"{server.base}/short", concurrency=2, max_pages=6,
                         template=f"{server.base}/short?page={{page}}")
    ex = fast(config)
    assert ex.run() == expected_rows(1) + expected_rows(2)
    assert ex.last_run.complete and ex.last_run.pages_scraped == 3


@needs_parser
def test_the_first_page_missing_is_a_failure(server):
    config = http_config(f"{server.base}/nothing", template=f"{server.base}/nothing?page={{page}}")
    ex = fast(config)
    assert ex.run() == []
    assert ex.last_run.complete is False and ex.last_run.failed_urls == [f"{server.base}/nothing?page=1"]


@needs_parser
def test_rate_limit_spaces_requests_out(server):
    config = http_config(f"{server.base}/shop", concurrency=3, max_pages=3, interval=0.15,
                         template=f"{server.base}/shop?page={{page}}")
    started = time.monotonic()
    FastHttpExtractor(config).run()          # real sleep and clock this time
    assert time.monotonic() - started >= 0.28      # two gaps of 0.15s between three request starts


def test_rate_limiter_spacing_is_deterministic():
    waits = []
    limiter = RateLimiter(1.0, sleep=waits.append, clock=lambda: 50.0)
    for _ in range(3):
        limiter.acquire()
    assert waits == [1.0, 2.0]
    RateLimiter(0, sleep=waits.append).acquire()
    assert waits == [1.0, 2.0]


@needs_parser
def test_server_errors_are_retried_with_backoff(server):
    sleeps = []
    ex = FastHttpExtractor(http_config(f"{server.base}/flaky"), sleep=sleeps.append)
    assert ex.run() == expected_rows(1)
    assert server.flaky_hits == 3 and ex.last_run.complete
    assert sleeps == [0.0, 0.0]          # the server said Retry-After: 0


@needs_parser
def test_exponential_backoff_between_attempts():
    sleeps = []
    calls = []

    def transport(url, headers, timeout, proxy):
        calls.append(url)
        raise TransportError("connection refused")

    config = http_config("http://down.test/", resilience=ResilienceSettings(
        max_attempts=4, retry_base_delay=2.0, page_delay_seconds=0))
    ex = FastHttpExtractor(config, sleep=sleeps.append, transport=transport)
    assert ex.run() == []
    assert len(calls) == 4 and sleeps == [2.0, 4.0, 8.0]
    assert ex.last_run.failed_urls == ["http://down.test/"] and not ex.last_run.complete


@needs_parser
def test_a_page_that_keeps_failing_is_skipped_in_skip_mode_and_raises_in_abort_mode(server):
    ex = fast(http_config(f"{server.base}/always503"))
    assert ex.run() == [] and ex.last_run.failed_urls == [f"{server.base}/always503"]

    config = http_config(f"{server.base}/always503", resilience=ResilienceSettings(
        max_attempts=2, retry_base_delay=0, page_delay_seconds=0, on_page_failure="abort"))
    with pytest.raises(ExtractionError) as info:
        fast(config).run()
    assert info.value.partial_records == [] and "could not load" in str(info.value)


@needs_parser
def test_abort_mode_keeps_pages_scraped_before_the_failure(server):
    config = http_config(f"{server.base}/shop", concurrency=1, max_pages=5,
                         template=f"{server.base}/short?page={{page}}",
                         resilience=ResilienceSettings(max_attempts=1, retry_base_delay=0,
                                                       page_delay_seconds=0, on_page_failure="abort"))
    config.http_fast.page_url_template = f"{server.base}/shop?page={{page}}"
    transport_calls = {"n": 0}

    from src.fast_http import default_transport

    def flaky_transport(url, headers, timeout, proxy):
        transport_calls["n"] += 1
        if url.endswith("page=2"):
            raise TransportError("reset")
        return default_transport(url, headers, timeout, proxy)

    with pytest.raises(ExtractionError) as info:
        FastHttpExtractor(config, sleep=lambda s: None, transport=flaky_transport).run()
    assert info.value.partial_records == expected_rows(1)


@needs_parser
@parser_names
def test_sequential_pagination_follows_the_next_link(server, parser):
    config = http_config(f"{server.base}/seq/1", next_selector=".next", parser=parser)
    ex = fast(config)
    assert ex.run() == expected_rows(1) + expected_rows(2) + expected_rows(3)
    assert ex.last_run.pages_scraped == 3 and ex.last_run.complete


@needs_parser
def test_a_next_link_loop_is_stopped(server):
    ex = fast(http_config(f"{server.base}/loop", next_selector=".next"))
    assert len(ex.run()) == 2 and ex.last_run.pages_scraped == 1


@needs_parser
def test_http_fast_output_matches_browser_mode_exactly(server, monkeypatch):
    http_records = fast(http_config(f"{server.base}/shop", concurrency=2, max_pages=2,
                                    template=f"{server.base}/shop?page={{page}}")).run()

    pages = [FakePage(items=[
        FakeItem({".title": f"Item {n}-{i}", ".price": f"${n}{i}.00"}) for i in range(2)],
        elements={".next": f"/shop?page={n + 1}"} if n < 2 else {}) for n in (1, 2)]
    ex, _ = build_browser_extractor(monkeypatch, lambda kw: FakeContext(pages))
    browser_records = ex.run()

    assert http_records == browser_records
    assert all(list(r) == ["title", "price"] and all(isinstance(v, str) for v in r.values())
               for r in http_records)


@needs_parser
def test_fields_use_fallback_selector_chains_like_browser_mode(server):
    config = http_config(f"{server.base}/shop?page=1",
                         field_selectors={"title": ".title", "price": [".price-v2", ".price"]})
    ex = fast(config)
    assert ex.run() == expected_rows(1)
    [warning] = ex.last_run.warnings
    assert warning["code"] == "selector_fallback_used" and warning["count"] == 2


def test_json_endpoint_uses_xhr_capture_paths(server):
    xhr = XHRSettings(url_pattern="/api/products", items_path="data.products",
                      field_map={"title": "name", "price": "pricing.amount"})
    config = http_config(f"{server.base}/api/products", concurrency=2, max_pages=4, xhr_capture=xhr,
                         template=f"{server.base}/api/products?page={{page}}")
    ex = fast(config)
    assert ex.run() == [
        {"title": "API 1-0", "price": "10"}, {"title": "API 1-1", "price": "11"},
        {"title": "API 2-0", "price": "20"}, {"title": "API 2-1", "price": "21"},
    ]
    assert ex.last_run.complete


def test_a_json_response_without_a_mapping_is_a_failure_not_a_crash(server):
    ex = fast(http_config(f"{server.base}/json-no-mapping"))
    assert ex.run() == [] and not ex.last_run.complete


@needs_parser
def test_a_challenge_page_is_recorded_as_blocked_and_never_retried(server):
    config = http_config(f"{server.base}/challenge")
    config.healing.detect_blocks = True
    ex = fast(config)
    assert ex.run() == []
    report = ex.last_run
    assert report.blocked_urls == [f"{server.base}/challenge"] and report.complete is False
    assert [w["code"] for w in report.warnings] == ["block_detected"]
    assert sum(1 for path, _ in server.log if path == "/challenge") == 1


@needs_parser
def test_a_403_access_denied_page_is_recorded_as_blocked(server):
    config = http_config(f"{server.base}/forbidden")
    config.healing.detect_blocks = True
    ex = fast(config)
    assert ex.run() == [] and ex.last_run.blocked_urls == [f"{server.base}/forbidden"]


@needs_parser
def test_a_plain_403_is_an_ordinary_failure(server):
    config = http_config(f"{server.base}/plain403")
    config.healing.detect_blocks = True
    ex = fast(config)
    ex.run()
    assert ex.last_run.failed_urls == [f"{server.base}/plain403"] and ex.last_run.blocked_urls == []


@needs_parser
def test_block_detection_is_off_unless_configured(server):
    ex = fast(http_config(f"{server.base}/challenge"))
    assert ex.run() == [] and ex.last_run.blocked_urls == [] and ex.last_run.complete


@needs_parser
def test_a_bad_selector_fails_the_page_not_the_whole_run(server):
    config = http_config(f"{server.base}/broken-selector",
                         field_selectors={"title": "###", "price": ".price"})
    ex = fast(config)
    assert ex.run() == []
    assert not ex.last_run.complete


# ----- hybrid authorized-session hand-off ---------------------------------

def write_state(path, cookies):
    path.write_text(json.dumps({"cookies": cookies, "origins": []}))
    return str(path)


def session_cookie(**overrides):
    cookie = {"name": "session", "value": "abc", "domain": "127.0.0.1", "path": "/",
              "expires": -1, "httpOnly": True, "secure": False, "sameSite": "Lax"}
    cookie.update(overrides)
    return cookie


@needs_parser
def test_cookies_from_storage_state_authorize_http_requests(server, tmp_path):
    state = write_state(tmp_path / "state.json", [session_cookie()])
    config = http_config(f"{server.base}/private",
                         session=SessionSettings(state, logged_in_selector="#account-menu"))
    ex = fast(config)
    assert ex.run() == expected_rows(1)
    sent = [h for p, h in server.log if p == "/private"][0]
    assert sent["Cookie"] == "session=abc"
    assert "PythonDataExtraction" in sent["User-Agent"]


@needs_parser
def test_http_session_expiry_is_detected_and_holds_back_removals(server, tmp_path):
    state = write_state(tmp_path / "state.json", [session_cookie(value="stale")])
    config = http_config(f"{server.base}/private",
                         session=SessionSettings(state, logged_in_selector="#account-menu"))
    ex = fast(config)
    assert ex.run() == []
    report = ex.last_run
    assert report.complete is False and report.failed_urls == [f"{server.base}/private"]
    [warning] = report.warnings
    assert warning["code"] == "session_expired"


@needs_parser
def test_an_expired_http_session_aborts_in_abort_mode(server, tmp_path):
    state = write_state(tmp_path / "state.json", [])
    config = http_config(f"{server.base}/private",
                         session=SessionSettings(state, logged_in_selector="#account-menu"),
                         resilience=ResilienceSettings(max_attempts=1, retry_base_delay=0,
                                                       page_delay_seconds=0, on_page_failure="abort"))
    with pytest.raises(ExtractionError) as info:
        fast(config).run()
    assert isinstance(info.value.__cause__, SessionExpiredError)


@needs_parser
def test_cookies_are_not_forwarded_to_another_host_on_redirect(server, tmp_path):
    state = write_state(tmp_path / "state.json", [session_cookie()])
    config = http_config(f"{server.base}/to-offsite", session=SessionSettings(state))
    ex = fast(config)
    assert ex.run() == expected_rows(1)
    first = [h for p, h in server.log if p == "/to-offsite"][0]
    assert first["Cookie"] == "session=abc"
    assert server.offsite_cookie is None          # the other host never saw it


def test_cookie_header_matching_rules():
    now = 2_000_000_000
    cookies = [
        {"name": "a", "value": "1", "domain": ".example.com", "path": "/"},
        {"name": "host", "value": "2", "domain": "www.example.com", "path": "/"},
        {"name": "deep", "value": "3", "domain": ".example.com", "path": "/shop"},
        {"name": "sec", "value": "4", "domain": ".example.com", "path": "/", "secure": True},
        {"name": "old", "value": "5", "domain": ".example.com", "path": "/", "expires": now - 10},
        {"name": "live", "value": "6", "domain": ".example.com", "path": "/", "expires": now + 10},
        {"name": "other", "value": "7", "domain": ".other.com", "path": "/"},
    ]
    assert cookie_header_for("http://www.example.com/shop/x", cookies, now) == "deep=3; a=1; host=2; live=6"
    assert cookie_header_for("https://www.example.com/", cookies, now) == "a=1; host=2; sec=4; live=6"
    assert cookie_header_for("http://example.com/", cookies, now) == "a=1; live=6"      # host-only cookie excluded
    assert cookie_header_for("http://notexample.com/", cookies, now) is None
    assert cookie_header_for("http://www.example.com/shopping", cookies, now) == "a=1; host=2; live=6"


def test_storage_state_loading(tmp_path, caplog):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"cookies": [{"name": "a", "value": "1", "domain": "x"}, {"junk": 1}, 5]}))
    assert load_storage_state_cookies(str(path)) == [{"name": "a", "value": "1", "domain": "x"}]
    assert load_storage_state_cookies(str(tmp_path / "absent.json")) == []
    assert "does not exist" in caplog.text
    path.write_text("not json")
    with pytest.raises(ValueError):
        load_storage_state_cookies(str(path))


# ----- proxies in http_fast, using an injected transport -------------------

def html_transport(calls, fail_hosts=()):
    def transport(url, headers, timeout, proxy):
        calls.append(proxy)
        if proxy and any(h in proxy for h in fail_hosts):
            raise TransportError(f"cannot reach {proxy}")
        return HttpResponse(url, 200, {"content-type": "text/html"}, listing(1).encode())
    return transport


@needs_parser
def test_http_proxies_rotate_bench_and_never_leak_passwords(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("PX_PASS", "hunter2password")
    calls = []
    config = http_config("http://shop.test/", proxies=(
        "http://u:${PX_PASS}@p1.test:8080", "http://u:${PX_PASS}@p2.test:8080"),
        resilience=ResilienceSettings(max_attempts=5, retry_base_delay=0, page_delay_seconds=0))
    ex = FastHttpExtractor(config, sleep=lambda s: None, transport=html_transport(calls, ["p1.test"]))
    assert ex.run() == expected_rows(1)
    assert "p1.test" in calls[0] and "p2.test" in calls[1]       # the retry used the next proxy
    assert "hunter2password" not in caplog.text


@needs_parser
def test_http_mode_rejects_socks_proxies_and_missing_variables(monkeypatch):
    monkeypatch.delenv("PX_GONE", raising=False)
    with pytest.raises(ProxyConfigError, match="http and https"):
        fast(http_config("http://shop.test/", proxies=("socks5://p.test:1080",))).run()
    with pytest.raises(ProxyConfigError, match="PX_GONE"):
        fast(http_config("http://shop.test/", proxies=("${PX_GONE}",))).run()


# ----- DynamicExtractor hand-off -------------------------------------------

@needs_parser
def test_dynamic_extractor_delegates_http_fast_mode_without_starting_a_browser(server, monkeypatch):
    def forbidden():
        raise AssertionError("a browser must not start in http_fast mode")

    monkeypatch.setattr(extractor_module, "sync_playwright", forbidden)
    ex = DynamicExtractor(http_config(f"{server.base}/shop?page=1"), sleep=lambda s: None)
    assert ex.run() == expected_rows(1)
    assert ex.last_run is not None and ex.last_run.pages_scraped == 1 and ex.last_run.complete


def test_missing_parser_gives_a_clear_install_hint(monkeypatch):
    import builtins

    import src.fast_http as fast_http
    real_import = builtins.__import__

    def no_parsers(name, *args, **kwargs):
        if name.split(".")[0] in ("bs4", "selectolax"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_parsers)
    with pytest.raises(fast_http.ParserUnavailableError, match="beautifulsoup4"):
        fast_http.load_html_parser("auto")
    # an HTML page cannot be read without a parser, and the run says why instead of failing quietly
    ex = fast(http_config("http://shop.test/"), transport=html_transport([]))
    with pytest.raises(fast_http.ParserUnavailableError):
        ex.run()