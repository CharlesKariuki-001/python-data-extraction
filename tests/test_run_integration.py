"""
End-to-end tests with a REAL browser against a tiny shop website that runs
on your own computer (no internet needed). The server can be told to drop
connections on purpose, which is how we test the retry logic for real.

Run them with:   pytest -v -m integration
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.extractor import (
    DynamicExtractor,
    ExtractionError,
    ExtractorConfig,
    ResilienceSettings,
)

TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)

PAGES = {
    "/p1": (["A1", "A2"], "/p2"),
    "/p2": (["B1"], "/p3"),
    "/p3": (["C1"], None),
}


def render(items, next_href):
    boxes = "".join(f'<div class="item"><span class="t">{t}</span></div>' for t in items)
    nxt = f'<a class="next" href="{next_href}">next</a>' if next_href else ""
    return f'<html><body>{boxes}<img src="/pic.png">{nxt}</body></html>'.encode()


@pytest.fixture
def shop():
    hits = {}                 # path -> how many times the server was asked
    drop_budget = {}          # path -> how many requests to drop on purpose

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits[self.path] = hits.get(self.path, 0) + 1
            if drop_budget.get(self.path, 0) > 0:
                drop_budget[self.path] -= 1
                return                          # hang up without answering
            if self.path == "/pic.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(TINY_PNG)
            elif self.path in PAGES:
                items, nxt = PAGES[self.path]
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(render(items, nxt))
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits, drop_budget
    server.shutdown()


def make_extractor(base, **resilience):
    settings = ResilienceSettings(**{
        "retry_base_delay": 0.01,      # keep the test fast
        "page_delay_seconds": 0,
        "navigation_timeout_ms": 5000,
        **resilience,
    })
    config = ExtractorConfig(
        name="shop", base_url=base + "/p1", item_selector=".item",
        field_selectors={"t": ".t"}, next_selector="a.next",
        wait_selector=".item", resilience=settings,
    )
    return DynamicExtractor(config)


def texts(records):
    return [r["t"] for r in records]


@pytest.mark.integration
def test_full_run_with_real_browser_blocks_images(shop):
    base, hits, _ = shop
    extractor = make_extractor(base)
    records = extractor.run()

    assert texts(records) == ["A1", "A2", "B1", "C1"]
    assert "/pic.png" not in hits                      # images never downloaded
    assert extractor.last_run.blocked_requests >= 3    # one per page
    assert extractor.last_run.complete is True


@pytest.mark.integration
def test_dropped_connection_is_retried_and_recovered(shop):
    base, hits, drop_budget = shop
    drop_budget["/p2"] = 1                             # fail once, then work
    extractor = make_extractor(base, max_attempts=3)
    records = extractor.run()

    assert texts(records) == ["A1", "A2", "B1", "C1"]  # nothing lost
    assert hits["/p2"] == 2                            # failed once, retried once
    assert extractor.last_run.complete is True


@pytest.mark.integration
def test_page_that_never_loads_is_skipped_with_partial_results(shop):
    base, hits, drop_budget = shop
    drop_budget["/p2"] = 99
    extractor = make_extractor(base, max_attempts=2, on_page_failure="skip")
    records = extractor.run()

    assert texts(records) == ["A1", "A2"]
    assert extractor.last_run.failed_urls == [base + "/p2"]
    assert extractor.last_run.complete is False
    assert hits["/p2"] == 2                            # tried exactly max_attempts times


@pytest.mark.integration
def test_page_that_never_loads_aborts_when_configured(shop):
    base, _, drop_budget = shop
    drop_budget["/p2"] = 99
    extractor = make_extractor(base, max_attempts=2, on_page_failure="abort")
    with pytest.raises(ExtractionError) as info:
        extractor.run()
    assert texts(info.value.partial_records) == ["A1", "A2"]