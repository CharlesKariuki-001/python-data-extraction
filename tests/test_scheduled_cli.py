from pathlib import Path
from unittest.mock import patch

import pytest

from src.cli import main
from src.runlog import read_records

TOKEN = "SECRET-TOKEN-123"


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


class Recorder:
    def __init__(self, codes=None, interrupt=False):
        self.calls, self.codes, self.interrupt = [], codes or {}, interrupt

    def __call__(self, args):
        self.calls.append(args)
        if self.interrupt:
            raise KeyboardInterrupt
        return self.codes.get(Path(args[1]).stem, 0)


@pytest.fixture
def two_clients(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config(tmp_path / "clients" / "a.yaml", "A", "state/a.db")
    config(tmp_path / "clients" / "b.yaml", "B", "state/b.db")
    return tmp_path


def run_all(*extra, codes=None, interrupt=False):
    runner = Recorder(codes, interrupt)
    with patch("src.fleet.run_one", runner):
        return main(["run-all", "clients/", "--output-dir", "out", *extra]), runner


# ---------- the state-folder guard ----------

def test_a_notebook_under_the_state_folder_is_fine(two_clients, capsys):
    assert main(["validate", "clients/", "--state-dir", "state"]) == 0


@pytest.mark.parametrize("database", ["data/a.db", "a.db", "state/../data/a.db", "other-state/a.db", "statement/a.db"])
def test_a_notebook_outside_the_state_folder_is_an_error_explained_in_plain_words(two_clients, capsys, database):
    config(two_clients / "clients" / "a.yaml", "A", database)
    assert main(["validate", "clients/", "--state-dir", "state"]) == 1
    out = capsys.readouterr().out
    assert "INVALID" in out and "is outside the state folder 'state'" in out
    assert "treat every run as the first one" in out


def test_an_absolute_path_inside_the_state_folder_is_fine(two_clients):
    config(two_clients / "clients" / "a.yaml", "A", two_clients / "state" / "sub" / "a.db")
    assert main(["validate", "clients/", "--state-dir", "state"]) == 0


def test_a_site_without_tracking_has_no_notebook_to_lose(two_clients):
    (two_clients / "clients" / "a.yaml").write_text(
        'name: A\nbase_url: "http://127.0.0.1:1/"\nitem_selector: ".p"\nfield_selectors: {n: ".n"}\n')
    assert main(["validate", "clients/", "--state-dir", "state"]) == 0


def test_without_the_flag_nothing_changes(two_clients):
    config(two_clients / "clients" / "a.yaml", "A", "data/a.db")
    assert main(["validate", "clients/"]) == 0


def test_run_all_refuses_only_the_site_with_the_misplaced_notebook_and_logs_it(two_clients, capsys):
    config(two_clients / "clients" / "a.yaml", "A", "data/a.db")
    code, runner = run_all("--state-dir", "state")
    assert code == 8
    assert [Path(c[1]).stem for c in runner.calls] == ["b"]               # a never ran, b did
    out = capsys.readouterr().out
    assert "CONFIG      A" in out and "outside the state folder" in out
    assert [(e.config, e.code) for e in read_records(two_clients / "out" / "runs.jsonl").entries] == [("a", 1), ("b", 0)]


# ---------- the dead-man's switch ----------

def test_a_finished_run_pings_the_outside_service(two_clients, webhook, monkeypatch, capsys):
    monkeypatch.setenv("HEALTHCHECK_URL", webhook.url)
    code, _ = run_all("--ping-env", "HEALTHCHECK_URL")
    assert code == 0 and len(webhook.requests) == 1
    assert webhook.bodies()[0] == {"event": "monitor.ping", "sites": 2, "attention": 0}
    assert "Ping sent" in capsys.readouterr().out


def test_the_ping_is_sent_even_when_sites_are_in_trouble_because_it_only_proves_the_robot_is_alive(
        two_clients, webhook, monkeypatch):
    monkeypatch.setenv("HEALTHCHECK_URL", webhook.url)
    code, _ = run_all("--ping-env", "HEALTHCHECK_URL", codes={"b": 3})
    assert code == 8 and webhook.bodies() == [{"event": "monitor.ping", "sites": 2, "attention": 1}]


def test_no_ping_when_the_run_was_interrupted_or_never_started(two_clients, webhook, monkeypatch):
    monkeypatch.setenv("HEALTHCHECK_URL", webhook.url)
    assert run_all("--ping-env", "HEALTHCHECK_URL", interrupt=True)[0] == 130
    assert main(["run-all", "nowhere/", "--ping-env", "HEALTHCHECK_URL"]) == 1
    assert webhook.requests == []


def test_previews_do_not_ping_and_need_no_variable(two_clients, webhook, monkeypatch, capsys):
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)
    code, _ = run_all("--show-alert", "--ping-env", "HEALTHCHECK_URL")
    assert code == 0 and "Ping skipped" in capsys.readouterr().out and webhook.requests == []


def test_a_missing_or_wrongly_typed_ping_variable_stops_before_anything_runs(two_clients, capsys, monkeypatch):
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)
    code, runner = run_all("--ping-env", "HEALTHCHECK_URL")
    assert code == 1 and runner.calls == [] and "HEALTHCHECK_URL is not set" in capsys.readouterr().err
    code, runner = run_all("--ping-env", f"https://hc-ping.com/{TOKEN}")
    err = capsys.readouterr().err
    assert code == 1 and runner.calls == [] and TOKEN not in err and "--ping-env must be the NAME" in err


def test_a_failed_ping_is_a_warning_and_never_changes_the_exit_code(two_clients, webhook, monkeypatch, capsys):
    monkeypatch.setenv("HEALTHCHECK_URL", webhook.url)
    webhook.script = [404]
    code, _ = run_all("--ping-env", "HEALTHCHECK_URL")
    err = capsys.readouterr().err
    assert code == 0 and "Ping could not be delivered" in err and TOKEN not in err


def test_ping_and_on_call_alert_are_independent(two_clients, webhook, monkeypatch):
    monkeypatch.setenv("HEALTHCHECK_URL", webhook.url)
    monkeypatch.setenv("OPS_HOOK", webhook.url)
    run_all("--ping-env", "HEALTHCHECK_URL", "--ops-webhook-env", "OPS_HOOK", codes={"b": 3})
    kinds = ["ping" if b.get("event") == "monitor.ping" else "ops" for b in webhook.bodies()]
    assert kinds == ["ping", "ops"]                                       # the ping goes first: it must never be lost


def test_the_help_lists_the_new_commands(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "ci-env" in out and "state-check" in out


# ---------- save-session ----------

def test_save_session_hands_the_config_to_the_browser_helper(tmp_path):
    config = tmp_path / "site.yaml"
    config.write_text("name: x\n")
    with patch("src.cli.capture_session") as capture:
        assert main(["save-session", str(config)]) == 0
    capture.assert_called_once_with(str(config))


def test_save_session_with_a_missing_config_is_a_config_error_and_starts_nothing(tmp_path, capsys):
    with patch("src.cli.capture_session") as capture:
        assert main(["save-session", str(tmp_path / "nope.yaml")]) == 1
    capture.assert_not_called()
    assert "not found" in capsys.readouterr().err


def test_save_session_explains_a_config_without_a_session_block(tmp_path, capsys):
    config = tmp_path / "site.yaml"
    config.write_text("name: x\n")
    with patch("src.cli.capture_session", side_effect=ValueError("has no session: block")):
        assert main(["save-session", str(config)]) == 1
    assert "has no session: block" in capsys.readouterr().err


def test_save_session_reports_a_browser_that_cannot_open_in_one_line(tmp_path, capsys):
    config = tmp_path / "site.yaml"
    config.write_text("name: x\n")
    with patch("src.cli.capture_session", side_effect=RuntimeError("no display\nlong call log")):
        assert main(["save-session", str(config)]) == 1
    err = capsys.readouterr().err
    assert "could not open the browser: no display" in err and "long call log" not in err


def test_save_session_stops_quietly_on_ctrl_c(tmp_path, capsys):
    config = tmp_path / "site.yaml"
    config.write_text("name: x\n")
    with patch("src.cli.capture_session", side_effect=KeyboardInterrupt):
        assert main(["save-session", str(config)]) == 130
    assert "Interrupted" in capsys.readouterr().err