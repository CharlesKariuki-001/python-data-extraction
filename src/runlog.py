"""
Run log: the robot's own diary of what happened, one line per site per fleet run.

Why it exists. The notebook (store.py) remembers the CLIENT'S website. This
log remembers the ROBOT: did every site run today, which ones failed, how
long ago did each last succeed? Those are the questions a freelancer must
answer before a client asks them.

The log is a plain text file in "JSON Lines" form: one small JSON object
per line, new lines added at the end. That format is used because
  * you can read it with your eyes (`tail data/runs.jsonl`),
  * adding a line never rewrites old ones, so a crash cannot damage history,
  * one broken line is skipped when reading and never blocks the rest.

This file only writes, reads and judges. It sends nothing.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# The states a site can be in, as `status` shows them.
HEALTHY, FAILING, STALE, NEVER_RUN, INVALID = "HEALTHY", "FAILING", "STALE", "NEVER RUN", "INVALID"


def parse_time(text) -> Optional[datetime]:
    """An ISO time as an aware UTC datetime, or None if it cannot be read."""
    try:
        moment = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


@dataclass(frozen=True)
class LogEntry:
    at: datetime            # when the site's run finished (UTC)
    config: str             # the config file's name without .yaml: the stable key of a site
    site: str               # the site's display name
    code: int               # the run's exit code (0 = fine)
    label: str              # OK / PARTIAL / ...
    seconds: float = 0.0
    detail: str = ""


# ------------------------------------------------------------------ writing

def make_record(result, at: datetime) -> dict:
    """One log line's content, from a fleet SiteResult."""
    return {
        "at": at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "config": result.path.stem,
        "site": result.name,
        "code": result.code,
        "label": result.label,
        "seconds": round(result.seconds, 1),
        "detail": result.detail,
    }


def append_records(path, records) -> None:
    """
    Add lines to the end of the log. Never rewrites old lines.
    If an earlier crash left a half-written last line, a line break is added
    first, so the new line cannot be glued onto the broken one.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    needs_break = False
    if path.exists() and path.stat().st_size > 0:
        with open(path, "rb") as f:
            f.seek(-1, 2)
            needs_break = f.read(1) != b"\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(("\n" if needs_break else "") + text)


# ------------------------------------------------------------------ reading

@dataclass
class LogRead:
    entries: list
    skipped: int = 0        # lines that could not be understood (ignored, never fatal)


def _entry_from(line: str) -> Optional[LogEntry]:
    try:
        data = json.loads(line)
        at = parse_time(data["at"])
        code = data["code"]
        config = data["config"]
        if at is None or isinstance(code, bool) or not isinstance(code, int):
            return None
        if not isinstance(config, str) or not config:
            return None
        return LogEntry(at=at, config=config, site=str(data.get("site") or config), code=code,
                        label=str(data.get("label") or ""), seconds=float(data.get("seconds") or 0),
                        detail=str(data.get("detail") or ""))
    except (ValueError, KeyError, TypeError):
        return None


def read_records(path) -> LogRead:
    """All understandable entries, oldest first. A missing file is simply an empty log."""
    path = Path(path)
    if not path.exists():
        return LogRead([], 0)
    # split on "\n" only: str.splitlines() would also cut at characters like U+2028 inside a value
    text = path.read_bytes().decode("utf-8", errors="replace")
    entries, skipped = [], 0
    for line in text.split("\n"):
        if not line.strip():
            continue
        entry = _entry_from(line)
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return LogRead(entries, skipped)


def _for_config(entries, config: str) -> list:
    """This site's entries in time order (file order breaks ties)."""
    mine = [(e.at, i, e) for i, e in enumerate(entries) if e.config == config]
    return [e for _, _, e in sorted(mine, key=lambda t: (t[0], t[1]))]


def latest_entry(entries, config: str) -> Optional[LogEntry]:
    mine = _for_config(entries, config)
    return mine[-1] if mine else None


def bad_streak(entries, config: str) -> int:
    """How many runs in a row, ending with the latest, did not finish cleanly."""
    streak = 0
    for entry in reversed(_for_config(entries, config)):
        if entry.code == 0:
            break
        streak += 1
    return streak


# ------------------------------------------------------------------ judging

def format_age(delta: timedelta) -> str:
    """A short human age: 'just now', '5 min', '3 h', '2 days'."""
    seconds = max(delta.total_seconds(), 0)
    if seconds < 60:
        return "under a minute"
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86400)} days"


@dataclass
class SiteStatus:
    config: str
    site: str
    state: str
    note: str                           # one readable line about it
    last: Optional[LogEntry] = None
    streak: int = 0

    @property
    def healthy(self) -> bool:
        return self.state == HEALTHY


def streak_text(streak: int) -> str:
    return f" ({streak} bad runs in a row)" if streak >= 2 else ""


def site_status(config: str, site: str, entries, now: datetime, max_age: timedelta) -> SiteStatus:
    """
    Judge one site from the log.

    NEVER RUN  nothing was ever recorded for it
    STALE      the last run is older than max_age: the robot may have stopped
               (the worst failure, because nothing raises an alarm by itself)
    FAILING    the last run did not finish cleanly
    HEALTHY    the last run is recent and clean
    """
    last = latest_entry(entries, config)
    if last is None:
        return SiteStatus(config, site, NEVER_RUN, "no run has been recorded yet")
    age = now - last.at
    streak = bad_streak(entries, config)
    if age > max_age:
        return SiteStatus(config, site, STALE,
                          f"no run for {format_age(age)} (the last one was {last.label or last.code})",
                          last, streak)
    if last.code != 0:
        note = f"{last.label or last.code} {format_age(age)} ago"
        if last.detail:
            note += f": {last.detail}"
        return SiteStatus(config, site, FAILING, note + streak_text(streak), last, streak)
    note = f"last run {format_age(age)} ago"
    if last.detail:
        note += f": {last.detail}"
    return SiteStatus(config, site, HEALTHY, note, last, 0)