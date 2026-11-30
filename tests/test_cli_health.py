import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from src.cli import main
from src.runlog import LogEntry, append_records, read_records

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
TOKEN = "SECRET-TOKEN-123"


@pytest.fixture(autouse=True)
def fixed_clock():
    with patch("src.cli._now", return_value=NOW):
        yield


def config(path, name, db):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""name: {name}
base_url: "http://127.0.0.1:1/"
item_selector: ".p"
field_selectors: {{name: ".n", price: ".pr"}}
tracking:
  key_fields: [name]
  database: {db}
""")


def sites(tmp_path, names=("a", "b")):
    for n in names:
        config(tmp_path / "cfg" / f"{n}.yaml", n.upper(), tmp_path / f"{n}.db")
    return str(tmp_path / "cfg")


class Recorder:
    def __init__(self, codes=None, stop_after=None):
        self.calls, self.codes, self.stop_after = [], codes or {}, stop_after

    def __call__(self, args):
        self.calls.append(args)
        if self.stop_after is not None and len(self.calls) > self.stop_after:
            raise KeyboardInterrupt
        return self.codes.get(Path(args[1]).stem, 0)


def run_all(tmp_path, *extra, codes=None, runner=None):
    runner = runner or Recorder(codes)
    with patch("src.fleet.run_one", runner):
        return main(["run-all", sites(tmp_path), "--output-dir", str(tmp_path / "out"), *extra]), runner


def log_of(path):
    return read_records(path).entries


def entry(config, hours_ago, code=0, label=None, detail=""):
    return LogEntry(NOW - timedelta(hours=hours_ago), config, config.upper(), code,
                    label or ("OK" if code == 0 else "PARTIAL"), 0.0, detail)


def write_log(path, entries):
    append_records(path, [{"at": e.at.isoformat(), "config": e.config, "site": e.site, "code": e.code,
                           "label": e.label, "seconds": 0, "detail": e.detail} for e in entries])


# ---------- run-all keeps the diary ----------

def test_every_site_gets_a_log_line_in_the_output_folder_by_default(tmp_path):
    code, _ = run_all(tmp_path, codes={"b": 3})
    entries = log_of(tmp_path / "out" / "runs.jsonl")
    assert code == 8
    assert [(e.config, e.site, e.code, e.label, e.at) for e in entries] == [
        ("a", "A", 0, "OK", NOW), ("b", "B", 3, "PARTIAL", NOW)]
    assert "some pages could not be loaded" in entries[1].detail


def test_the_log_grows_run_after_run_and_can_be_moved_or_switched_off(tmp_path):
    run_all(tmp_path)
    run_all(tmp_path)
    assert len(log_of(tmp_path / "out" / "runs.jsonl")) == 4
    run_all(tmp_path, "--log", str(tmp_path / "elsewhere" / "log.jsonl"))
    assert len(log_of(tmp_path / "elsewhere" / "log.jsonl")) == 2
    run_all(tmp_path, "--no-log")
    assert len(log_of(tmp_path / "out" / "runs.jsonl")) == 4


def test_a_broken_config_is_logged_too_so_status_can_see_it(tmp_path):
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "bad.yaml").write_text("name: bad\nbase_url: nope\nitem_selector: x\nfield_selectors: {a: b}\n")
    with patch("src.fleet.run_one", Recorder()):
        assert main(["run-all", str(tmp_path / "cfg"), "--output-dir", str(tmp_path / "out")]) == 8
    [e] = log_of(tmp_path / "out" / "runs.jsonl")
    assert (e.config, e.code, e.label) == ("bad", 1, "CONFIG") and "base_url" in e.detail


def test_sites_that_finished_before_ctrl_c_are_already_in_the_log(tmp_path, capsys):
    code, _ = run_all(tmp_path, runner=Recorder(stop_after=1))
    assert code == 130
    assert [e.config for e in log_of(tmp_path / "out" / "runs.jsonl")] == ["a"]


def test_an_unwritable_log_is_a_warning_and_the_fleet_carries_on(tmp_path, capsys):
    (tmp_path / "out" / "runs.jsonl").mkdir(parents=True)                # a folder where the file should be
    code, runner = run_all(tmp_path)
    err = capsys.readouterr().err
    assert code == 0 and len(runner.calls) == 2
    assert err.count("could not write the run log") == 1                  # said once, not per site


# ---------- on-call alerts after run-all ----------

def test_trouble_sends_one_on_call_message_with_the_streak(tmp_path, webhook, capsys, monkeypatch):
    monkeypatch.setenv("OPS_HOOK", webhook.url)
    for _ in range(3):
        code, _ = run_all(tmp_path, "--ops-webhook-env", "OPS_HOOK", codes={"b": 3})
    assert code == 8 and len(webhook.requests) == 3
    text = json.dumps(webhook.bodies()[-1], ensure_ascii=False)
    assert "Monitoring: 1 of 2 site(s) need attention" in text
    assert "B: PARTIAL: some pages could not be loaded (3 bad runs in a row)" in text
    assert "A: " not in text                                              # healthy sites are not mentioned
    assert "On-call alert sent." in capsys.readouterr().out


def test_a_good_day_and_no_flag_send_nothing(tmp_path, webhook, monkeypatch):
    monkeypatch.setenv("OPS_HOOK", webhook.url)
    run_all(tmp_path, "--ops-webhook-env", "OPS_HOOK")
    run_all(tmp_path, codes={"b": 3})                                     # trouble, but no flag
    assert webhook.requests == []


def test_a_missing_or_wrongly_typed_ops_variable_stops_before_anything_runs(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("OPS_HOOK", raising=False)
    code, runner = run_all(tmp_path, "--ops-webhook-env", "OPS_HOOK")
    assert code == 1 and runner.calls == [] and "OPS_HOOK is not set" in capsys.readouterr().err
    code, runner = run_all(tmp_path, "--ops-webhook-env", f"https://hooks.slack.com/services/{TOKEN}")
    err = capsys.readouterr().err
    assert code == 1 and runner.calls == [] and TOKEN not in err and "NAME" in err


def test_previews_never_message_you_and_need_no_ops_variable(tmp_path, webhook, capsys, monkeypatch):
    monkeypatch.delenv("OPS_HOOK", raising=False)
    for flag in ("--no-alerts", "--show-alert"):
        code, _ = run_all(tmp_path, flag, "--ops-webhook-env", "OPS_HOOK", codes={"b": 3})
        assert code == 8 and "On-call alert skipped" in capsys.readouterr().out
    assert webhook.requests == []


def test_a_dead_on_call_webhook_is_reported_but_never_changes_the_exit_code(tmp_path, webhook, capsys, monkeypatch):
    monkeypatch.setenv("OPS_HOOK", webhook.url)
    webhook.script = [404]
    code, _ = run_all(tmp_path, "--ops-webhook-env", "OPS_HOOK", codes={"b": 3})
    assert code == 8
    err = capsys.readouterr().err
    assert "On-call alert could not be delivered" in err and "HTTP 404" in err and TOKEN not in err


def test_the_on_call_format_can_be_chosen(tmp_path, webhook, monkeypatch):
    monkeypatch.setenv("OPS_HOOK", webhook.url)
    run_all(tmp_path, "--ops-webhook-env", "OPS_HOOK", "--ops-format", "discord", codes={"b": 3})
    assert "embeds" in webhook.bodies()[0]


# ---------- status ----------

def status(tmp_path, *extra, entries=(), names=("a", "b")):
    log = tmp_path / "runs.jsonl"
    if entries:
        write_log(log, entries)
    return main(["status", sites(tmp_path, names), "--log", str(log), *extra])


def test_status_tells_each_sites_story_and_exits_eight_on_trouble(tmp_path, capsys):
    cfg = sites(tmp_path, ("a", "b", "c", "d"))
    config(tmp_path / "cfg" / "e.yaml", "E", tmp_path / "e.db")
    (tmp_path / "cfg" / "e.yaml").write_text("name: E\nbase_url: nope\n")
    write_log(tmp_path / "runs.jsonl", [entry("a", 2, detail="1 changed"),
                                        entry("b", 30, 3, detail="some pages could not be loaded"),
                                        entry("b", 1, 3, detail="some pages could not be loaded"),
                                        entry("c", 72)])
    assert main(["status", cfg, "--log", str(tmp_path / "runs.jsonl")]) == 8
    out = capsys.readouterr().out
    assert "HEALTHY    A  last run 2 h ago: 1 changed" in out
    assert "FAILING    B  PARTIAL 1 h ago: some pages could not be loaded (2 bad runs in a row)" in out
    assert "STALE      C  no run for 3 days (the last one was OK)" in out
    assert "NEVER RUN  D  no run has been recorded yet" in out
    assert "INVALID    e  " in out and "Result: 4 of 5 site(s) need attention." in out


def test_all_healthy_exits_zero(tmp_path, capsys):
    assert status(tmp_path, entries=[entry("a", 1), entry("b", 5)]) == 0
    assert "Result: every site is healthy." in capsys.readouterr().out


def test_the_age_limit_is_adjustable_and_must_make_sense(tmp_path, capsys):
    entries = [entry("a", 10), entry("b", 10)]
    assert status(tmp_path, entries=entries) == 0
    assert status(tmp_path, "--max-age-hours", "6") == 8
    assert "STALE" in capsys.readouterr().out
    assert status(tmp_path, "--max-age-hours", "0") == 1


def test_no_log_at_all_means_nothing_has_run(tmp_path, capsys):
    assert status(tmp_path) == 8
    assert capsys.readouterr().out.count("NEVER RUN") == 2


def test_unreadable_log_lines_are_mentioned_not_fatal(tmp_path, capsys):
    (tmp_path / "runs.jsonl").write_text("garbage\n")
    write_log(tmp_path / "runs.jsonl", [entry("a", 1), entry("b", 1)])
    assert status(tmp_path) == 0
    assert "ignored 1 unreadable line(s)" in capsys.readouterr().out


def test_a_log_path_that_is_a_folder_is_a_clear_error(tmp_path, capsys):
    (tmp_path / "runs.jsonl").mkdir()
    assert status(tmp_path) == 1 and "Run log error" in capsys.readouterr().err


def test_nothing_to_check_is_an_error(tmp_path, capsys):
    assert main(["status", str(tmp_path / "empty"), "--log", str(tmp_path / "r")]) == 1


def test_status_can_message_you_and_the_stopped_robot_case_is_covered(tmp_path, webhook, monkeypatch):
    """The scenario this exists for: nothing ran for days, so no run could raise an alarm."""
    monkeypatch.setenv("OPS_HOOK", webhook.url)
    assert status(tmp_path, "--ops-webhook-env", "OPS_HOOK", entries=[entry("a", 80), entry("b", 80)]) == 8
    text = json.dumps(webhook.bodies()[0])
    assert "Health check: 2 of 2 site(s) need attention" in text and "no run for 3 days" in text
    webhook.requests.clear()
    assert status(tmp_path, "--ops-webhook-env", "OPS_HOOK", entries=[entry("a", 1), entry("b", 1)]) == 0
    assert webhook.requests == []                                         # healthy: silent


def test_status_checks_the_ops_variable_first(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("OPS_HOOK", raising=False)
    assert status(tmp_path, "--ops-webhook-env", "OPS_HOOK") == 1
    assert "OPS_HOOK is not set" in capsys.readouterr().err


# ---------- the client check-in sample ----------

def alert_config(tmp_path, fmt="slack", extra=""):
    path = tmp_path / "shop.yaml"
    config(path, "shop", tmp_path / "n.db")
    path.write_text(path.read_text() + f"alerts:\n  format: {fmt}\n  url_env: SHOP_HOOK\n  max_attempts: 1\n{extra}")
    return str(path)


def test_test_alert_can_send_a_labelled_sample_of_the_weekly_message(tmp_path, webhook, monkeypatch):
    monkeypatch.setenv("SHOP_HOOK", webhook.url)
    assert main(["test-alert", alert_config(tmp_path), "--heartbeat"]) == 0
    text = json.dumps(webhook.bodies()[0], ensure_ascii=False)
    assert "still monitoring (test)" in text and "TEST of the weekly check-in message" in text
    assert "Since 2026-11-22" in text and "7 check(s)" in text


def test_the_generic_sample_is_marked_as_a_test_not_a_real_heartbeat(tmp_path, webhook, monkeypatch):
    monkeypatch.setenv("SHOP_HOOK", webhook.url)
    main(["test-alert", alert_config(tmp_path, fmt="generic"), "--heartbeat"])
    payload = webhook.bodies()[0]
    assert payload["event"] == "monitor.test" and payload["kind"] == "test"


def test_the_help_lists_the_new_command(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "status" in capsys.readouterr().out