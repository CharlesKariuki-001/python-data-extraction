"""
End-to-end test for Phase 5, step 2 (run log, heartbeat, on-call alerts, status):
the REAL tool and a REAL browser, a shop on your own computer, two fake chat
servers (the client's and yours), and a pretend calendar that jumps ahead by
days so a "weekly" message can be tested in seconds. No internet needed.

Run it with:   pytest -v -m integration
"""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from src.cli import main
from src.runlog import read_records
from tests.webhook_server import WebhookServer

START = datetime.now(timezone.utc).replace(microsecond=0)
CLIENT_ENV, OPS_ENV = "SHOP_ALERT_WEBHOOK", "MY_OPS_WEBHOOK"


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
  url_env: {CLIENT_ENV}
  max_attempts: 1
  heartbeat_days: 7
""")


def at(day, hours=0):
    return START + timedelta(days=day, hours=hours)


def fleet(clients, out_dir, day, *extra):
    with patch("src.main._now", return_value=at(day)), patch("src.cli._now", return_value=at(day)):
        return main(["run-all", str(clients), "--output-dir", str(out_dir),
                     "--ops-webhook-env", OPS_ENV, *extra])


@pytest.mark.integration
def test_the_robot_looks_after_itself_and_the_clients(local_shop, webhook, tmp_path, capsys, monkeypatch):
    shop, client = local_shop, webhook
    ops = WebhookServer().start()
    try:
        monkeypatch.setenv(CLIENT_ENV, client.url)
        monkeypatch.setenv(OPS_ENV, ops.url)
        clients, out_dir = tmp_path / "clients", tmp_path / "data"
        clients.mkdir()
        site_config(clients / "shop-a.yaml", shop, "shop-a", "/a", tmp_path)
        site_config(clients / "shop-b.yaml", shop, "shop-b", "/b", tmp_path)
        shop.show("/a", [("Kettle", "$100.00"), ("Mug", "$12.00")])
        shop.show("/b", [("Lamp", "$30.00")], next_href="/b2")
        shop.show("/b2", [("Clock", "$20.00")])
        log_path = out_dir / "runs.jsonl"

        # Day 0: the baseline. Quiet for the clients, quiet for you, and the diary has two lines.
        assert fleet(clients, out_dir, 0) == 0
        assert client.requests == [] and ops.requests == []
        assert [(e.config, e.code) for e in read_records(log_path).entries] == [("shop-a", 0), ("shop-b", 0)]
        with patch("src.cli._now", return_value=at(0, 1)):
            assert main(["status", str(clients), "--log", str(log_path)]) == 0

        # Day 7: a quiet week. shop-a's client hears "still monitoring". shop-b's second page is down,
        # so shop-b gets a problem alert instead (never an all-is-well), and YOU are told too.
        shop.drop["/b2"] = 99
        capsys.readouterr()
        assert fleet(clients, out_dir, 7) == 8
        messages = [json.dumps(b, ensure_ascii=False) for b in client.bodies()]
        assert any("shop-a: still monitoring" in m for m in messages)
        assert any("shop-b: needs attention" in m for m in messages)
        assert not any("shop-b: still monitoring" in m for m in messages)
        assert len(client.requests) == 2 and len(ops.requests) == 1
        first_ops = json.dumps(ops.bodies()[0])
        assert "shop-b: PARTIAL" in first_ops and "some pages could not be loaded" in first_ops
        assert "shop-a" not in first_ops                          # a healthy site is not mentioned
        assert "Heartbeat sent" in capsys.readouterr().out

        # Day 8: still broken. shop-b's client gets the usual problem alert again (never an all-is-well),
        # shop-a's client hears nothing, and you are told it is the second bad run in a row.
        shop.drop["/b2"] = 99
        assert fleet(clients, out_dir, 8) == 8
        assert len(client.requests) == 3 and "shop-b: needs attention" in json.dumps(client.bodies()[2])
        assert "(2 bad runs in a row)" in json.dumps(ops.bodies()[1])

        # Day 12: nothing has run for 4 days. The only thing that can notice is a separate health check.
        capsys.readouterr()
        ops.requests.clear()
        with patch("src.cli._now", return_value=at(12)):
            assert main(["status", str(clients), "--log", str(log_path),
                         "--ops-webhook-env", OPS_ENV]) == 8
        out = capsys.readouterr().out
        assert out.count("STALE") == 2 and "no run for 4 days" in out
        assert "Health check: 2 of 2 site(s) need attention" in json.dumps(ops.bodies()[0])

        # Day 14: fixed. The diary shows the whole story, and shop-a's heartbeat is due again.
        shop.drop.clear()
        assert fleet(clients, out_dir, 14) == 0
        assert len(client.requests) == 4 and "shop-a: still monitoring" in json.dumps(client.bodies()[3])
        assert len(ops.requests) == 1                             # only the day-12 health check: day 14 is clean
        assert len(read_records(log_path).entries) == 8
    finally:
        ops.stop()