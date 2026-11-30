import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.notifier import NotifyError
from src.oncall import MAX_LINES, build_ops_alert, lines_from_results, lines_from_status, ops_url, send_ops_alert
from src.runlog import FAILING, HEALTHY, LogEntry, SiteStatus

NOW = datetime(2026, 11, 29, tzinfo=timezone.utc)


def res(stem, name, code, label, detail):
    return SimpleNamespace(path=Path(f"{stem}.yaml"), name=name, code=code, label=label, detail=detail)


def test_only_sites_in_trouble_get_a_line_and_streaks_are_shown():
    log = [LogEntry(NOW, "b", "B", 3, "PARTIAL")] * 3
    lines = lines_from_results([res("a", "Shop A", 0, "OK", "fine"),
                                res("b", "Shop B", 3, "PARTIAL", "some pages could not be loaded")], log)
    assert lines == ["Shop B: PARTIAL: some pages could not be loaded (3 bad runs in a row)"]


def test_status_lines_skip_healthy_sites():
    rows = [SiteStatus("a", "A", HEALTHY, "fine"), SiteStatus("b", "B", FAILING, "PARTIAL 1 h ago")]
    assert lines_from_status(rows) == ["B: FAILING: PARTIAL 1 h ago"]


def test_long_text_is_clipped_and_line_breaks_removed():
    [line] = lines_from_results([res("a", "A", 9, "CRASHED", "x" * 1000 + "\nsecond")], [])
    assert len(line) <= 300 and "\n" not in line


def test_the_list_is_capped_with_a_count_of_the_rest():
    alert = build_ops_alert("h", "s", [f"site {i}" for i in range(MAX_LINES + 5)])
    assert len(alert.problems) == MAX_LINES + 1 and alert.problems[-1] == "…and 5 more"


def test_slack_text_from_a_broken_site_cannot_ping_the_channel():
    alert = build_ops_alert("⚠️ Monitoring: 1 of 1", "s", ["<!channel> shop: CRASHED"])
    sent = []
    send_ops_alert(alert, "slack", "https://x.example/h", send=lambda *a, **k: sent.append(a[1]) or "r")
    assert "<!channel>" not in json.dumps(sent[0]["blocks"][2]) and "&lt;!channel&gt;" in json.dumps(sent[0])


def test_discord_forbids_mentions_and_has_no_run_footer():
    sent = []
    send_ops_alert(build_ops_alert("h", "s", ["@everyone"]), "discord", "https://x.example/h",
                   send=lambda *a, **k: sent.append(a[1]))
    assert sent[0]["allowed_mentions"] == {"parse": []} and "footer" not in sent[0]["embeds"][0]


def test_generic_payload_is_marked_as_a_fleet_event():
    sent = []
    send_ops_alert(build_ops_alert("h", "s", ["a"]), "generic", "https://x.example/h",
                   send=lambda *a, **k: sent.append(a[1]))
    assert sent[0]["event"] == "monitor.fleet" and sent[0]["problems"] == ["a"]


def test_the_flag_takes_a_name_never_a_url_and_the_error_does_not_echo_it():
    secret_url = "https://hooks.slack.com/services/T0/B0/TOKEN123"
    with pytest.raises(NotifyError) as error:
        ops_url(secret_url)
    assert "TOKEN123" not in str(error.value) and "NAME" in str(error.value)
    for bad in ("lower_case", "1ABC", "A B", ""):
        with pytest.raises(NotifyError):
            ops_url(bad)


def test_a_missing_variable_and_a_good_one():
    with pytest.raises(NotifyError):
        ops_url("OPS_HOOK", environ={})
    assert ops_url("OPS_HOOK", environ={"OPS_HOOK": "https://hooks.slack.com/services/x"}).startswith("https://")