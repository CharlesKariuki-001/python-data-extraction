import json
import sqlite3
from datetime import datetime, timedelta, timezone

from src.alerts import AlertSettings, escape_discord
from src.extractor import RunReport
from src.heartbeat import (
    LAST_CONTACT, build_heartbeat, check_heartbeat, gather_stats, mark_contact, read_clock,
    send_heartbeat_if_due,
)
from src.monitor import apply_run
from src.store import SCHEMA_VERSION, Store
from src.tracking import TrackingSettings

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
SETTINGS = TrackingSettings(site="shop", key_fields=("name",), watch_fields=("price",), price_fields=("price",))
OK = RunReport(pages_scraped=1)
BAD = RunReport(pages_scraped=1, failed_urls=["https://x/p2"])


def rec(name, price="$10.00"):
    return {"name": name, "price": price}


def beat(store, now=NOW, days=7, contacted=False, healthy=True, hold=False):
    return check_heartbeat(store, "shop", days, now, 5, contacted, healthy, hold)


# ---------- the notebook can keep small facts ----------

def test_meta_is_per_site_and_can_be_replaced():
    with Store(":memory:") as store:
        assert store.get_meta("shop", "k") is None
        store.set_meta("shop", "k", "1")
        store.set_meta("shop", "k", "2")
        store.set_meta("other", "k", "x")
        assert store.get_meta("shop", "k") == "2" and store.get_meta("other", "k") == "x"


def test_an_old_notebook_is_upgraded_without_losing_anything(tmp_path):
    path = tmp_path / "old.db"
    with Store(path) as store:
        apply_run(store, SETTINGS, [rec("A")], OK)
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE meta")
    raw.execute("PRAGMA user_version = 1")                          # exactly what a Phase 4 notebook looks like
    raw.commit()
    raw.close()
    with Store(path) as store:
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 2
        store.set_meta("shop", "k", "v")
        assert store.get_meta("shop", "k") == "v" and len(store.list_runs("shop")) == 1


def test_active_count_ignores_removed_items():
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec("A"), rec("B"), rec("C")], OK)
        apply_run(store, SETTINGS, [rec("A"), rec("B")], OK)
        assert store.active_count("shop") == 2 and store.active_count("other") == 0


# ---------- the clock ----------

def test_the_first_run_starts_the_clock_silently():
    with Store(":memory:") as store:
        assert beat(store) is None
        assert read_clock(store, "shop", NOW) == NOW


def test_nothing_is_sent_before_the_silence_is_long_enough_and_something_is_sent_after():
    with Store(":memory:") as store:
        beat(store)                                                 # start the clock
        assert beat(store, NOW + timedelta(days=6, hours=23)) is None
        alert = beat(store, NOW + timedelta(days=7))                # exactly 7 days: due
        assert alert is not None and alert.kind == "heartbeat" and alert.run_id == 5


def test_a_delivered_alert_resets_the_clock_so_no_heartbeat_follows_it():
    with Store(":memory:") as store:
        beat(store)
        assert beat(store, NOW + timedelta(days=6), contacted=True) is None
        assert beat(store, NOW + timedelta(days=12)) is None        # only 6 days since the alert
        assert beat(store, NOW + timedelta(days=13)) is not None


def test_no_heartbeat_on_a_day_that_is_not_healthy_and_it_is_sent_once_things_recover():
    with Store(":memory:") as store:
        beat(store)
        assert beat(store, NOW + timedelta(days=8), healthy=False) is None
        assert beat(store, NOW + timedelta(days=9)) is not None


def test_no_heartbeat_while_alerts_are_stuck_in_the_outbox():
    with Store(":memory:") as store:
        beat(store)
        assert beat(store, NOW + timedelta(days=8), hold=True) is None


def test_a_garbled_or_future_clock_restarts_instead_of_crashing_or_silencing_forever():
    with Store(":memory:") as store:
        store.set_meta("shop", LAST_CONTACT, "garbage")
        assert beat(store, NOW + timedelta(days=30)) is None        # restarted, not sent
        assert read_clock(store, "shop", NOW + timedelta(days=30)) == NOW + timedelta(days=30)
        store.set_meta("shop", LAST_CONTACT, "2030-01-01T00:00:00+00:00")
        assert beat(store, NOW) is None and read_clock(store, "shop", NOW) == NOW


def test_each_site_has_its_own_clock():
    with Store(":memory:") as store:
        beat(store)
        assert check_heartbeat(store, "other", 7, NOW + timedelta(days=8), 1, False, True, False) is None
        assert beat(store, NOW + timedelta(days=8)) is not None


# ---------- the message ----------

def test_stats_count_the_period_and_leave_the_baseline_out():
    with Store(":memory:") as store:
        clock = [datetime(2026, 11, 1, tzinfo=timezone.utc)]
        store._clock = lambda: clock[0]

        def run(records, report=OK, days=0):
            clock[0] += timedelta(days=days)
            return apply_run(store, SETTINGS, records, report)

        run([rec("A"), rec("B"), rec("C")])                         # baseline (Nov 1)
        run([rec("A", "$8.00"), rec("B"), rec("C"), rec("D")], days=10)     # Nov 11: 1 changed, 1 new
        run([rec("A", "$8.00"), rec("B"), rec("D")], BAD, days=1)           # Nov 12: incomplete
        run([rec("B"), rec("D")], days=1)                           # Nov 13: A and C removed
        stats = gather_stats(store, "shop", datetime(2026, 11, 5, tzinfo=timezone.utc))
    assert stats == {"checks": 3, "problem_checks": 1, "items": 2,
                     "new": 1, "changed": 1, "removed": 2, "returned": 0}
    # (The incomplete run on Nov 12 could not have reported "removed", so only Nov 13 counts: A and C.)


def test_the_first_run_is_never_counted_as_news_even_when_the_period_includes_it():
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec("A"), rec("B"), rec("C")], OK)                  # baseline: 3 "new" items
        apply_run(store, SETTINGS, [rec("A"), rec("B"), rec("C"), rec("D")], OK)        # one real new item
        stats = gather_stats(store, "shop", datetime(2000, 1, 1, tzinfo=timezone.utc))
    assert (stats["checks"], stats["new"], stats["items"]) == (2, 1, 4)


def test_the_message_is_plain_and_honest():
    stats = {"checks": 7, "problem_checks": 0, "items": 42, "new": 1, "changed": 2, "removed": 0, "returned": 0}
    alert = build_heartbeat("Shop A", 9, stats, datetime(2026, 11, 22, tzinfo=timezone.utc))
    assert alert.title == "✅ Shop A: still monitoring"
    assert alert.summary == ("Monitoring is running and nothing needs your attention. Since 2026-11-22: "
                             "7 check(s), 42 item(s) watched, 3 change(s) noticed.")
    stats["problem_checks"] = 2
    assert "2 check(s) had trouble and were reported." in build_heartbeat("S", 1, stats, NOW).summary


# ---------- sending ----------

def settings(url_format="slack", days=7):
    return AlertSettings(format=url_format, url_env="X", heartbeat_days=days, max_attempts=1)


class Sender:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def __call__(self, url, payload, secret=None, timeout=10.0, max_attempts=3):
        self.calls.append((url, payload, secret, timeout, max_attempts))
        return type("R", (), {"sent": self.ok, "error": "" if self.ok else "HTTP 500"})()


def send(db, now, sender, **kw):
    args = dict(contacted=False, healthy=True, hold=False)
    args.update(kw)
    return send_heartbeat_if_due(db, "shop", args.pop("settings", settings()), "https://hook.example/x", "sec",
                                 run_id=3, now=now, send=sender, **args)


def test_off_when_the_config_has_no_heartbeat(tmp_path):
    sender = Sender()
    assert send(tmp_path / "n.db", NOW, sender, settings=settings(days=None)).status == "off"
    assert sender.calls == [] and not (tmp_path / "n.db").exists()


def test_a_full_cycle_start_wait_send_then_wait_again(tmp_path):
    db, sender = tmp_path / "n.db", Sender()
    assert send(db, NOW, sender).status == "quiet"                                  # clock started
    assert send(db, NOW + timedelta(days=3), sender).status == "quiet"
    assert send(db, NOW + timedelta(days=7), sender).status == "sent"
    url, payload, secret, timeout, attempts = sender.calls[0]
    assert url == "https://hook.example/x" and secret == "sec" and attempts == 1
    assert "still monitoring" in json.dumps(payload, ensure_ascii=False)
    assert send(db, NOW + timedelta(days=8), sender).status == "quiet"              # the clock moved
    assert send(db, NOW + timedelta(days=14), sender).status == "sent" and len(sender.calls) == 2


def test_a_failed_heartbeat_leaves_the_clock_alone_so_the_next_run_tries_again(tmp_path):
    db = tmp_path / "n.db"
    send(db, NOW, Sender())
    failing = Sender(ok=False)
    outcome = send(db, NOW + timedelta(days=7), failing)
    assert (outcome.status, outcome.error) == ("failed", "HTTP 500")
    assert send(db, NOW + timedelta(days=8), Sender()).status == "sent"


def test_the_site_name_is_escaped_like_any_other_scraped_text(tmp_path):
    alert = build_heartbeat("@everyone <!channel>", 1,
                            {"checks": 1, "problem_checks": 0, "items": 1, "new": 0, "changed": 0,
                             "removed": 0, "returned": 0}, NOW)
    from src.alerts import format_alert
    slack = format_alert(alert, "slack")
    assert "<!channel>" not in slack["text"] and "&lt;!channel&gt;" in slack["text"]   # the parsed field
    assert slack["blocks"][0]["text"]["type"] == "plain_text"                          # Slack never parses this one
    discord = format_alert(alert, "discord")
    assert discord["allowed_mentions"] == {"parse": []} and escape_discord("@everyone") in discord["embeds"][0]["title"]
    generic = format_alert(alert, "generic")
    assert generic["event"] == "monitor.heartbeat" and generic["kind"] == "heartbeat"


def test_mark_contact_writes_a_readable_time():
    with Store(":memory:") as store:
        mark_contact(store, "shop", NOW)
        assert store.get_meta("shop", LAST_CONTACT) == "2026-11-29T12:00:00+00:00"