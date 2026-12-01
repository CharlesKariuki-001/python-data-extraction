"""
On-call: tell the FREELANCER (you), not the client, when the robot needs you.

Client alerts say "the website changed". On-call alerts say "the robot is in
trouble": a site keeps failing, a config broke, or a site has not run for
days. These go to your own private channel, set by --ops-webhook-env.

Rules:
  * The flag takes the NAME of an environment variable, never the URL. A URL
    typed on a command line lands in shell history and process lists.
  * Nothing is sent on a good day. Trouble only.
  * It is sent once per fleet run or status check, and it is never queued:
    the next run sends a fresh, true picture instead of an old one.
  * Failing to deliver it never changes the fleet's exit code. The trouble
    itself already did.
"""
from __future__ import annotations

import re

from src.alerts import Alert, format_alert
from src.notifier import NotifyError, load_webhook_url, send_webhook
from src.runlog import bad_streak, streak_text

MAX_LINES = 15
LINE_LIMIT = 300
OPS_FORMATS = ("slack", "discord", "generic")


def env_url(flag: str, env_name: str, environ=None) -> str:
    """A URL from the environment. Refuses a URL typed where a NAME belongs."""
    if "://" in env_name or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", env_name):
        raise NotifyError(
            f"{flag} must be the NAME of an environment variable (like OPS_WEBHOOK), "
            "not the URL itself. A URL typed on the command line stays in your shell history.")
    return load_webhook_url(env_name, environ)


def ops_url(env_name: str, environ=None) -> str:
    """The on-call webhook URL."""
    return env_url("--ops-webhook-env", env_name, environ)


def ping_url(env_name: str, environ=None) -> str:
    """The dead-man's-switch URL (a service such as healthchecks.io that alarms when pings STOP)."""
    return env_url("--ping-env", env_name, environ)


def send_ping(url: str, sites: int, attention: int, timeout: float = 10.0, attempts: int = 3,
              send=send_webhook):
    """Say "the robot finished a run". Sent whatever the sites' results were: sites in trouble are
    the on-call alert's job; this only proves the robot itself is alive."""
    return send(url, {"event": "monitor.ping", "sites": sites, "attention": attention},
                timeout=timeout, max_attempts=attempts)


def _clip(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= LINE_LIMIT else text[:LINE_LIMIT - 1] + "…"


def lines_from_results(results, entries) -> list:
    """One line per site that needs attention, with how long it has been failing."""
    return [_clip(f"{r.name}: {r.label}: {r.detail}{streak_text(bad_streak(entries, r.path.stem))}")
            for r in results if r.code != 0]


def lines_from_status(rows) -> list:
    return [_clip(f"{row.site}: {row.state}: {row.note}") for row in rows if not row.healthy]


def build_ops_alert(headline: str, summary: str, lines) -> Alert:
    lines = list(lines)
    shown = lines[:MAX_LINES]
    if len(lines) > MAX_LINES:
        shown.append(f"…and {len(lines) - MAX_LINES} more")
    return Alert(kind="problem", site="monitoring", run_id=0, title=headline, summary=summary,
                 problems=tuple(shown), sections=(),
                 counts={"new": 0, "changed": 0, "removed": 0, "returned": 0, "held_back_removals": 0})


def send_ops_alert(alert: Alert, fmt: str, url: str, timeout: float = 10.0, attempts: int = 3,
                   send=send_webhook):
    """Send it once (with the normal retries for temporary trouble). Returns the SendResult."""
    payload = format_alert(alert, fmt)
    if fmt == "generic":
        payload["event"] = "monitor.fleet"
    return send(url, payload, timeout=timeout, max_attempts=attempts)
