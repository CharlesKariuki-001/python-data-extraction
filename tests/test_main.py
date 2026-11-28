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