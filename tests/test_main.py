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