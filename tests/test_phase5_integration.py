"""
End-to-end tests for Phase 5, step 1 (the unified command line): the REAL
tool, a REAL browser, one shop server on your own computer that changes
between runs, and a fake chat server that records what it receives.
No internet is needed.

Run them with:   pytest -v -m integration
"""
import html
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.cli import main

PROJECT = Path(__file__).resolve().parents[1]
HOOK_ENV = "SHOP_ALERT_WEBHOOK"


def page_html(items, next_href=None):
    boxes = "".join(f'<div class="p"><span class="n">{html.escape(n)}</span>'
                    f'<span class="pr">{p}</span></div>' for n, p in items)
    nxt = f'<a class="next" href="{next_href}">next</a>' if next_href else ""
    return (f'<!doctype html><html><head><meta charset="utf-8"></head>'
            f'<body>{boxes}{nxt}</body></html>').encode("utf-8")


class Shop:
    def __init__(self):
        self.pages, self.drop, self.base = {}, {}, ""

    def show(self, path, items, next_href=None):
        self.pages[path] = page_html(items, next_href)


@pytest.fixture
def shop():
    fake = Shop()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if fake.drop.get(self.path, 0) > 0:
                fake.drop[self.path] -= 1
                return                                          # hang up without answering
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


def site_config(path, shop, name, page, tmp_path):
    path.write_text(f"""
name: {name}
base_url: "{shop.base}{page}"
item_selector: ".p"
field_selectors: {{name: ".n", price: ".pr"}}
next_selector: "a.next"
resilience: {{page_delay_seconds: 0, retry_base_delay: 0.01, navigation_timeout_ms: 5000, max_attempts: 2}}
tracking:
  key_fields: [name]
  price_fields: [price]
  database: {tmp_path / (name + ".db")}
alerts:
  format: slack
  url_env: {HOOK_ENV}
  max_attempts: 1
""")


@pytest.fixture
def fleet_dir(shop, tmp_path):
    folder = tmp_path / "clients"
    folder.mkdir()
    site_config(folder / "shop-a.yaml", shop, "shop-a", "/a", tmp_path)
    site_config(folder / "shop-b.yaml", shop, "shop-b", "/b", tmp_path)
    (folder / "shop-c.yaml").write_text("name: shop-c\nbase_url: not-a-url\nitem_selector: x\n"
                                        "field_selectors: {a: b}\n")                 # broken on purpose
    (folder / "example_template.yaml").write_text("this is a template and must be skipped")
    return folder


@pytest.mark.integration
def test_a_fleet_with_a_healthy_site_a_failing_page_and_a_broken_config(
        shop, webhook, fleet_dir, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    out_dir = tmp_path / "data"
    shop.show("/a", [("Kettle", "$100.00"), ("Mug", "$12.00")])
    shop.show("/b", [("Lamp", "$30.00"), ("Fan", "$50.00")], next_href="/b2")
    shop.show("/b2", [("Clock", "$20.00"), ("Rug", "$40.00")])

    # Run 1: the baseline. The broken config is the only trouble, and it did not stop the others.
    code = main(["run-all", str(fleet_dir), "--output-dir", str(out_dir)])
    summary = capsys.readouterr().out
    assert code == 8
    assert "Fleet summary: 3 site(s)" in summary                       # the template was skipped
    assert "OK          shop-a  first run: 2 item(s) remembered" in summary
    assert "OK          shop-b  first run: 4 item(s) remembered" in summary
    assert "CONFIG      shop-c" in summary and "base_url" in summary
    assert webhook.requests == []                                      # baselines are silent
    assert sorted(p.name for p in out_dir.glob("*.json") if "changes" not in p.name) == ["shop-a.json", "shop-b.json"]

    # Run 2: shop-a drops a price (an alert is sent); shop-b's second page stops loading.
    shop.show("/a", [("Kettle", "$80.00"), ("Mug", "$12.00")])
    shop.drop["/b2"] = 99
    code = main(["run-all", str(fleet_dir), "--output-dir", str(out_dir)])
    summary = capsys.readouterr().out
    assert code == 8
    assert "OK          shop-a  1 changed" in summary
    assert "PARTIAL     shop-b" in summary and "some pages could not be loaded" in summary
    assert "Result: 2 of 3 site(s) need attention." in summary
    texts = [json.dumps(body, ensure_ascii=False) for body in webhook.bodies()]
    assert len(texts) == 2
    assert any("shop-a: changes detected" in t and "Kettle: price $100.00 → $80.00 (-20.0%)" in t for t in texts)
    assert any("shop-b: needs attention" in t and "Removed" not in t for t in texts)   # Clock and Rug are NOT "gone"

    # history tells the same story from the notebook.
    assert main(["history", str(fleet_dir / "shop-a.yaml")]) == 0
    history = capsys.readouterr().out
    assert history.index("1 changed") < history.index("first run: 2 item(s) remembered")   # newest first

    # test-alert goes through the real webhook path and is clearly a test.
    webhook.requests.clear()
    assert main(["test-alert", str(fleet_dir / "shop-a.yaml")]) == 0
    assert "test alert" in json.dumps(webhook.bodies()[0])

    # validate sees the broken config without scraping anything.
    assert main(["validate", str(fleet_dir)]) == 1
    assert "INVALID   " in capsys.readouterr().out


@pytest.mark.integration
def test_python_dash_m_src_run_works_as_a_real_program(shop, tmp_path):
    shop.show("/a", [("Kettle", "$100.00")])
    site_config(tmp_path / "a.yaml", shop, "shop-a", "/a", tmp_path)
    env = {k: v for k, v in os.environ.items() if k != HOOK_ENV}
    done = subprocess.run([sys.executable, "-m", "src", "run", "--config", str(tmp_path / "a.yaml"),
                           "--output", str(tmp_path / "a.json"), "--no-alerts"],
                          cwd=PROJECT, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert "First run" in done.stdout and json.loads((tmp_path / "a.json").read_text())[0]["name"] == "Kettle"