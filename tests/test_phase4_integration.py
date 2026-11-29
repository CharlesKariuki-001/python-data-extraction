"""
End-to-end tests for Phase 4 (export files + alerts): the REAL command-line
tool, a REAL browser, a shop running on your own computer that changes
between runs, and a fake chat server (also on your computer) that can be
told to fail. No internet and no real webhook are needed.

Run them with:   pytest -v -m integration
"""
import csv
import hmac
import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from openpyxl import load_workbook

from src.main import EXIT_ALERT_ERROR, EXIT_OK, EXIT_PARTIAL, main
from src.notifier import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign

HOOK_ENV = "SHOP_ALERT_WEBHOOK"
URL_TOKEN = "SECRET-TOKEN-123"
EVIL_NAME = "<!channel> @everyone [free](http://evil.test)"
FORMULA_NAME = '=HYPERLINK("http://evil.test","Click for a prize")'


def page_html(items, next_href=None):
    boxes = "".join(
        f'<div class="p"><span class="n">{html.escape(name)}</span>'
        f'<span class="pr">{price}</span></div>' for name, price in items)
    nxt = f'<a class="next" href="{next_href}">next</a>' if next_href else ""
    return (f'<!doctype html><html><head><meta charset="utf-8"></head>'
            f'<body>{boxes}{nxt}</body></html>').encode("utf-8")


class Shop:
    """A fake shop. Replace .pages between runs; make a page fail with .drop."""

    def __init__(self):
        self.pages = {}
        self.drop = {}
        self.base = ""

    def show(self, items, path="/p1", next_href=None):
        self.pages[path] = page_html(items, next_href)


@pytest.fixture
def shop():
    fake = Shop()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if fake.drop.get(self.path, 0) > 0:
                fake.drop[self.path] -= 1
                return                                      # hang up without answering
            body = fake.pages.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    fake.base = f"http://127.0.0.1:{server.server_port}"
    yield fake
    server.shutdown()
    server.server_close()


def write_config(tmp_path, shop, fmt="slack", extra_alerts="", formats="[csv, json, xlsx]"):
    path = tmp_path / "shop.yaml"
    path.write_text(f"""
name: e2e-shop
base_url: "{shop.base}/p1"
item_selector: ".p"
field_selectors:
  name: ".n"
  price: ".pr"
next_selector: "a.next"
resilience:
  page_delay_seconds: 0
  retry_base_delay: 0.01
  navigation_timeout_ms: 5000
  max_attempts: 2
tracking:
  key_fields: [name]
  price_fields: [price]
  database: {tmp_path / "notebook.db"}
export:
  directory: {tmp_path / "exports"}
  formats: {formats}
alerts:
  format: {fmt}
  url_env: {HOOK_ENV}
  max_attempts: 1
{extra_alerts}""")
    return str(path)


def run(config, tmp_path):
    return main(["--config", config, "--output", str(tmp_path / "out.json")])


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


@pytest.mark.integration
def test_exports_and_alerts_through_a_whole_story(shop, webhook, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    config = write_config(tmp_path, shop)
    exports = tmp_path / "exports"

    # Run 1: the starting point. Silent: nothing to announce, nothing sent.
    shop.show([("Blue Kettle", "$100.00"), ("Red Mug", "$12.00"), ("Desk Lamp", "$30.00"),
               (EVIL_NAME, "$5.00"), (FORMULA_NAME, "$7.00")])
    assert run(config, tmp_path) == EXIT_OK
    assert webhook.requests == []
    assert sorted(p.name for p in exports.iterdir()) == [
        "e2e-shop.xlsx", "e2e-shop_changes.csv", "e2e-shop_changes.json",
        "e2e-shop_items.csv", "e2e-shop_items.json"]

    # Run 2: a price drop, the hostile item changes, Desk Lamp vanishes, a new item with accents
    # appears. The chat server is DOWN (500), so the alert cannot be delivered.
    shop.show([("Blue Kettle", "$84.00"), ("Red Mug", "$12.00"), (EVIL_NAME, "$4.00"),
               (FORMULA_NAME, "$7.00"), ("Café Crème", "$9.00")])
    webhook.script = [500]
    capsys.readouterr()
    assert run(config, tmp_path) == EXIT_ALERT_ERROR
    captured = capsys.readouterr()
    assert "could not be delivered" in captured.err and URL_TOKEN not in captured.out + captured.err

    # The run itself was NOT lost: scraped JSON, exports and the notebook are all there.
    assert len(json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))) == 5
    items = read_csv(exports / "e2e-shop_items.csv")
    names = [row["name"] for row in items]
    assert "Café Crème" in names                                    # accents survive the CSV
    assert "'" + FORMULA_NAME in names                              # formula neutralised in the CSV
    assert not any(n.startswith("=") for n in names)
    workbook = load_workbook(exports / "e2e-shop.xlsx")
    assert workbook.sheetnames == ["Summary", "Items", "New", "Changed", "Removed", "Returned"]
    cell = next(c for row in workbook["Items"].iter_rows() for c in row if c.value == FORMULA_NAME)
    assert cell.data_type == "s"                                    # stored as text, never a formula
    changed = {(r[0].value, r[1].value): r[4].value for r in workbook["Changed"].iter_rows(min_row=2)}
    assert changed[("Blue Kettle", "price")] == -16.0
    assert [r[0].value for r in workbook["Removed"].iter_rows(min_row=2)] == ["Desk Lamp"]
    items_json = json.loads((exports / "e2e-shop_items.json").read_text(encoding="utf-8"))
    assert "Café Crème" in json.dumps(items_json, ensure_ascii=False)
    waiting = list((tmp_path / "outbox").glob("*.json"))
    assert len(waiting) == 1 and URL_TOKEN not in waiting[0].read_text(encoding="utf-8")

    # Run 3: the shop did not change, the chat server is back. The missed alert is delivered.
    webhook.requests.clear()
    capsys.readouterr()
    assert run(config, tmp_path) == EXIT_OK
    out = capsys.readouterr().out
    assert "Re-sent 1 earlier alert(s)" in out and URL_TOKEN not in out
    assert len(webhook.requests) == 1
    message = json.dumps(webhook.bodies()[0], ensure_ascii=False)
    assert "e2e-shop: changes detected" in message
    assert "Blue Kettle: price $100.00 → $84.00 (-16.0%)" in message
    assert "<!channel>" not in message and "&lt;!channel&gt;" in message   # cannot ping anyone
    assert list((tmp_path / "outbox").glob("*.json")) == []


@pytest.mark.integration
def test_a_page_that_cannot_be_loaded_raises_a_problem_alert(shop, webhook, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    config = write_config(tmp_path, shop, formats="[csv]")
    shop.show([("A", "$1.00"), ("B", "$2.00")], "/p1", next_href="/p2")
    shop.show([("C", "$3.00"), ("D", "$4.00")], "/p2")
    assert run(config, tmp_path) == EXIT_OK
    assert webhook.requests == []

    shop.drop["/p2"] = 99                                           # page 2 now hangs up every time
    assert run(config, tmp_path) == EXIT_PARTIAL                    # a partial run keeps its own code
    assert len(webhook.requests) == 1
    message = json.dumps(webhook.bodies()[0], ensure_ascii=False)
    assert "needs attention" in message and "could not be loaded" in message
    assert "Removed" not in message                                 # C and D were NOT reported as gone


@pytest.mark.integration
def test_a_signed_generic_alert_end_to_end(shop, webhook, tmp_path, monkeypatch):
    secret = "a-long-shared-secret-123"
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    monkeypatch.setenv("SHOP_ALERT_SECRET", secret)
    config = write_config(tmp_path, shop, fmt="generic", extra_alerts="  secret_env: SHOP_ALERT_SECRET\n",
                          formats="[json]")
    shop.show([("Blue Kettle", "$100.00")])
    assert run(config, tmp_path) == EXIT_OK
    shop.show([("Blue Kettle", "$70.00")])
    assert run(config, tmp_path) == EXIT_OK

    headers, body = webhook.requests[0]["headers"], webhook.requests[0]["body"]
    assert hmac.compare_digest(headers[SIGNATURE_HEADER], sign(secret, headers[TIMESTAMP_HEADER], body))
    payload = json.loads(body)
    assert payload["event"] == "monitor.run" and payload["kind"] == "changes"
    assert payload["items"]["changed"][0]["changes"][0]["percent"] == -30.0