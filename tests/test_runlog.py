import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.runlog import (
    FAILING, HEALTHY, NEVER_RUN, STALE, LogEntry, append_records, bad_streak, format_age,
    latest_entry, make_record, parse_time, read_records, site_status,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(hours=36)


def result(stem="shop", name="Shop", code=0, detail="no changes", seconds=1.26):
    return SimpleNamespace(path=Path(f"clients/{stem}.yaml"), name=name, code=code,
                           label="OK" if code == 0 else "PARTIAL", seconds=seconds, detail=detail)


def entry(config="shop", hours_ago=1.0, code=0, detail="", label=None):
    return LogEntry(at=NOW - timedelta(hours=hours_ago), config=config, site=config, code=code,
                    label=label or ("OK" if code == 0 else "PARTIAL"), detail=detail)


# ---------- writing and reading ----------

def test_a_record_has_everything_status_needs():
    record = make_record(result(), NOW)
    assert record == {"at": "2026-11-29T12:00:00+00:00", "config": "shop", "site": "Shop", "code": 0,
                      "label": "OK", "seconds": 1.3, "detail": "no changes"}


def test_records_are_appended_one_per_line_and_old_lines_are_untouched(tmp_path):
    log = tmp_path / "deep" / "runs.jsonl"                          # the folder is created
    append_records(log, [make_record(result("a"), NOW)])
    first = log.read_text()
    append_records(log, [make_record(result("b"), NOW), make_record(result("c"), NOW)])
    assert log.read_text().startswith(first)
    assert [e.config for e in read_records(log).entries] == ["a", "b", "c"]


def test_a_missing_log_is_just_empty(tmp_path):
    read = read_records(tmp_path / "nope.jsonl")
    assert read.entries == [] and read.skipped == 0


def test_unicode_and_line_separators_in_details_survive(tmp_path):
    log = tmp_path / "runs.jsonl"
    detail = "Kettle → $80 \u2028 second line \n third ✅"
    append_records(log, [make_record(result(detail=detail), NOW), make_record(result("b"), NOW)])
    read = read_records(log)
    assert [e.detail for e in read.entries][0] == detail and len(read.entries) == 2 and read.skipped == 0
    assert len(log.read_text().strip().split("\n")) == 2            # still one line per record


def test_garbage_lines_are_skipped_and_counted_never_fatal(tmp_path):
    log = tmp_path / "runs.jsonl"
    good = json.dumps(make_record(result(), NOW))
    log.write_text("\n".join([
        good, "not json at all", "[1, 2]", "{}", '{"at": "yesterday", "config": "x", "code": 0}',
        '{"at": "2026-11-29T12:00:00+00:00", "config": "x", "code": "0"}',
        '{"at": "2026-11-29T12:00:00+00:00", "config": "x", "code": true}',
        '{"at": "2026-11-29T12:00:00+00:00", "config": "", "code": 0}', "", good]) + "\n")
    read = read_records(log)
    assert len(read.entries) == 2 and read.skipped == 7


def test_invalid_bytes_do_not_break_reading(tmp_path):
    log = tmp_path / "runs.jsonl"
    log.write_bytes(b"\xff\xfe garbage\n" + json.dumps(make_record(result(), NOW)).encode() + b"\n")
    read = read_records(log)
    assert len(read.entries) == 1 and read.skipped == 1


def test_a_half_written_last_line_does_not_swallow_the_next_record(tmp_path):
    log = tmp_path / "runs.jsonl"
    append_records(log, [make_record(result("a"), NOW)])
    with open(log, "a") as f:
        f.write('{"at": "2026-11-29T12:0')                          # a crash in the middle of a write
    append_records(log, [make_record(result("b"), NOW)])
    read = read_records(log)
    assert [e.config for e in read.entries] == ["a", "b"] and read.skipped == 1


def test_times_without_a_zone_are_read_as_utc():
    assert parse_time("2026-11-29T12:00:00") == NOW
    assert parse_time("2026-11-29T15:00:00+03:00") == NOW
    assert parse_time("garbage") is None and parse_time(None) is None


# ---------- one site's story ----------

def test_latest_entry_goes_by_time_not_by_position_in_the_file():
    entries = [entry(hours_ago=1, detail="newer"), entry(hours_ago=5, detail="older")]   # file order is wrong
    assert latest_entry(entries, "shop").detail == "newer"
    assert latest_entry(entries, "other") is None


def test_the_streak_counts_bad_runs_in_a_row_up_to_the_latest():
    entries = [entry(hours_ago=h, code=c) for h, c in [(10, 3), (9, 0), (8, 3), (7, 3), (6, 7)]]
    assert bad_streak(entries, "shop") == 3
    assert bad_streak(entries + [entry(hours_ago=1, code=0)], "shop") == 0
    assert bad_streak(entries, "other") == 0
    assert bad_streak([entry(config="other", code=3)] + entries[:1], "shop") == 1     # other sites do not count


# ---------- status ----------

def test_a_recent_clean_run_is_healthy():
    status = site_status("shop", "Shop", [entry(hours_ago=2, detail="1 changed")], NOW, DAY)
    assert status.state == HEALTHY and status.healthy
    assert status.note == "last run 2 h ago: 1 changed"


def test_a_recent_bad_run_is_failing_and_says_for_how_long():
    entries = [entry(hours_ago=h, code=3, detail="some pages could not be loaded") for h in (30, 20, 1)]
    status = site_status("shop", "Shop", entries, NOW, DAY)
    assert status.state == FAILING and status.streak == 3
    assert status.note == "PARTIAL 1 h ago: some pages could not be loaded (3 bad runs in a row)"


def test_one_bad_run_does_not_say_in_a_row():
    assert "in a row" not in site_status("shop", "Shop", [entry(code=3)], NOW, DAY).note


def test_no_run_for_too_long_is_stale_even_if_the_last_run_was_clean():
    status = site_status("shop", "Shop", [entry(hours_ago=72)], NOW, DAY)
    assert status.state == STALE and not status.healthy
    assert status.note == "no run for 3 days (the last one was OK)"


def test_the_stale_boundary_is_exact():
    assert site_status("shop", "S", [entry(hours_ago=36)], NOW, DAY).state == HEALTHY
    assert site_status("shop", "S", [entry(hours_ago=36.01)], NOW, DAY).state == STALE


def test_stale_beats_failing_because_old_news_is_not_the_story():
    assert site_status("shop", "S", [entry(hours_ago=100, code=3)], NOW, DAY).state == STALE


def test_a_site_with_no_entries_never_ran():
    status = site_status("shop", "Shop", [entry(config="other")], NOW, DAY)
    assert status.state == NEVER_RUN and status.last is None


def test_a_time_in_the_future_after_a_clock_change_is_not_stale():
    assert site_status("shop", "S", [entry(hours_ago=-5)], NOW, DAY).state == HEALTHY


@pytest.mark.parametrize("delta, text", [
    (timedelta(seconds=10), "under a minute"), (timedelta(minutes=5), "5 min"),
    (timedelta(minutes=59, seconds=59), "59 min"), (timedelta(hours=1), "1 h"),
    (timedelta(hours=47), "47 h"), (timedelta(hours=48), "2 days"), (timedelta(days=10), "10 days"),
    (timedelta(hours=-3), "under a minute")])
def test_ages_read_naturally(delta, text):
    assert format_age(delta) == text