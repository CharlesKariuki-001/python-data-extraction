"""
Tests for DynamicExtractor.run() using a FAKE browser, so they are fast
and need no internet. The fake site is a dict: url -> what that page
contains, and how many times loading it should fail first.
"""
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as PlaywrightError

from src.browser import DEFAULT_USER_AGENT
from src.extractor import (
    DynamicExtractor,
    ExtractionError,
    ExtractorConfig,
    ResilienceSettings,
)

BASE = "https://shop.test/"


class FakeEl:
    def __init__(self, text=None, href=None):
        self.text, self.href = text, href

    def inner_text(self):
        return self.text

    def get_attribute(self, name):
        return self.href


class FakeItem:
    def __init__(self, values):
        self.values = values

    def query_selector(self, selector):
        value = self.values.get(selector)
        return None if value is None else FakeEl(text=value)


class FakePage:
    def __init__(self, site):
        self.site = site
        self.current = None
        self.goto_calls = []
        self.close_calls = 0

    def goto(self, url, **kwargs):
        self.goto_calls.append(url)
        spec = self.site[url]
        if spec.get("fail", 0) > 0:
            spec["fail"] -= 1
            raise PlaywrightError("net::ERR_CONNECTION_RESET")
        self.current = spec

    def wait_for_selector(self, selector):
        pass

    def close(self):
        self.close_calls += 1

    def query_selector_all(self, selector):
        return [FakeItem(v) for v in self.current["items"]]

    def query_selector(self, selector):
        nxt = self.current.get("next")
        return FakeEl(href=nxt) if nxt else None


def make_site(**overrides):
    """A 3-page site. overrides: page name -> dict of changes, e.g. p2={"fail": 2}."""
    site = {
        BASE + "p1": {"items": [{".t": "A1"}, {".t": "A2"}], "next": "/p2"},
        BASE + "p2": {"items": [{".t": "B1"}], "next": "/p3"},
        BASE + "p3": {"items": [{".t": "C1"}], "next": None},
    }
    for name, changes in overrides.items():
        site[BASE + name].update(changes)
    return site


def run_site(site, **resilience):
    sleeps = []
    page = FakePage(site)
    browser = MagicMock()
    browser.new_context.return_value.new_page.return_value = page
    playwright = MagicMock()
    playwright.chromium.launch.return_value = browser
    manager = MagicMock()
    manager.__enter__.return_value = playwright

    settings = ResilienceSettings(**{"page_delay_seconds": 0, **resilience})
    config = ExtractorConfig(
        name="t", base_url=BASE + "p1", item_selector=".item",
        field_selectors={"t": ".t"}, next_selector="a.next",
        max_pages=10, resilience=settings,
    )
    extractor = DynamicExtractor(config, sleep=sleeps.append)

    records, error = None, None
    with patch("src.extractor.sync_playwright", return_value=manager):
        try:
            records = extractor.run()
        except ExtractionError as exc:
            error = exc
    return SimpleNamespace(extractor=extractor, page=page, browser=browser,
                           context=browser.new_context.return_value,
                           sleeps=sleeps, records=records, error=error)


def texts(records):
    return [r["t"] for r in records]


# ---------- the happy path ----------

def test_scrapes_every_page_and_follows_next_links():
    r = run_site(make_site())
    assert texts(r.records) == ["A1", "A2", "B1", "C1"]
    assert r.page.goto_calls == [BASE + "p1", BASE + "p2", BASE + "p3"]
    assert r.extractor.last_run.pages_scraped == 3
    assert r.extractor.last_run.complete is True


def test_browser_context_is_built_from_settings():
    r = run_site(make_site())
    r.browser.new_context.assert_called_once_with(user_agent=DEFAULT_USER_AGENT)
    r.browser.close.assert_called_once()


# ---------- retries ----------

def test_transient_failure_is_retried_and_recovered():
    r = run_site(make_site(p2={"fail": 2}), max_attempts=3)
    assert texts(r.records) == ["A1", "A2", "B1", "C1"]
    assert r.page.goto_calls.count(BASE + "p2") == 3     # 2 failures + 1 success
    # every attempt gets its own fresh tab, and every tab gets closed:
    # p1 (1) + p2 (3 attempts) + p3 (1) = 5 tabs
    assert r.context.new_page.call_count == 5
    assert r.page.close_calls == 5
    assert r.extractor.last_run.complete is True
    # two retry waits: ~1s then ~2s (plus up to 25% jitter)
    assert len(r.sleeps) == 2
    assert 1.0 <= r.sleeps[0] <= 1.25
    assert 2.0 <= r.sleeps[1] <= 2.5


# ---------- giving up: skip mode ----------

def test_skip_mode_keeps_partial_results_and_reports_failure():
    r = run_site(make_site(p2={"fail": 99}), max_attempts=2, on_page_failure="skip")
    assert r.error is None
    assert texts(r.records) == ["A1", "A2"]               # page 1 survived
    report = r.extractor.last_run
    assert report.failed_urls == [BASE + "p2"]
    assert report.complete is False
    assert BASE + "p3" not in r.page.goto_calls           # stopped, did not guess
    r.browser.close.assert_called_once()


def test_failure_is_logged_with_the_url(caplog):
    with caplog.at_level(logging.ERROR):
        run_site(make_site(p2={"fail": 99}), max_attempts=2)
    assert any(BASE + "p2" in m for m in caplog.messages)


# ---------- giving up: abort mode ----------

def test_abort_mode_raises_with_partial_results():
    r = run_site(make_site(p2={"fail": 99}), max_attempts=2, on_page_failure="abort")
    assert r.records is None
    assert r.error is not None
    assert texts(r.error.partial_records) == ["A1", "A2"]
    assert r.error.report.failed_urls == [BASE + "p2"]
    r.browser.close.assert_called_once()                   # cleaned up even on abort


# ---------- polite delay ----------

def test_pauses_between_pages_but_not_after_the_last():
    r = run_site(make_site(), page_delay_seconds=2.0)
    assert r.sleeps == [2.0, 2.0]                          # 3 pages = 2 gaps


def test_zero_delay_means_no_pauses():
    r = run_site(make_site(), page_delay_seconds=0)
    assert r.sleeps == []


# ---------- data quality and safety ----------

def test_incomplete_records_are_dropped_and_counted():
    site = make_site(p1={"items": [{".t": "A1"}, {".t": None}, {".t": "A3"}]})
    r = run_site(site)
    assert texts(r.records) == ["A1", "A3", "B1", "C1"]
    assert r.extractor.last_run.records_kept == 4
    assert r.extractor.last_run.records_dropped == 1


def test_next_link_pointing_back_does_not_loop_or_duplicate():
    r = run_site(make_site(p1={"next": "/p1"}))
    assert texts(r.records) == ["A1", "A2"]
    assert r.page.goto_calls == [BASE + "p1"]


def test_max_pages_limit_is_respected():
    site = make_site()
    sleeps, page = [], FakePage(site)
    browser = MagicMock()
    browser.new_context.return_value.new_page.return_value = page
    playwright = MagicMock()
    playwright.chromium.launch.return_value = browser
    manager = MagicMock()
    manager.__enter__.return_value = playwright
    config = ExtractorConfig(
        name="t", base_url=BASE + "p1", item_selector=".item",
        field_selectors={"t": ".t"}, next_selector="a.next", max_pages=2,
        resilience=ResilienceSettings(page_delay_seconds=0),
    )
    with patch("src.extractor.sync_playwright", return_value=manager):
        records = DynamicExtractor(config, sleep=sleeps.append).run()
    assert texts(records) == ["A1", "A2", "B1"]