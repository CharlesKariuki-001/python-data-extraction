import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from src.cli import main
from src.extractor import RunReport
from src.fleet import EXIT_FLEET_ATTENTION
from src.monitor import apply_run
from src.notifier import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
from src.store import Store
from src.tracking import TrackingSettings

PROJECT = Path(__file__).resolve().parents[1]
TOKEN = "SECRET-TOKEN-123"
OK = RunReport(pages_scraped=1)
BAD = RunReport(pages_scraped=1, failed_urls=["https://x/p2"])


def config(path, name="shop", db=None, alerts=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    tracking = f"tracking:\n  key_fields: [name]\n  database: {db}\n" if db else ""
    path.write_text(f"""name: {name}
base_url: "http://127.0.0.1:1/"
item_selector: ".p"
field_selectors: {{name: ".n", price: ".pr"}}
{tracking}{alerts}""")
    return str(path)


def two_sites(tmp_path):
    config(tmp_path / "cfg" / "a.yaml", "a", tmp_path / "a.db")
    config(tmp_path / "cfg" / "b.yaml", "b", tmp_path / "b.db")
    return str(tmp_path / "cfg")


class Recorder:
    def __init__(self, codes=None):
        self.calls, self.codes = [], codes or {}

    def __call__(self, args):
        self.calls.append(args)
        return self.codes.get(Path(args[1]).stem, 0)


# ---------- the front door ----------

def test_run_hands_everything_to_the_single_site_command_untouched():
    with patch("src.cli.run_one", return_value=4) as single:
        assert main(["run", "--config", "x.yaml", "--no-alerts"]) == 4
    single.assert_called_once_with(["--config", "x.yaml", "--no-alerts"])


def test_run_help_is_the_single_site_help(capsys):
    with pytest.raises(SystemExit) as stop:
        main(["run", "--help"])
    assert stop.value.code == 0 and "--show-alert" in capsys.readouterr().out


def test_help_lists_every_command_and_the_exit_codes(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    for word in ("run-all", "validate", "history", "test-alert", "run-all returns 8"):
        assert word in out


def test_no_command_is_an_error(capsys):
    with pytest.raises(SystemExit) as stop:
        main([])
    assert stop.value.code == 2


def test_python_dash_m_src_works_for_real(tmp_path):
    path = config(tmp_path / "a.yaml", "a")
    done = subprocess.run([sys.executable, "-m", "src", "validate", path], cwd=PROJECT,
                          capture_output=True, text=True)
    assert done.returncode == 0 and "1 valid, 0 invalid" in done.stdout


# ---------- validate ----------

def test_validate_reports_each_file_and_exits_zero_when_all_are_valid(tmp_path, capsys):
    assert main(["validate", two_sites(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.count("OK ") == 2 and "Checked 2 config(s): 2 valid, 0 invalid." in out


def test_validate_lists_problems_and_exits_one(tmp_path, capsys):
    (tmp_path / "bad.yaml").write_text("name: bad\nbase_url: nope\nitem_selector: x\nfield_selectors: {a: b}\n")
    config(tmp_path / "good.yaml", "good")
    assert main(["validate", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "INVALID" in out and "base_url" in out and "1 valid, 1 invalid" in out


def test_validate_warns_about_a_missing_webhook_but_still_passes(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("SHOP_HOOK", raising=False)
    path = config(tmp_path / "a.yaml", "a", tmp_path / "a.db", alerts="alerts:\n  url_env: SHOP_HOOK\n")
    assert main(["validate", path]) == 0
    assert "warning: alerts: environment variable SHOP_HOOK is not set" in capsys.readouterr().out


def test_validate_reports_clashes_between_configs(tmp_path, capsys):
    config(tmp_path / "a.yaml", "shop", tmp_path / "s.db")
    config(tmp_path / "b.yaml", "shop", tmp_path / "s.db")
    assert main(["validate", str(tmp_path)]) == 1
    assert "CLASH" in capsys.readouterr().out


def test_validate_with_nothing_to_check_is_an_error(tmp_path, capsys):
    assert main(["validate", str(tmp_path)]) == 1
    assert "no config files found" in capsys.readouterr().err


# ---------- run-all ----------

def test_run_all_prints_one_summary_and_exits_zero_when_all_is_well(tmp_path, capsys):
    runner = Recorder()
    with patch("src.fleet.run_one", runner):
        assert main(["run-all", two_sites(tmp_path), "--output-dir", str(tmp_path / "out")]) == 0
    out = capsys.readouterr().out
    assert "Fleet summary: 2 site(s)" in out and "Result: every site is fine." in out
    assert runner.calls[0][3] == str(tmp_path / "out" / "a.json")


def test_run_all_exits_eight_when_any_site_needs_attention(tmp_path, capsys):
    with patch("src.fleet.run_one", Recorder(codes={"b": 3})):
        assert main(["run-all", two_sites(tmp_path)]) == EXIT_FLEET_ATTENTION
    assert "PARTIAL" in capsys.readouterr().out


def test_run_all_forwards_the_shared_flags_to_every_site(tmp_path):
    runner = Recorder()
    with patch("src.fleet.run_one", runner):
        main(["run-all", two_sites(tmp_path), "--no-alerts", "--no-track"])
    assert all(call[-2:] == ["--no-alerts", "--no-track"] for call in runner.calls) and len(runner.calls) == 2
    runner = Recorder()
    with patch("src.fleet.run_one", runner):
        main(["run-all", two_sites(tmp_path), "--show-alert"])
    assert all(call[-1] == "--show-alert" for call in runner.calls)


def test_run_all_only_and_skip_can_be_repeated(tmp_path):
    config(tmp_path / "cfg" / "c.yaml", "c", tmp_path / "c.db")
    runner = Recorder()
    with patch("src.fleet.run_one", runner):
        main(["run-all", two_sites(tmp_path), "--only", "a", "--only", "c"])
    assert [Path(c[1]).stem for c in runner.calls] == ["a", "c"]
    runner = Recorder()
    with patch("src.fleet.run_one", runner):
        main(["run-all", two_sites(tmp_path), "--skip", "a"])
    assert [Path(c[1]).stem for c in runner.calls] == ["b", "c"]


def test_run_all_problems_before_starting_are_exit_one_and_run_nothing(tmp_path, capsys):
    config(tmp_path / "x" / "a.yaml", "s", tmp_path / "s.db")
    config(tmp_path / "y" / "b.yaml", "s", tmp_path / "s.db")
    runner = Recorder()
    with patch("src.fleet.run_one", runner):
        assert main(["run-all", str(tmp_path / "x"), str(tmp_path / "y")]) == 1
        assert main(["run-all", str(tmp_path / "nowhere")]) == 1
        assert main(["run-all", str(tmp_path / "x"), "--only", "typo"]) == 1
    assert runner.calls == [] and "Error:" in capsys.readouterr().err


def test_ctrl_c_during_run_all_exits_130(tmp_path, capsys):
    def interrupt(args):
        raise KeyboardInterrupt
    with patch("src.fleet.run_one", interrupt):
        assert main(["run-all", two_sites(tmp_path)]) == 130
    assert "Interrupted" in capsys.readouterr().err


def test_a_negative_delay_or_limit_is_refused(tmp_path, capsys):
    assert main(["run-all", two_sites(tmp_path), "--delay", "-1"]) == 1
    assert main(["history", config(tmp_path / "h.yaml"), "--limit", "0"]) == 1


# ---------- history ----------

def settings(name="shop"):
    return TrackingSettings(site=name, key_fields=("name",), watch_fields=("price",), price_fields=("price",))


def rec(name, price="$10.00"):
    return {"name": name, "price": price}


def test_history_tells_the_story_newest_first(tmp_path, capsys):
    db = tmp_path / "n.db"
    path = config(tmp_path / "shop.yaml", "shop", db)
    with Store(db) as store:
        apply_run(store, settings(), [rec("A", "$10.00"), rec("B"), rec("C")], OK)
        apply_run(store, settings(), [rec("A", "$8.00"), rec("C"), rec("D")], OK)
        apply_run(store, settings(), [rec("A", "$8.00"), rec("C"), rec("D")], BAD)
    assert main(["history", path]) == 0
    out = capsys.readouterr().out
    assert "History for 'shop'" in out
    lines = [line for line in out.splitlines() if "·" in line or "first run" in line or "no changes" in line]
    assert "no changes · incomplete or suspicious" in lines[0]
    assert "1 changed · 1 new · 1 removed" in lines[1]
    assert "first run: 3 item(s) remembered" in lines[2]


def test_history_limit(tmp_path, capsys):
    db = tmp_path / "n.db"
    path = config(tmp_path / "shop.yaml", "shop", db)
    with Store(db) as store:
        for _ in range(5):
            apply_run(store, settings(), [rec("A")], OK)
    main(["history", path, "--limit", "2"])
    out = capsys.readouterr().out
    assert out.count("no changes") == 2 and "first run" not in out


def test_history_before_the_first_run_is_friendly_and_creates_nothing(tmp_path, capsys):
    db = tmp_path / "never.db"
    assert main(["history", config(tmp_path / "shop.yaml", "shop", db)]) == 0
    assert "No history yet" in capsys.readouterr().out and not db.exists()


def test_history_for_a_site_with_no_runs_in_an_existing_notebook(tmp_path, capsys):
    db = tmp_path / "n.db"
    with Store(db) as store:
        apply_run(store, settings("someone-else"), [rec("A")], OK)
    assert main(["history", config(tmp_path / "shop.yaml", "shop", db)]) == 0
    assert "No runs recorded for 'shop' yet." in capsys.readouterr().out


def test_history_needs_a_tracking_block_and_a_valid_config(tmp_path, capsys):
    assert main(["history", config(tmp_path / "plain.yaml", "plain")]) == 1
    assert "no tracking: block" in capsys.readouterr().err
    assert main(["history", str(tmp_path / "missing.yaml")]) == 1
    assert "Config error" in capsys.readouterr().err


def test_history_reports_a_broken_notebook(tmp_path, capsys):
    db = tmp_path / "n.db"
    db.write_text("this is not a database")
    assert main(["history", config(tmp_path / "shop.yaml", "shop", db)]) == 5
    assert "Notebook error" in capsys.readouterr().err


# ---------- test-alert ----------

def alert_config(tmp_path, fmt="slack", extra=""):
    return config(tmp_path / "shop.yaml", "shop", tmp_path / "n.db",
                  alerts=f"alerts:\n  format: {fmt}\n  url_env: SHOP_HOOK\n  max_attempts: 1\n{extra}")


def test_test_alert_sends_a_clearly_labelled_message(tmp_path, webhook, capsys, monkeypatch):
    monkeypatch.setenv("SHOP_HOOK", webhook.url)
    assert main(["test-alert", alert_config(tmp_path)]) == 0
    body = webhook.bodies()[0]
    assert "test alert" in body["blocks"][0]["text"]["text"] and len(webhook.requests) == 1
    out = capsys.readouterr().out
    assert "Test alert sent (slack, HTTP 200)" in out and TOKEN not in out


def test_test_alert_uses_the_configured_format(tmp_path, webhook, monkeypatch):
    monkeypatch.setenv("SHOP_HOOK", webhook.url)
    main(["test-alert", alert_config(tmp_path, fmt="discord")])
    assert "test alert" in webhook.bodies()[0]["embeds"][0]["title"]


def test_a_generic_test_is_marked_so_receivers_can_ignore_it_and_can_be_signed(tmp_path, webhook, monkeypatch):
    secret = "a-long-shared-secret-123"
    monkeypatch.setenv("SHOP_HOOK", webhook.url)
    monkeypatch.setenv("SHOP_SECRET", secret)
    assert main(["test-alert", alert_config(tmp_path, fmt="generic", extra="  secret_env: SHOP_SECRET\n")]) == 0
    headers, body = webhook.requests[0]["headers"], webhook.requests[0]["body"]
    payload = webhook.bodies()[0]
    assert payload["event"] == "monitor.test" and payload["kind"] == "test"
    assert headers[SIGNATURE_HEADER] == sign(secret, headers[TIMESTAMP_HEADER], body)


def test_a_failed_test_alert_exits_seven_without_leaking_the_url_or_keeping_a_backlog(
        tmp_path, webhook, capsys, monkeypatch):
    monkeypatch.setenv("SHOP_HOOK", webhook.url)
    webhook.script = [404]
    assert main(["test-alert", alert_config(tmp_path)]) == 7
    err = capsys.readouterr().err
    assert "Test alert failed" in err and "HTTP 404" in err and TOKEN not in err
    assert not list(tmp_path.glob("**/outbox"))                      # a test is never queued for retry


def test_test_alert_config_problems_are_exit_one(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("SHOP_HOOK", raising=False)
    assert main(["test-alert", alert_config(tmp_path)]) == 1
    assert "SHOP_HOOK is not set" in capsys.readouterr().err
    assert main(["test-alert", config(tmp_path / "plain.yaml", "plain", tmp_path / "p.db")]) == 1
    assert "no alerts: block" in capsys.readouterr().err
    assert main(["test-alert", str(tmp_path / "missing.yaml")]) == 1