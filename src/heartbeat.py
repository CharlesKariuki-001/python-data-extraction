"""
Heartbeat: a calm "still running" message for clients, so silence is not scary.

The problem. Alerts only speak when something changes. After three quiet
weeks a client starts to wonder: is the robot working, or dead? A short
weekly message answers that before they have to ask.

The rules (each one is tested):

  * The clock is "when did the client last hear from us". Any delivered
    alert or heartbeat resets it. A client who got a price-drop alert
    yesterday does not also need a "still running" note today.
  * The very first run starts the clock silently. (No message on day one.)
  * A heartbeat is sent only after `heartbeat_days` of silence...
  * ...and only if THIS run was clean. The robot never says "all is well"
    on the day it is not. It waits, and says so once things are healthy.
  * It is not sent while earlier alerts are still stuck in the outbox: the
    webhook is down, and hammering it helps nobody.
  * A heartbeat is never queued for later. A week-old "all is well" is
    worse than nothing. If it fails, the clock stays put, so the next run
    simply tries again.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from src.alerts import Alert, format_alert
from src.notifier import send_webhook
from src.runlog import parse_time
from src.store import Store

LAST_CONTACT = "last_contact"
KINDS = ("new", "changed", "removed", "returned")


@dataclass
class HeartbeatOutcome:
    status: str                 # "off", "quiet", "sent" or "failed"
    error: str = ""


# ---------------------------------------------------------------- the clock

def _stamp(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def read_clock(store: Store, site: str, now: datetime) -> Optional[datetime]:
    """
    When the client last heard from us, or None when the clock was never
    started. Nonsense (unreadable text, or a time in the future after a clock
    change) counts as "never started", so a bad value can never silence the
    heartbeat forever or crash a run.
    """
    last = parse_time(store.get_meta(site, LAST_CONTACT))
    return None if last is None or last > now else last


def mark_contact(store: Store, site: str, now: datetime) -> None:
    store.set_meta(site, LAST_CONTACT, _stamp(now))


# ------------------------------------------------------------------ message

def gather_stats(store: Store, site: str, since: datetime) -> dict:
    """What happened since the client last heard from us. The baseline run is not 'news'."""
    stats = {"checks": 0, "problem_checks": 0, "items": store.active_count(site),
             **{kind: 0 for kind in KINDS}}
    for run in store.list_runs(site, limit=5000):
        started = parse_time(run["started_at"])
        if started is None or started < since:
            continue
        stats["checks"] += 1
        stats["problem_checks"] += 0 if run["complete"] else 1
        if not run["baseline"]:
            for kind in KINDS:
                stats[kind] += run[kind]
    return stats


def build_heartbeat(site: str, run_id: int, stats: dict, since: datetime) -> Alert:
    changes = sum(stats[kind] for kind in KINDS)
    summary = (f"Monitoring is running and nothing needs your attention. Since "
               f"{since.strftime('%Y-%m-%d')}: {stats['checks']} check(s), "
               f"{stats['items']} item(s) watched, {changes} change(s) noticed.")
    if stats["problem_checks"]:
        summary += f" {stats['problem_checks']} check(s) had trouble and were reported."
    counts = {kind: stats[kind] for kind in KINDS}
    counts["held_back_removals"] = 0
    return Alert(kind="heartbeat", site=site, run_id=run_id, title=f"✅ {site}: still monitoring",
                 summary=summary, problems=(), sections=(), counts=counts)


# ----------------------------------------------------------------- decision

def check_heartbeat(store: Store, site: str, days: int, now: datetime, run_id: int,
                    contacted: bool, healthy: bool, hold: bool) -> Optional[Alert]:
    """
    Keep the clock up to date and return a heartbeat if one is due (else None).

    contacted: the client heard from us during this run (an alert went out)
    healthy:   this run finished clean (complete, nothing suspicious)
    hold:      delivery trouble: an alert failed or is waiting in the outbox
    """
    last = read_clock(store, site, now)
    if contacted or last is None:
        mark_contact(store, site, now)          # first run, or we just spoke: (re)start the clock
        return None
    if not healthy or hold:
        return None
    if now - last < timedelta(days=days):
        return None
    return build_heartbeat(site, run_id, gather_stats(store, site, last), last)


def send_heartbeat_if_due(database, site: str, settings, url: str, secret, run_id: int,
                          contacted: bool, healthy: bool, hold: bool, now: datetime,
                          send=send_webhook) -> HeartbeatOutcome:
    """Open the notebook, decide, send, and move the clock only if the message really went out."""
    if not settings.heartbeat_days:
        return HeartbeatOutcome("off")
    with Store(database) as store:
        alert = check_heartbeat(store, site, settings.heartbeat_days, now, run_id,
                                contacted, healthy, hold)
        if alert is None:
            return HeartbeatOutcome("quiet")
        result = send(url, format_alert(alert, settings.format), secret=secret or None,
                      timeout=settings.timeout_seconds, max_attempts=settings.max_attempts)
        if result.sent:
            mark_contact(store, site, now)
            return HeartbeatOutcome("sent")
        return HeartbeatOutcome("failed", result.error)