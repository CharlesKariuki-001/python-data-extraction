"""The heartbeat through the REAL single-site run: real notebook, real fake chat server, a fake browser."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from src.config import SiteConfigModel
from src.extractor import RunReport
from src.main import EXIT_ALERT_ERROR, EXIT_OK, EXIT_PARTIAL, main

START = datetime.now(timezone.utc).replace(microsecond=0)
OK = RunReport(pages_scraped=1)
BAD = RunReport(pages_scraped=1, failed_urls=["https://example.com/p2"])


def write_config(tmp_path, heartbeat="  heartbeat_days: 7\n", notify="[changes, problems]"):
    path = tmp_path / "shop.yaml"
    path.write_text(f"""name: shop
base_url: "https://example.com"
item_selector: ".p"
field_selectors: {{name: ".n", price: ".pr"}}
tracking:
  key_fields: [name]
  price_fields: [price]
  database: {tmp_path / "n.db"}
alerts:
  format: slack
  url_env: HB_HOOK
  notify_on: {notify}
  max_attempts: 1
{heartbeat}""")
    return str(path)


def run(config, day, records=None, report=OK, *flags):
    """One run of the real tool, on a pretend day (0 = the first run)."""
    records = records if records is not None else [{"name": "A", "price": "$10.00"}]
    with patch("src.main.DynamicExtractor") as extractor, \
            patch("src.main._now", return_value=START + timedelta(days=day)):
        extractor.return_value.run.return_value = records
        extractor.return_value.last_run = report
        return main(["--config", config, "--output", str(Path(config).parent / "out.json"), *flags])


def texts(webhook):
    return [json.dumps(b, ensure_ascii=False) for b in webhook.bodies()]


@pytest.fixture
def hook(webhook, monkeypatch):
    monkeypatch.setenv("HB_HOOK", webhook.url)
    return webhook


def test_the_first_run_is_silent_and_so_are_the_days_before_the_week_is_up(tmp_path, hook):
    config = write_config(tmp_path)
    assert run(config, 0) == EXIT_OK and run(config, 3) == EXIT_OK and run(config, 6) == EXIT_OK
    assert hook.requests == []


def test_after_a_quiet_week_the_client_is_told_monitoring_is_running(tmp_path, hook, capsys):
    config = write_config(tmp_path)
    run(config, 0)
    assert run(config, 7) == EXIT_OK
    [text] = texts(hook)
    assert "shop: still monitoring" in text and "nothing needs your attention" in text
    assert "Heartbeat sent" in capsys.readouterr().out
    assert run(config, 8) == EXIT_OK and len(hook.requests) == 1          # not again the next day
    run(config, 14)
    assert len(hook.requests) == 2                                        # but again after another week


def test_a_real_alert_counts_as_contact_so_no_heartbeat_follows_it(tmp_path, hook):
    config = write_config(tmp_path)
    run(config, 0)
    run(config, 7, [{"name": "A", "price": "$8.00"}])                     # a price drop: the alert goes out
    assert len(hook.requests) == 1 and "changes detected" in texts(hook)[0]
    run(config, 10, [{"name": "A", "price": "$8.00"}])
    run(config, 13, [{"name": "A", "price": "$8.00"}])
    assert len(hook.requests) == 1                                        # 6 days since the alert
    run(config, 14, [{"name": "A", "price": "$8.00"}])
    assert len(hook.requests) == 2 and "still monitoring" in texts(hook)[1]


def test_it_never_says_all_is_well_on_a_day_that_is_not(tmp_path, hook, capsys):
    config = write_config(tmp_path, notify="[changes]")                   # problems are not alerted here
    run(config, 0)
    assert run(config, 8, report=BAD) == EXIT_PARTIAL
    assert hook.requests == []
    assert run(config, 9) == EXIT_OK and "still monitoring" in texts(hook)[0]    # healthy again: now it speaks


def test_a_failed_heartbeat_is_reported_not_queued_and_retried_next_run(tmp_path, hook, capsys):
    config = write_config(tmp_path)
    run(config, 0)
    hook.script = [500]
    assert run(config, 7) == EXIT_ALERT_ERROR
    err = capsys.readouterr().err
    assert "Heartbeat could not be delivered" in err and "not kept for later" in err
    assert not list(tmp_path.glob("outbox/*"))                            # a stale "all is well" is worse than none
    assert run(config, 8) == EXIT_OK and "still monitoring" in texts(hook)[-1]
    assert len(hook.requests) == 2


def test_while_an_alert_is_stuck_in_the_outbox_the_heartbeat_waits(tmp_path, hook):
    config = write_config(tmp_path)
    run(config, 0)
    hook.script = [500]
    assert run(config, 8, [{"name": "A", "price": "$8.00"}]) == EXIT_ALERT_ERROR   # the real alert fails
    assert len(hook.requests) == 1                                        # and the heartbeat did not pile on
    assert len(list((tmp_path / "outbox").glob("*"))) == 1


def test_without_the_setting_there_is_never_a_heartbeat(tmp_path, hook):
    config = write_config(tmp_path, heartbeat="")
    run(config, 0)
    run(config, 100)
    assert hook.requests == []


def test_previews_and_no_alerts_send_nothing_and_do_not_touch_the_clock(tmp_path, hook):
    config = write_config(tmp_path)
    run(config, 0)
    run(config, 9, None, OK, "--show-alert")
    run(config, 9, None, OK, "--no-alerts")
    assert hook.requests == []
    run(config, 9)                                                        # the clock was never touched: still due
    assert len(hook.requests) == 1


def test_heartbeat_days_must_be_a_sensible_whole_number():
    base = {"name": "s", "base_url": "https://x.example", "item_selector": ".p",
            "field_selectors": {"a": ".a"}, "tracking": {"key_fields": ["a"]}}
    for bad in (0, -1, 366, 1.5, "weekly"):
        with pytest.raises(ValidationError):
            SiteConfigModel(**base, alerts={"url_env": "HB_HOOK", "heartbeat_days": bad})
    ok = SiteConfigModel(**base, alerts={"url_env": "HB_HOOK", "heartbeat_days": 7})
    assert ok.to_alert_settings().heartbeat_days == 7
    assert SiteConfigModel(**base, alerts={"url_env": "HB_HOOK"}).to_alert_settings().heartbeat_days is None