"""
Real-browser tests for resource blocking. They use a tiny web server
started on your own computer, so they need NO internet and never touch
anyone else's website.

Run them with:   pytest -v -m integration
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.browser import DEFAULT_USER_AGENT, create_context
from src.extractor import ResilienceSettings

# smallest valid PNG (1x1 pixel)
TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)

PAGE = b"""<html><body>
<h1 id="static">hello</h1>
<img src="/pic.png">
<script>document.body.insertAdjacentHTML('beforeend','<p id="js-made">made by javascript</p>');</script>
</body></html>"""


@pytest.fixture
def local_site():
    seen = []  # (path, user_agent) for every request the server receives

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("User-Agent")))
            if self.path == "/pic.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(TINY_PNG)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(PAGE)

        def log_message(self, *args):
            pass  # keep test output quiet

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", seen
    server.shutdown()


def load_page(url, settings):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context, blocker = create_context(browser, settings)
            page = context.new_page()
            page.goto(url, wait_until="networkidle")
            has_js_content = page.query_selector("#js-made") is not None
        finally:
            browser.close()
    return has_js_content, blocker


@pytest.mark.integration
def test_blocking_skips_images_but_javascript_still_runs(local_site):
    url, seen = local_site
    has_js, blocker = load_page(url, ResilienceSettings(block_resources=True))

    requested = [path for path, _ in seen]
    assert "/pic.png" not in requested      # image never downloaded
    assert has_js is True                   # JS-made content still appeared
    assert blocker.blocked_count >= 1


@pytest.mark.integration
def test_without_blocking_the_image_is_downloaded(local_site):
    url, seen = local_site
    load_page(url, ResilienceSettings(block_resources=False))
    assert "/pic.png" in [path for path, _ in seen]


@pytest.mark.integration
def test_server_sees_our_honest_user_agent(local_site):
    url, seen = local_site
    load_page(url, ResilienceSettings())
    page_request_agents = [ua for path, ua in seen if path == "/"]
    assert page_request_agents and page_request_agents[0] == DEFAULT_USER_AGENT