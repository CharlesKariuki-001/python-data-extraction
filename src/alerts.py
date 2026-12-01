
"""
Alerts: decide WHEN to tell the client something, and WHAT the message says.

This file only builds messages. It sends nothing and touches no network
(sending is the next step), so everything here is easy to test.

The input is the plain "changes" dictionary from monitor.changes_to_dict().

When is an alert worth sending? The notify_on setting picks from:
    changes   something is new, changed, removed or returned
    problems  the run looks untrustworthy (suspicious drop, incomplete scrape)
    baseline  the very first run: "monitoring started, N items remembered"
A quiet day sends nothing. People mute channels that talk every day.

Scraped text is UNTRUSTED. A product called "<!channel>" or "@everyone"
could ping a whole chat room, and "[click](http://evil)" could plant a
phishing link inside your alert. Every scraped value is neutralised for
the chat service it is going to (see escape_slack and escape_discord).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

ALERT_FORMATS = ("slack", "discord", "generic")
ALERT_TRIGGERS = ("changes", "problems", "baseline")

# Limits of the chat services. We stay safely below each of them.
SLACK_HEADER_LIMIT = 150
SLACK_SECTION_LIMIT = 2900          # Slack allows 3000 per text block
DISCORD_TITLE_LIMIT = 250           # Discord allows 256
DISCORD_DESCRIPTION_LIMIT = 4000    # Discord allows 4096
ITEM_TEXT_LIMIT = 300

COLOR_PROBLEM = 0xE74C3C            # red
COLOR_CHANGES = 0x2ECC71            # green
COLOR_BASELINE = 0x3498DB           # blue

SECTION_ORDER = (
    ("changed", "Changed"),
    ("new", "New"),
    ("removed", "Removed"),
    ("returned", "Returned"),
)


@dataclass(frozen=True)
class AlertSettings:
    format: str = "generic"
    url_env: str = ""                       # the NAME of the environment variable holding the URL
    notify_on: tuple = ("changes", "problems")
    max_items: int = 10                     # items listed per section; the rest become "and N more"
    secret_env: str = ""                    # NAME of the variable holding the signing secret (generic only)
    timeout_seconds: float = 10.0           # per network step; a hung server cannot hang the robot
    max_attempts: int = 3                   # tries per message when the trouble looks temporary
    heartbeat_days: Optional[int] = None    # tell the client "still running" after this many silent days


@dataclass(frozen=True)
class AlertItem:
    label: str
    text: str                               # one readable line (not yet escaped)
    changes: tuple = ()                     # dicts: field, old, new, percent
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class AlertSection:
    key: str
    heading: str
    total: int
    items: tuple

    @property
    def hidden(self) -> int:
        return self.total - len(self.items)


@dataclass(frozen=True)
class Alert:
    kind: str                               # "changes", "problem", "baseline" or "heartbeat"
    site: str
    run_id: int
    title: str
    summary: str
    problems: tuple
    sections: tuple
    counts: dict


# ---------------------------------------------------------------- helpers

def _clip(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _clean(value) -> str:
    """One line of plain text: no line breaks, extra spaces collapsed."""
    return " ".join(str(value).split()) if value is not None else ""


def _shown(value) -> str:
    return _clean(value) or "(empty)"


def _percent_text(percent) -> str:
    return "" if percent is None else f" ({percent:+.1f}%)"


def _details(record: dict, fields) -> dict:
    return {
        f: _clean(record.get(f))
        for f in fields
        if _clean(record.get(f))
    }


def _glance(label: str, details: dict) -> str:
    if not details:
        return label
    return f"{label} ({', '.join(f'{k}: {v}' for k, v in details.items())})"


def _change_dicts(item: dict) -> tuple:
    return tuple(item["changes"])


def _item_text(kind: str, item: dict, details: dict) -> str:
    label = _clean(item["label"])

    if kind in ("changed", "returned") and item["changes"]:
        parts = [
            f"{c['field']} {_shown(c['old'])} → {_shown(c['new'])}{_percent_text(c['percent'])}"
            for c in item["changes"]
        ]
        return _clip(f"{label}: " + "; ".join(parts), ITEM_TEXT_LIMIT)

    return _clip(_glance(label, details), ITEM_TEXT_LIMIT)


def _biggest_drop_first(items):
    """Price drops lead the list; items with no percentage go last."""

    def key(item):
        percents = [
            c["percent"]
            for c in item["changes"]
            if c["percent"] is not None
        ]
        return min(percents) if percents else float("inf")

    return sorted(items, key=key)


def _problems(changes: dict) -> list:
    problems = []

    if changes["suspicious"] and changes["baseline"]:
        problems.append(
            f"Monitoring could not start: {changes['suspicious_reason']}. "
            "Check the page address and the selectors."
        )

    elif changes["suspicious"]:
        problems.append(
            f"Removals were held back: {changes['suspicious_reason']}. "
            "Check the site and the selectors."
        )

    if not changes["scrape_complete"]:
        problems.append(
            "Some pages could not be loaded, so removals were not checked."
        )

    return problems


def _news_summary(counts: dict) -> str:
    parts = [
        f"{counts[k]} {k}"
        for k in ("changed", "new", "removed", "returned")
        if counts[k]
    ]
    return " · ".join(parts)


# ------------------------------------------------------------- the decision

def build_alert(
    changes: dict,
    settings: AlertSettings,
    glance_fields=(),
) -> Optional[Alert]:
    """
    Decide whether this run deserves an alert and build it. None = stay quiet.

    changes:       monitor.changes_to_dict(...) output
    glance_fields: fields to show beside new and removed items (e.g. price)
    """
    triggers = set(settings.notify_on)
    counts = changes["counts"]
    baseline = changes["baseline"]

    # On the first run everything is "new", which is not news.
    has_news = (
        (not baseline)
        and any(
            counts[k]
            for k in ("new", "changed", "removed", "returned")
        )
    )

    include_news = has_news and "changes" in triggers
    problems = _problems(changes) if "problems" in triggers else []
    announce_baseline = baseline and "baseline" in triggers

    if not (include_news or problems or announce_baseline):
        return None

    sections = []

    if include_news:
        for key, heading in SECTION_ORDER:
            source = changes[key]

            if not source:
                continue

            ordered = (
                _biggest_drop_first(source)
                if key == "changed"
                else source
            )

            shown = []

            for item in ordered[:settings.max_items]:
                details = (
                    _details(item["record"], glance_fields)
                    if key in ("new", "removed")
                    else {}
                )

                shown.append(
                    AlertItem(
                        _clean(item["label"]),
                        _item_text(key, item, details),
                        _change_dicts(item),
                        details,
                    )
                )

            sections.append(
                AlertSection(
                    key,
                    heading,
                    len(source),
                    tuple(shown),
                )
            )

    site = changes["site"]

    if problems:
        kind, title = "problem", f"⚠️ {site}: needs attention"
        summary = (
            _news_summary(counts)
            if include_news
            else "A problem was detected. No changes were reported for this run."
        )

    elif include_news:
        kind, title = "changes", f"{site}: changes detected"
        summary = _news_summary(counts)

    else:
        kind, title = "baseline", f"✅ {site}: monitoring started"
        summary = (
            f"{counts['new']} item(s) remembered as the starting point. "
            "You will be told when something changes."
        )

    return Alert(
        kind,
        site,
        changes["run_id"],
        title,
        summary,
        tuple(problems),
        tuple(sections),
        dict(counts),
    )


# ----------------------------------------------------------- escaping text

def escape_slack(text) -> str:
    """Slack treats & < > as control characters. <!channel> would ping everyone."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# An invisible character. Placed after "@", it stops Discord from seeing a mention.
ZERO_WIDTH_SPACE = "\u200b"

_DISCORD_MARKDOWN = re.compile(r"([\\*_~`|>\[\]])")


def escape_discord(text) -> str:
    """
    Stop scraped text from pinging people or becoming formatting and links.
    A zero-width space after @ defuses @everyone, @here and <@123> mentions.
    Backslashes defuse markdown, including [text](url) links.
    """
    return _DISCORD_MARKDOWN.sub(
        r"\\\1",
        str(text),
    ).replace("@", "@" + ZERO_WIDTH_SPACE)


# --------------------------------------------------------------- formatters

def _bullet_lines(section: AlertSection, escape) -> list:
    lines = [
        f"• {escape(item.text)}"
        for item in section.items
    ]

    if section.hidden:
        lines.append(f"…and {section.hidden} more")

    return lines


def format_slack(alert: Alert) -> dict:
    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": _clip(alert.title, SLACK_HEADER_LIMIT),
                "emoji": True,
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": _clip(
                    escape_slack(alert.summary),
                    SLACK_SECTION_LIMIT,
                ),
            },
        },
    ]

    if alert.problems:
        text = (
            "*Needs attention*\n"
            + "\n".join(
                f"• {escape_slack(p)}"
                for p in alert.problems
            )
        )

        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _clip(text, SLACK_SECTION_LIMIT),
                },
            }
        )

    for section in alert.sections:
        text = (
            f"*{section.heading} ({section.total})*\n"
            + "\n".join(_bullet_lines(section, escape_slack))
        )

        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _clip(text, SLACK_SECTION_LIMIT),
                },
            }
        )

    return {
        "text": escape_slack(f"{alert.title}: {alert.summary}"),
        "blocks": blocks,
    }


def format_discord(alert: Alert) -> dict:
    parts = [escape_discord(alert.summary)]

    if alert.problems:
        parts.append(
            "**Needs attention**\n"
            + "\n".join(
                f"• {escape_discord(p)}"
                for p in alert.problems
            )
        )

    for section in alert.sections:
        parts.append(
            f"**{section.heading} ({section.total})**\n"
            + "\n".join(_bullet_lines(section, escape_discord))
        )

    color = {
        "problem": COLOR_PROBLEM,
        "changes": COLOR_CHANGES,
        "baseline": COLOR_BASELINE,
        "heartbeat": COLOR_BASELINE,
    }[alert.kind]

    return {
        "allowed_mentions": {
            "parse": [],
        },  # nothing in this message may ping anyone
        "embeds": [
            {
                "title": _clip(
                    escape_discord(alert.title),
                    DISCORD_TITLE_LIMIT,
                ),
                "description": _clip(
                    "\n\n".join(parts),
                    DISCORD_DESCRIPTION_LIMIT,
                ),
                "color": color,
                **(
                    {"footer": {"text": f"Run {alert.run_id}"}}
                    if alert.run_id
                    else {}
                ),
            }
        ],
    }


def format_generic(alert: Alert) -> dict:
    """A plain, stable JSON shape for Zapier, n8n, or your own server."""
    return {
        "event": (
            "monitor.heartbeat"
            if alert.kind == "heartbeat"
            else "monitor.run"
        ),
        "kind": alert.kind,
        "site": alert.site,
        "run_id": alert.run_id,
        "title": alert.title,
        "summary": alert.summary,
        "problems": list(alert.problems),
        "counts": alert.counts,
        "items": {
            s.key: [
                {
                    "label": i.label,
                    "text": i.text,
                    "changes": list(i.changes),
                    "details": i.details,
                }
                for i in s.items
            ]
            for s in alert.sections
        },
        "not_listed": {
            s.key: s.hidden
            for s in alert.sections
            if s.hidden
        },
    }


_FORMATTERS = {
    "slack": format_slack,
    "discord": format_discord,
    "generic": format_generic,
}


def format_alert(alert: Alert, fmt: str) -> dict:
    try:
        return _FORMATTERS[fmt](alert)
    except KeyError:
        raise ValueError(
            f"Unknown alert format {fmt!r}. Supported: {list(ALERT_FORMATS)}"
        ) from None
