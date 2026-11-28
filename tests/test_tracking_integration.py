"""
End-to-end tests for change tracking: the REAL command-line tool, a REAL
browser, and a tiny shop website running on your own computer whose
contents we change between runs (like a real shop changing over a week).
No internet needed.

Run them with:   pytest -v -m integration
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.main import EXIT_OK, EXIT_PARTIAL, EXIT_SUSPICIOUS, main
from src.store import Store


def render(items, next_href):
    boxes = ""
    for name, price, stock in items:
        badge = f'<span class="s">{stock}</span>' if stock else ""
        boxes += (f'<div class="p"><span class="n">{name}</span>'
                  f'<span class="pr">{price}</span>{badge}</div>')
    nxt = f'<a class="next" href="{next_href}">next</a>' if next_href else ""
    return f"<html><body>{boxes}{nxt}</body></html>".encode()


class Site:
    """A fake shop. Change .pages between runs; make pages fail with .drop."""

    def __init__(self):
        self.pages = {"/p1": {"items": [], "next": None}}
        self.drop = {}
        self.base = ""


@pytest.fixture
def site():
    shop = Site()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if shop.drop.get(self.path, 0) > 0:
                shop.drop[self.path] -= 1
                return                                   # hang up without answering
            page = shop.pages.get(self.path)
            if page is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(render(page["items"], page["next"]))

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    shop.base = f"http://127.0.0.1:{server.server_port}"
    yield shop
    server.shutdown()


def write_config(tmp_path, site, max_attempts=2):
    db = tmp_path / "notebook.db"
    path = tmp_path / "shop.yaml"
    path.write_text(f"""
name: e2e-shop
base_url: "{site.base}/p1"
item_selector: ".p"
field_selectors:
  name: ".n"
  price: ".pr"
  stock: ".s"
next_selector: "a.next"
required_fields: [name, price]
resilience:
  page_delay_seconds: 0
  retry_base_delay: 0.01
  navigation_timeout_ms: 5000
  max_attempts: {max_attempts}
tracking:
  key_fields: [name]
  price_fields: [price]
  min_price_change_percent: 1
  database: {db}
""")
    return str(path), db


def run(config, tmp_path):
    code = main(["--config", config, "--output", str(tmp_path / "out.json"),
                 "--changes-output", str(tmp_path / "changes.json")])
    changes = json.loads((tmp_path / "changes.json").read_text()) \
        if (tmp_path / "changes.json").exists() else None
    return code, changes


def active_names(db):
    with Store(db) as store:
        return sorted(i.data["name"] for i in store.get_items("e2e-shop").values())


def many(n):
    return [(f"Item {i}", f"${10 + i}.00", "In stock") for i in range(n)]


@pytest.mark.integration
def test_a_shop_changing_over_three_runs(site, tmp_path, capsys):
    config, db = write_config(tmp_path, site)

    # Run 1: the starting point. Red Mug has no stock badge (an optional field).
    site.pages["/p1"]["items"] = [
        ("Blue Kettle", "$100.00", "In stock"),
        ("Red Mug", "$12.00", None),
        ("Desk Lamp", "$30.00", "Low"),
    ]
    code, changes = run(config, tmp_path)
    assert code == EXIT_OK
    assert changes["baseline"] is True
    assert active_names(db) == ["Blue Kettle", "Desk Lamp", "Red Mug"]   # Red Mug was kept

    # Run 2: a price drop, a badge appears, one item gone, one item new.
    site.pages["/p1"]["items"] = [
        ("Blue Kettle", "$84.00", "In stock"),
        ("Red Mug", "$12.00", "Low"),
        ("Wall Clock", "$20.00", None),
    ]
    capsys.readouterr()
    code, changes = run(config, tmp_path)
    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert changes["counts"] == {"new": 1, "changed": 2, "removed": 1, "returned": 0,
                                 "held_back_removals": 0}
    kettle = next(i for i in changes["changed"] if i["label"] == "Blue Kettle")
    assert kettle["changes"][0]["percent"] == -16.0
    assert "price: $100.00 -> $84.00 (-16.00%)" in out
    assert "- Desk Lamp" in out and "+ Wall Clock" in out

    # Run 3: the lamp comes back, cheaper.
    site.pages["/p1"]["items"].append(("Desk Lamp", "$24.00", "Low"))
    code, changes = run(config, tmp_path)
    assert code == EXIT_OK
    assert changes["counts"]["returned"] == 1
    lamp = changes["returned"][0]
    assert lamp["label"] == "Desk Lamp" and lamp["changes"][0]["percent"] == -20.0


@pytest.mark.integration
def test_unchanged_shop_reports_nothing(site, tmp_path, capsys):
    config, _ = write_config(tmp_path, site)
    site.pages["/p1"]["items"] = many(4)
    run(config, tmp_path)
    capsys.readouterr()
    code, changes = run(config, tmp_path)
    assert code == EXIT_OK
    assert "No changes since the last run." in capsys.readouterr().out
    assert sum(changes["counts"].values()) == 0


@pytest.mark.integration
def test_a_page_that_shows_nothing_does_not_wipe_the_history(site, tmp_path):
    config, db = write_config(tmp_path, site)
    site.pages["/p1"]["items"] = many(6)
    run(config, tmp_path)

    site.pages["/p1"]["items"] = []                       # selector broke / robot blocked
    code, changes = run(config, tmp_path)
    assert code == EXIT_SUSPICIOUS
    assert changes["suspicious"] is True
    assert changes["counts"]["held_back_removals"] == 6
    assert len(active_names(db)) == 6                     # nothing was lost

    site.pages["/p1"]["items"] = many(6)                  # the site is back to normal
    code, changes = run(config, tmp_path)
    assert code == EXIT_OK
    assert sum(changes["counts"].values()) == 0


@pytest.mark.integration
def test_a_failed_page_never_causes_removals(site, tmp_path):
    config, db = write_config(tmp_path, site, max_attempts=2)
    site.pages["/p1"] = {"items": many(3), "next": "/p2"}
    site.pages["/p2"] = {"items": [("Far Item A", "$5.00", None),
                                   ("Far Item B", "$6.00", None)], "next": None}
    code, _ = run(config, tmp_path)
    assert code == EXIT_OK
    assert len(active_names(db)) == 5

    site.drop["/p2"] = 99                                 # page 2 stops loading
    code, changes = run(config, tmp_path)
    assert code == EXIT_PARTIAL                           # reported honestly...
    assert changes["counts"]["removed"] == 0              # ...but nothing is called removed
    assert changes["scrape_complete"] is False
    assert len(active_names(db)) == 5                     # Far Items are still remembered