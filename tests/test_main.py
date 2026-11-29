import json
from unittest.mock import patch

from src.extractor import ExtractionError, RunReport
from src.main import EXIT_ABORTED, EXIT_CONFIG_ERROR, EXIT_OK, EXIT_PARTIAL, main

YAML = """
name: demo
base_url: "https://example.com"
item_selector: ".item"
field_selectors:
  title: ".t"
"""


def setup(tmp_path):
    config = tmp_path / "site.yaml"
    config.write_text(YAML)
    return str(config), tmp_path / "out" / "result.json"


def run_main(tmp_path, records=None, report=None, error=None):
    config, output = setup(tmp_path)
    with patch("src.main.DynamicExtractor") as extractor_class:
        instance = extractor_class.return_value
        if error:
            instance.run.side_effect = error
        else:
            instance.run.return_value = records
            instance.last_run = report
        code = main(["--config", config, "--output", str(output)])
    return code, output


def test_complete_run_exits_zero_and_saves_cleaned_json(tmp_path):
    records = [{"title": "  Widget  "}]
    report = RunReport(pages_scraped=1, records_kept=1)
    code, output = run_main(tmp_path, records, report)
    assert code == EXIT_OK
    assert json.loads(output.read_text()) == [{"title": "Widget"}]


def test_partial_run_saves_results_and_exits_three(tmp_path):
    report = RunReport(pages_scraped=1, records_kept=1, failed_urls=["https://example.com/p2"])
    code, output = run_main(tmp_path, [{"title": "A"}], report)
    assert code == EXIT_PARTIAL
    assert json.loads(output.read_text()) == [{"title": "A"}]


def test_aborted_run_exits_two_and_saves_nothing(tmp_path):
    error = ExtractionError("boom", [{"title": "A"}], RunReport())
    code, output = run_main(tmp_path, error=error)
    assert code == EXIT_ABORTED
    assert not output.exists()


def test_bad_config_exits_one(tmp_path):
    code = main(["--config", str(tmp_path / "nope.yaml")])
    assert code == EXIT_CONFIG_ERROR

    # ---------- Phase 3, step 4: tracking through the CLI ----------

from src.main import EXIT_STORE_ERROR, EXIT_SUSPICIOUS


def tracked_yaml(tmp_path, extra=""):
    db = tmp_path / "notebook.db"
    text = YAML + f"""
tracking:
  key_fields: [title]
  watch_fields: []
  database: {db}
{extra}"""
    path = tmp_path / "tracked.yaml"
    path.write_text(text)
    return str(path), db


def run_tracked(config, tmp_path, records, report=None, extra_args=()):
    report = report or RunReport(pages_scraped=1, records_kept=len(records))
    with patch("src.main.DynamicExtractor") as extractor_class:
        instance = extractor_class.return_value
        instance.run.return_value = records
        instance.last_run = report
        return main(["--config", config, "--output", str(tmp_path / "out.json"), *extra_args])


def titles(n):
    return [{"title": f"item{i}"} for i in range(n)]


def test_tracked_run_prints_a_baseline_then_a_change_report(tmp_path, capsys):
    config, db = tracked_yaml(tmp_path)
    assert run_tracked(config, tmp_path, titles(3)) == EXIT_OK
    assert "First run" in capsys.readouterr().out
    assert db.exists()

    assert run_tracked(config, tmp_path, titles(4)) == EXIT_OK
    out = capsys.readouterr().out
    assert "NEW (1)" in out and "+ item3" in out


def test_changes_output_file_is_written(tmp_path):
    config, _ = tracked_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(2))
    changes = tmp_path / "changes.json"
    code = run_tracked(config, tmp_path, titles(3), extra_args=["--changes-output", str(changes)])
    assert code == EXIT_OK
    data = json.loads(changes.read_text())
    assert data["counts"]["new"] == 1 and data["baseline"] is False


def test_suspicious_drop_exits_four_and_keeps_items(tmp_path, capsys):
    config, _ = tracked_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(10))
    code = run_tracked(config, tmp_path, titles(2))
    assert code == EXIT_SUSPICIOUS
    assert "WARNING: removals held back" in capsys.readouterr().out


def test_partial_run_exit_code_wins_and_never_removes(tmp_path, capsys):
    config, _ = tracked_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(10))
    bad = RunReport(pages_scraped=1, records_kept=2, failed_urls=["https://example.com/p2"])
    code = run_tracked(config, tmp_path, titles(2), report=bad)
    assert code == EXIT_PARTIAL
    assert "REMOVED" not in capsys.readouterr().out


def test_no_track_flag_skips_the_notebook(tmp_path):
    config, db = tracked_yaml(tmp_path)
    assert run_tracked(config, tmp_path, titles(2), extra_args=["--no-track"]) == EXIT_OK
    assert not db.exists()


def test_config_without_tracking_creates_no_database(tmp_path):
    code, _ = run_main(tmp_path, [{"title": "A"}], RunReport(pages_scraped=1))
    assert code == EXIT_OK
    assert not list(tmp_path.rglob("*.db"))


def test_unusable_database_exits_five_but_still_saves_the_scrape(tmp_path, capsys):
    config, db = tracked_yaml(tmp_path)
    db.write_text("this is not a database, just text pretending to be one" * 20)
    assert run_tracked(config, tmp_path, titles(2)) == EXIT_STORE_ERROR
    assert (tmp_path / "out.json").exists()
    assert "Tracking error" in capsys.readouterr().err


def test_tracking_price_fields_are_parsed_automatically(tmp_path):
    db = tmp_path / "n.db"
    path = tmp_path / "p.yaml"
    path.write_text(f"""
name: demo
base_url: "https://example.com"
item_selector: ".item"
field_selectors:
  title: ".t"
  price: ".p"
tracking:
  key_fields: [title]
  price_fields: [price]
  database: {db}
""")
    run_tracked(str(path), tmp_path, [{"title": "A", "price": "$1,200.50"}])
    saved = json.loads((tmp_path / "out.json").read_text())
    assert saved[0]["price_value"] == 1200.5

    # ---------- Phase 4, step 1: export files through the CLI ----------

import csv

from src.main import EXIT_EXPORT_ERROR


def export_yaml(tmp_path, directory=None, tracking=True, formats="[csv, json]"):
    directory = directory or (tmp_path / "exports")
    text = YAML + f"""
export:
  directory: {directory}
  formats: {formats}
"""
    if tracking:
        text += f"""
tracking:
  key_fields: [title]
  watch_fields: []
  database: {tmp_path / "n.db"}
"""
    path = tmp_path / "export.yaml"
    path.write_text(text)
    return str(path)


def test_export_writes_item_and_change_files(tmp_path, capsys):
    config = export_yaml(tmp_path)
    assert run_tracked(config, tmp_path, titles(2)) == EXIT_OK
    assert run_tracked(config, tmp_path, titles(3)) == EXIT_OK
    folder = tmp_path / "exports"
    assert sorted(p.name for p in folder.iterdir()) == [
        "demo_changes.csv", "demo_changes.json", "demo_items.csv", "demo_items.json"]
    with open(folder / "demo_changes.csv", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[1][:2] == ["new", "item2"]
    assert "Export files:" in capsys.readouterr().out


def test_export_without_tracking_writes_only_item_files(tmp_path):
    config = export_yaml(tmp_path, tracking=False)
    assert run_tracked(config, tmp_path, titles(2)) == EXIT_OK
    assert sorted(p.name for p in (tmp_path / "exports").iterdir()) == [
        "demo_items.csv", "demo_items.json"]


def test_unwritable_export_folder_exits_six_but_keeps_the_scrape(tmp_path, capsys):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    config = export_yaml(tmp_path, directory=blocker / "sub", tracking=False)
    assert run_tracked(config, tmp_path, titles(2)) == EXIT_EXPORT_ERROR
    assert (tmp_path / "out.json").exists()
    assert "Export error" in capsys.readouterr().err


def test_partial_run_exit_code_outranks_an_export_failure(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    config = export_yaml(tmp_path, directory=blocker / "sub", tracking=False)
    bad = RunReport(pages_scraped=1, records_kept=1, failed_urls=["https://example.com/p2"])
    assert run_tracked(config, tmp_path, titles(1), report=bad) == EXIT_PARTIAL


def test_no_export_block_means_no_export_folder(tmp_path):
    code, _ = run_main(tmp_path, [{"title": "A"}], RunReport(pages_scraped=1))
    assert code == EXIT_OK
    assert not (tmp_path / "exports").exists()

    # ---------- Phase 4, step 2: Excel through the CLI ----------

def test_export_can_write_an_excel_workbook(tmp_path, capsys):
    from openpyxl import load_workbook
    config = export_yaml(tmp_path, formats="[xlsx]")
    assert run_tracked(config, tmp_path, titles(2)) == EXIT_OK
    assert run_tracked(config, tmp_path, titles(3)) == EXIT_OK
    book = load_workbook(tmp_path / "exports" / "demo.xlsx")
    assert book.sheetnames == ["Summary", "Items", "New", "Changed", "Removed", "Returned"]
    assert [r[0].value for r in book["New"].iter_rows(min_row=2)] == ["item2"]
    assert "demo.xlsx" in capsys.readouterr().out


def test_missing_openpyxl_exits_six_with_the_install_hint(tmp_path, capsys, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "src.xlsx_export", None)
    config = export_yaml(tmp_path, tracking=False, formats="[xlsx]")
    assert run_tracked(config, tmp_path, titles(1)) == EXIT_EXPORT_ERROR
    assert "pip install openpyxl" in capsys.readouterr().err

   # ---------- Phase 4, step 3: alert preview through the CLI ----------

def alert_yaml(tmp_path, fmt="slack", notify="[changes, problems]", extra=""):
    text = YAML + f"""
tracking:
  key_fields: [title]
  watch_fields: []
  database: {tmp_path / "n.db"}
alerts:
  format: {fmt}
  url_env: SHOP_ALERT_WEBHOOK
  notify_on: {notify}
{extra}"""
    path = tmp_path / "alerts.yaml"
    path.write_text(text)
    return str(path)


def test_show_alert_prints_the_message_and_sends_nothing(tmp_path, capsys):
    config = alert_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(2), extra_args=["--show-alert"])
    assert "Alert preview: no alert would be sent" in capsys.readouterr().out     # first run: silent

    assert run_tracked(config, tmp_path, titles(3), extra_args=["--show-alert"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "Alert preview (slack); nothing was sent:" in out
    assert '"blocks"' in out and "demo: changes detected" in out and "item2" in out


def test_show_alert_uses_the_configured_format(tmp_path, capsys):
    config = alert_yaml(tmp_path, fmt="discord")
    run_tracked(config, tmp_path, titles(2), extra_args=["--no-alerts"])
    capsys.readouterr()
    run_tracked(config, tmp_path, titles(3), extra_args=["--show-alert"])
    out = capsys.readouterr().out
    assert '"embeds"' in out and '"allowed_mentions"' in out


def test_a_quiet_run_previews_no_alert(tmp_path, capsys):
    config = alert_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(3), extra_args=["--no-alerts"])
    capsys.readouterr()
    run_tracked(config, tmp_path, titles(3), extra_args=["--show-alert"])
    assert "no alert would be sent" in capsys.readouterr().out


def test_no_preview_is_printed_unless_asked_for(tmp_path, capsys):
    config = alert_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(2), extra_args=["--no-alerts"])
    run_tracked(config, tmp_path, titles(3), extra_args=["--no-alerts"])
    assert "Alert preview" not in capsys.readouterr().out


def test_show_alert_with_no_alerts_block_does_nothing(tmp_path, capsys):
    config, _ = tracked_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(2), extra_args=["--show-alert"])
    assert "Alert preview" not in capsys.readouterr().out


# ---------- Phase 4, step 4: sending alerts through the CLI ----------

import hmac as _hmac
import json as _json

from src.main import EXIT_ALERT_ERROR
from src.notifier import SIGNATURE_HEADER, TIMESTAMP_HEADER

HOOK_ENV = "SHOP_ALERT_WEBHOOK"
URL_TOKEN = "SECRET-TOKEN-123"


def two_runs(config, tmp_path):
    """Run 1 (baseline) then run 2 (one new item). Returns run 2's exit code."""
    run_tracked(config, tmp_path, titles(2))
    return run_tracked(config, tmp_path, titles(3))


def test_a_missing_webhook_variable_fails_before_any_scraping(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv(HOOK_ENV, raising=False)
    config = alert_yaml(tmp_path)
    with patch("src.main.DynamicExtractor") as extractor_class:
        code = main(["--config", config, "--output", str(tmp_path / "out.json")])
    assert code == EXIT_CONFIG_ERROR
    extractor_class.assert_not_called()                          # failed fast, nothing was scraped
    err = capsys.readouterr().err
    assert HOOK_ENV in err and "--no-alerts" in err and "--show-alert" in err


def test_an_insecure_webhook_url_fails_fast_without_printing_it(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, f"http://example.com/{URL_TOKEN}")
    assert run_tracked(alert_yaml(tmp_path), tmp_path, titles(2)) == EXIT_CONFIG_ERROR
    captured = capsys.readouterr()
    assert "https://" in captured.err and URL_TOKEN not in captured.err + captured.out


def test_no_alerts_flag_needs_no_webhook_at_all(tmp_path, monkeypatch):
    monkeypatch.delenv(HOOK_ENV, raising=False)
    config = alert_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(2), extra_args=["--no-alerts"])
    assert run_tracked(config, tmp_path, titles(3), extra_args=["--no-alerts"]) == EXIT_OK


def test_show_alert_needs_no_webhook_and_sends_nothing(tmp_path, webhook, monkeypatch):
    monkeypatch.delenv(HOOK_ENV, raising=False)
    config = alert_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(2), extra_args=["--show-alert"])
    assert run_tracked(config, tmp_path, titles(3), extra_args=["--show-alert"]) == EXIT_OK
    assert webhook.requests == []


def test_show_alert_sends_nothing_even_when_a_webhook_is_configured(tmp_path, webhook, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    config = alert_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(2), extra_args=["--show-alert"])
    run_tracked(config, tmp_path, titles(3), extra_args=["--show-alert"])
    assert webhook.requests == []


def test_first_run_is_silent_and_a_change_sends_one_message(tmp_path, webhook, capsys, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    config = alert_yaml(tmp_path)
    assert run_tracked(config, tmp_path, titles(2)) == EXIT_OK
    assert webhook.requests == [] and "No alert needed" in capsys.readouterr().out

    assert run_tracked(config, tmp_path, titles(3)) == EXIT_OK
    assert len(webhook.requests) == 1
    body = webhook.bodies()[0]
    assert "demo: changes detected" in _json.dumps(body, ensure_ascii=False) and "item2" in _json.dumps(body)
    captured = capsys.readouterr()
    assert "Alert sent (slack)." in captured.out
    assert URL_TOKEN not in captured.out + captured.err                    # the secret URL is never shown


def test_a_quiet_run_sends_nothing(tmp_path, webhook, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    config = alert_yaml(tmp_path)
    run_tracked(config, tmp_path, titles(3))
    run_tracked(config, tmp_path, titles(3))
    assert webhook.requests == []


def test_a_down_webhook_never_loses_the_run_or_the_alert(tmp_path, webhook, capsys, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    config = alert_yaml(tmp_path, extra="  max_attempts: 1\n")
    run_tracked(config, tmp_path, titles(2))
    webhook.script = [500]
    assert run_tracked(config, tmp_path, titles(3)) == EXIT_ALERT_ERROR
    captured = capsys.readouterr()
    assert "could not be delivered" in captured.err and "re-sent on the next run" in captured.err
    assert URL_TOKEN not in captured.err + captured.out
    assert _json.loads((tmp_path / "out.json").read_text()) == titles(3)    # the data was still saved
    waiting = list((tmp_path / "outbox").glob("*.json"))
    assert len(waiting) == 1 and URL_TOKEN not in waiting[0].read_text()

    # Next run: the notebook sees no change, but the missed alert is delivered.
    webhook.requests.clear()
    assert run_tracked(config, tmp_path, titles(3)) == EXIT_OK
    assert "Re-sent 1 earlier alert(s)" in capsys.readouterr().out
    assert len(webhook.requests) == 1 and list((tmp_path / "outbox").glob("*.json")) == []


def test_a_rejected_webhook_is_not_hammered(tmp_path, webhook, capsys, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    config = alert_yaml(tmp_path)                                           # default: 3 attempts
    run_tracked(config, tmp_path, titles(2))
    webhook.script = [404]
    assert run_tracked(config, tmp_path, titles(3)) == EXIT_ALERT_ERROR
    assert len(webhook.requests) == 1                                       # a 404 is final: no retries
    assert "HTTP 404" in capsys.readouterr().err


def test_a_partial_run_keeps_its_own_exit_code_even_if_the_alert_also_fails(tmp_path, webhook, monkeypatch):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    config = alert_yaml(tmp_path, extra="  max_attempts: 1\n")
    run_tracked(config, tmp_path, titles(2))
    webhook.script = [500]
    bad = RunReport(pages_scraped=1, records_kept=2, failed_urls=["https://x/p2"])
    assert run_tracked(config, tmp_path, titles(2), report=bad) == EXIT_PARTIAL
    assert len(webhook.requests) == 1                                       # the problem alert was attempted


def test_generic_alerts_can_be_signed(tmp_path, webhook, monkeypatch):
    secret = "a-long-shared-secret-123"
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    monkeypatch.setenv("SHOP_ALERT_SECRET", secret)
    config = alert_yaml(tmp_path, fmt="generic", extra="  secret_env: SHOP_ALERT_SECRET\n")
    two_runs(config, tmp_path)
    headers, body = webhook.requests[0]["headers"], webhook.requests[0]["body"]
    expected = "sha256=" + _hmac.new(secret.encode(), headers[TIMESTAMP_HEADER].encode() + b"." + body,
                                     "sha256").hexdigest()
    assert headers[SIGNATURE_HEADER] == expected


def test_a_missing_signing_secret_fails_fast(tmp_path, capsys, monkeypatch, webhook):
    monkeypatch.setenv(HOOK_ENV, webhook.url)
    monkeypatch.delenv("SHOP_ALERT_SECRET", raising=False)
    config = alert_yaml(tmp_path, fmt="generic", extra="  secret_env: SHOP_ALERT_SECRET\n")
    assert run_tracked(config, tmp_path, titles(2)) == EXIT_CONFIG_ERROR
    assert "SHOP_ALERT_SECRET" in capsys.readouterr().err


def test_no_track_means_no_alerts_and_no_webhook_needed(tmp_path, monkeypatch):
    monkeypatch.delenv(HOOK_ENV, raising=False)
    assert run_tracked(alert_yaml(tmp_path), tmp_path, titles(2), extra_args=["--no-track"]) == EXIT_OK