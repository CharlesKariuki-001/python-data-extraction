
"""
Monitor: connects the brain (changes.py) to the notebook (store.py).

One call, apply_run(), does a whole tracked run:
   1. read what the notebook remembers
   2. work out what changed (the brain)
   3. decide whether the run looks trustworthy
   4. save everything in ONE all-or-nothing transaction

It also turns the result into a readable text report, and into a plain
dictionary (for a JSON file now, and for webhooks and Excel in Phase 4).

Three safety rules protect the client's trust:
   * First run = baseline. We remember the items but do not shout "500 new
     items!". Changes are reported from the second run onward.
   * Incomplete run = no removals (rule lives in changes.py).
   * Suspicious run = no removals. If most of the items vanish at once, or
     the site suddenly shows nothing, a broken selector or a blocked robot
     is far more likely than a real sell-out. We hold the removals back
     and say so loudly. Nothing is lost: the items stay "active" in the
     notebook, so the next normal run reports any real removals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from src.changes import ChangeSet, detect_changes, iter_events
from src.tracking import TrackingSettings


# A first run that finds nothing is not a starting point, it is a mistake
# (a wrong address or selector).
EMPTY_FIRST_RUN = (
    "the first run found no items at all, so nothing was remembered "
    "(the page address or a selector probably matches nothing)"
)

# The percentage guard only makes sense with a decent number of items.
# (Losing 1 of 2 items is 50%, but that is normal for a tiny catalogue.)
MIN_ITEMS_FOR_PERCENT_GUARD = 5


@dataclass
class MonitorOutcome:
    run_id: int
    baseline: bool                      # True on the very first run for this site
    change_set: ChangeSet
    scrape_complete: bool               # did the scrape reach every page?
    suspicious_reason: Optional[str] = None
    held_back: list = field(default_factory=list)   # removals NOT applied

    @property
    def suspicious(self) -> bool:
        return self.suspicious_reason is not None


def check_suspicious(
    change_set: ChangeSet,
    settings: TrackingSettings
) -> Optional[str]:
    """
    Return a reason if this run's removals look like a broken scrape
    rather than real removals, otherwise None.
    """
    if settings.max_removed_percent >= 100:      # the owner switched the guard off
        return None

    if not change_set.removals_checked:          # incomplete run: nothing is removed anyway
        return None

    active = change_set.previously_active

    if active == 0:
        return None

    if not change_set.seen:
        return (
            f"the site returned no usable items, but {active} item(s) "
            "were being tracked"
        )

    removed = len(change_set.removed)
    percent = removed / active * 100

    if (
        active >= MIN_ITEMS_FOR_PERCENT_GUARD
        and percent > settings.max_removed_percent
    ):
        return (
            f"{removed} of {active} tracked items ({percent:.0f}%) vanished at once, "
            f"more than the allowed {settings.max_removed_percent:g}%"
        )

    return None


def apply_run(
    store,
    settings: TrackingSettings,
    records,
    report
) -> MonitorOutcome:
    """
    Compare this run with the notebook and save the result.

    records: today's cleaned records
    report:  the extractor's RunReport (uses .complete and .pages_scraped)

    Everything is saved inside one transaction: if anything fails half-way,
    the notebook is left exactly as it was.
    """
    with store.transaction():
        stored = store.get_items(settings.site, include_removed=True)
        baseline = not stored
        run_id = store.start_run(settings.site)

        change_set = detect_changes(
            records,
            stored,
            settings,
            run_complete=report.complete
        )

        # An empty first run is suspicious, not a valid starting point.
        # Normal later runs use the existing suspicious-removal checks.
        if baseline:
            reason = None if change_set.seen else EMPTY_FIRST_RUN
        else:
            reason = check_suspicious(change_set, settings)

        held_back = []

        if reason:
            held_back = change_set.removed
            change_set.removed = []

        # Remember every item we saw, exactly as it looks now.
        for key, record in change_set.seen.items():
            store.upsert_item(settings.site, key, record, run_id)

        # The diary. The baseline run records no events: everything would
        # be "new", which is noise, not news.
        if not baseline:
            for key, event_type, fld, old, new in iter_events(change_set):
                store.add_event(
                    settings.site,
                    key,
                    run_id,
                    event_type,
                    fld,
                    old,
                    new
                )

        for item in change_set.removed:
            store.mark_removed(settings.site, item.item_key)

        store.finish_run(
            run_id,
            complete=report.complete and reason is None,
            pages_scraped=report.pages_scraped,
            records_seen=len(change_set.seen),
        )

    return MonitorOutcome(
        run_id=run_id,
        baseline=baseline,
        change_set=change_set,
        scrape_complete=report.complete,
        suspicious_reason=reason,
        held_back=held_back,
    )


# ------------------------------------------------------------------ report


def _percent_text(percent) -> str:
    return "" if percent is None else f" ({percent:+.2f}%)"


def _field_lines(item, indent: str) -> list:
    return [
        f"{c.field}: {c.old or '(empty)'} -> {c.new or '(empty)'}{_percent_text(c.percent)}"
        for c in item.changes
    ]


def _glance(item, settings: TrackingSettings) -> str:
    """A short 'price: $24.00, stock: In stock' for a new item."""
    parts = []

    for name in settings.watch_fields:
        value = item.record.get(name)

        if value not in (None, ""):
            parts.append(f"{name}: {value}")

    return f"   [{', '.join(parts)}]" if parts else ""


def _section(
    title,
    items,
    marker,
    settings,
    limit,
    show_fields=False,
    glance=False
) -> list:
    if not items:
        return []

    lines = [f"  {title} ({len(items)})"]

    for item in items[:limit]:
        lines.append(
            f"    {marker} {item.label}"
            f"{_glance(item, settings) if glance else ''}"
        )

        if show_fields:
            lines.extend(_field_lines(item, "        "))

    if len(items) > limit:
        lines.append(
            f"    ... and {len(items) - limit} more "
            "(see the changes file for all of them)"
        )

    return lines


def format_report(
    outcome: MonitorOutcome,
    settings: TrackingSettings,
    max_per_section: int = 15
) -> str:
    cs = outcome.change_set

    lines = [
        f"Tracking report for '{settings.site}' (run {outcome.run_id})"
    ]

    if outcome.baseline:
        lines.append(
            f"  First run: remembered {len(cs.seen)} item(s) as the starting point. "
            "Changes are reported from the next run."
        )

    elif not cs.has_changes and not outcome.held_back:
        lines.append("  No changes since the last run.")

    else:
        lines.append(f"  Summary: {_summary(outcome)}")

        lines.extend(
            _section("NEW", cs.new, "+", settings, max_per_section, glance=True)
        )

        lines.extend(
            _section(
                "CHANGED",
                cs.changed,
                "~",
                settings,
                max_per_section,
                show_fields=True
            )
        )

        lines.extend(
            _section(
                "RETURNED",
                cs.returned,
                "*",
                settings,
                max_per_section,
                show_fields=True
            )
        )

        lines.extend(
            _section("REMOVED", cs.removed, "-", settings, max_per_section)
        )

    # Empty first baseline and suspicious later removals need different
    # explanations because they represent different problems.
    if outcome.suspicious and outcome.baseline:
        lines.append(
            f"  WARNING: {outcome.suspicious_reason}."
        )
        lines.append(
            "  Fix the page address or the selectors, then run again. Until a run finds items, "
            "every run is still a 'first run' and nothing can be reported."
        )

    elif outcome.suspicious:
        lines.append(
            f"  WARNING: removals held back because {outcome.suspicious_reason}."
        )
        lines.append(
            f"  {len(outcome.held_back)} item(s) were NOT marked removed. "
            "Check the site and your selectors; the next normal run will report real removals."
        )

    if not outcome.scrape_complete:
        lines.append(
            "  NOTE: the scrape was incomplete, so nothing was reported as removed."
        )

    if cs.duplicates:
        lines.append(
            f"  NOTE: {len(cs.duplicates)} item(s) appeared twice on the site; "
            "the first was used."
        )

    if cs.unidentifiable:
        lines.append(
            f"  NOTE: {cs.unidentifiable} record(s) had no usable key value "
            "and were skipped."
        )

    return "\n".join(lines)


def _summary(outcome: MonitorOutcome) -> str:
    cs = outcome.change_set

    return (
        f"{len(cs.new)} new, {len(cs.changed)} changed, "
        f"{len(cs.removed)} removed, {len(cs.returned)} returned"
    )


def _item_to_dict(item) -> dict:
    return {
        "label": item.label,
        "item_key": item.item_key,
        "kind": item.kind,
        "changes": [
            {
                "field": c.field,
                "old": c.old,
                "new": c.new,
                "percent": c.percent
            }
            for c in item.changes
        ],
        "record": item.record,
    }


def changes_to_dict(
    outcome: MonitorOutcome,
    settings: TrackingSettings
) -> dict:
    """Everything about this run as plain data, ready for json.dump."""
    cs = outcome.change_set

    return {
        "site": settings.site,
        "run_id": outcome.run_id,
        "baseline": outcome.baseline,
        "scrape_complete": outcome.scrape_complete,
        "suspicious": outcome.suspicious,
        "suspicious_reason": outcome.suspicious_reason,
        "counts": {
            "new": len(cs.new),
            "changed": len(cs.changed),
            "removed": len(cs.removed),
            "returned": len(cs.returned),
            "held_back_removals": len(outcome.held_back),
        },
        "new": [_item_to_dict(i) for i in cs.new],
        "changed": [_item_to_dict(i) for i in cs.changed],
        "removed": [_item_to_dict(i) for i in cs.removed],
        "returned": [_item_to_dict(i) for i in cs.returned],
        "held_back_removals": [
            _item_to_dict(i) for i in outcome.held_back
        ],
    }
