"""
A first run that finds NOTHING must not pass as healthy.

Found while testing a real config whose selector matched nothing: the run said "OK, first run: 0 items
remembered", exited 0, and would have kept saying so forever, because with nothing in the notebook every
run is a "first run". A monitor that is silently blind looks exactly like a monitor with nothing to report.
"""
from src.alerts import build_alert
from src.monitor import EMPTY_FIRST_RUN, apply_run, changes_to_dict, format_report
from src.alerts import AlertSettings
from src.store import Store
from tests.test_main import EXIT_OK, EXIT_SUSPICIOUS, run_tracked, titles, tracked_yaml
from tests.test_monitor import OK, names, settings

ALERTS = AlertSettings(format="slack", url_env="X", notify_on=("changes", "problems", "baseline"))


def test_an_empty_first_run_is_suspicious():
    with Store(":memory:") as store:
        out = apply_run(store, settings(), [], OK)
    assert out.baseline and out.suspicious
    assert out.suspicious_reason == EMPTY_FIRST_RUN


def test_a_first_run_with_items_is_still_fine():
    with Store(":memory:") as store:
        out = apply_run(store, settings(), names(3), OK)
    assert out.baseline and not out.suspicious


def test_the_next_run_is_still_a_first_run_until_something_is_found():
    with Store(":memory:") as store:
        assert apply_run(store, settings(), [], OK).suspicious
        again = apply_run(store, settings(), [], OK)
        assert again.baseline and again.suspicious
        good = apply_run(store, settings(), names(3), OK)
        assert good.baseline and not good.suspicious
        later = apply_run(store, settings(), names(3), OK)
        assert not later.baseline and not later.suspicious


def test_the_empty_run_is_recorded_as_not_complete():
    with Store(":memory:") as store:
        apply_run(store, settings(), [], OK)
        assert store.list_runs("shop", 5)[0]["complete"] in (0, False)


def test_the_report_tells_you_what_to_fix_and_does_not_talk_about_removals():
    with Store(":memory:") as store:
        text = format_report(apply_run(store, settings(), [], OK), settings())
    assert "found no items at all" in text
    assert "removals held back" not in text
    assert "still a 'first run'" in text


def test_the_alert_says_monitoring_could_not_start():
    with Store(":memory:") as store:
        out = apply_run(store, settings(), [], OK)
    alert = build_alert(changes_to_dict(out, settings()), ALERTS)
    assert alert is not None and alert.kind == "problem"
    assert any("Monitoring could not start" in p for p in alert.problems)
    assert not any("Removals were held back" in p for p in alert.problems)


def test_a_normal_first_run_announces_the_start_not_a_problem():
    with Store(":memory:") as store:
        out = apply_run(store, settings(), names(3), OK)
    alert = build_alert(changes_to_dict(out, settings()), ALERTS)
    assert alert.kind == "baseline" and not alert.problems


def test_the_command_exits_four_on_an_empty_first_run(tmp_path, capsys):
    config, _ = tracked_yaml(tmp_path)
    assert run_tracked(config, tmp_path, []) == EXIT_SUSPICIOUS
    assert "found no items at all" in capsys.readouterr().out


def test_the_command_exits_zero_once_items_are_found(tmp_path):
    config, _ = tracked_yaml(tmp_path)
    assert run_tracked(config, tmp_path, []) == EXIT_SUSPICIOUS
    assert run_tracked(config, tmp_path, titles(3)) == EXIT_OK