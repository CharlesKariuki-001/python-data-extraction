"""
Changes: the "brain" of the monitor.

It takes two things:
  1. today's cleaned records (what the website shows right now), and
  2. the notebook (what the robot remembered from earlier runs),
and decides, item by item, what happened:

    new       the item was never seen before
    changed   a watched field has a different value (or price) now
    removed   the item was on the site before and is gone now
    returned  the item had been marked removed, and it is back

This module is PURE: it reads nothing from disk and writes nothing. It
just compares and returns a ChangeSet. That makes it easy to test with
tiny dictionaries, and Step 4 decides what to save.

Two safety rules live here:
  * "removed" is only reported when the run was COMPLETE. If a page
    failed halfway, items we simply did not reach must not be reported
    as gone.
  * A field the notebook has never recorded is not a "change". If you
    add a new watched field to the YAML, the first run just learns it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator, Optional

from src.cleaner import parse_price
from src.tracking import TrackingSettings, make_item_key

# These words match the event types the notebook (store.py) accepts.
NEW = "new"
CHANGED = "changed"
REMOVED = "removed"
RETURNED = "returned"


@dataclass(frozen=True)
class FieldChange:
    """One field that is different from last time."""
    field: str
    old: str
    new: str
    percent: Optional[float] = None   # only for prices: +10.0 means 10% dearer


@dataclass(frozen=True)
class ItemChange:
    """Everything that happened to one item in this run."""
    item_key: str          # the identity string (see tracking.make_item_key)
    label: str             # human-friendly name, e.g. "Blue Kettle"
    kind: str              # new / changed / removed / returned
    changes: tuple = ()    # FieldChange objects (for changed, and for returned)
    record: dict = field(default_factory=dict, compare=False)
    # record = the item as seen now (last known data for "removed")


@dataclass
class ChangeSet:
    """The result of comparing one run with the notebook."""
    new: list = field(default_factory=list)
    changed: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    returned: list = field(default_factory=list)

    seen: dict = field(default_factory=dict)       # item_key -> record, de-duplicated
    duplicates: list = field(default_factory=list)  # keys that appeared twice in one run
    unidentifiable: int = 0                        # records with no usable key value
    previously_active: int = 0                     # how many items the notebook thought were live
    removals_checked: bool = True                  # False when the run was incomplete

    @property
    def has_changes(self) -> bool:
        return bool(self.new or self.changed or self.removed or self.returned)

    @property
    def all_changes(self) -> list:
        return self.new + self.changed + self.removed + self.returned

    def summary(self) -> str:
        text = (
            f"{len(self.new)} new, {len(self.changed)} changed, "
            f"{len(self.removed)} removed, {len(self.returned)} returned"
        )
        if not self.removals_checked:
            text += " (removals not checked: the run was incomplete)"
        return text


# ---------------------------------------------------------------- helpers

def _normalize(value) -> str:
    """Compare text without caring about extra spaces or line breaks."""
    if value is None:
        return ""
    return " ".join(str(value).split())


def _to_number(value) -> Optional[float]:
    """A price as a number, or None when it is not one (e.g. 'Sold out')."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return parse_price(value)
    return None


def _compare_field(name, old, new, is_price, min_percent) -> Optional[FieldChange]:
    """Return a FieldChange if this field really changed, else None."""
    if is_price:
        old_n, new_n = _to_number(old), _to_number(new)
        if old_n is not None and new_n is not None:
            # Compare NUMBERS, so "$19.99" vs "$19.990" is not a change.
            if old_n == new_n:
                return None
            if old_n == 0:
                percent = None            # cannot divide by zero; always report
            else:
                percent = (new_n - old_n) / abs(old_n) * 100
                if abs(percent) < min_percent:
                    return None           # too small to bother the client
                percent = round(percent, 2)
            return FieldChange(name, _normalize(old), _normalize(new), percent)
        # one side is not a number ("Sold out"): fall through to text compare

    if _normalize(old) == _normalize(new):
        return None
    return FieldChange(name, _normalize(old), _normalize(new))


def diff_fields(old_data: dict, new_record: dict, settings: TrackingSettings) -> list:
    """List the watched fields that differ between the notebook and today."""
    result = []
    for name in settings.watch_fields:
        # A field missing on either side gives us nothing to compare.
        if name not in old_data or name not in new_record:
            continue
        change = _compare_field(
            name,
            old_data[name],
            new_record[name],
            is_price=name in settings.price_fields,
            min_percent=settings.min_price_change_percent,
        )
        if change is not None:
            result.append(change)
    return result


def make_label(data: dict, key_fields, fallback: str) -> str:
    """A readable name for reports, built from the key fields' original text."""
    parts = [_normalize(data.get(f)) for f in key_fields if _normalize(data.get(f))]
    return " / ".join(parts) if parts else fallback


# ------------------------------------------------------------- the brain

def detect_changes(records, stored: dict, settings: TrackingSettings,
                   run_complete: bool = True) -> ChangeSet:
    """
    Compare today's records with the notebook.

    records:      today's cleaned records (a list of dicts)
    stored:       {item_key: StoredItem} from store.get_items(site,
                  include_removed=True), so returning items are recognised
    run_complete: False if any page failed. Then nothing is called "removed".
    """
    result = ChangeSet()
    result.previously_active = sum(1 for s in stored.values() if s.status == "active")

    for record in records:
        try:
            key = make_item_key(record, settings.key_fields)
        except ValueError:
            result.unidentifiable += 1
            continue

        if key in result.seen:
            # Same identity twice in one run. First one wins; we say so.
            if key not in result.duplicates:
                result.duplicates.append(key)
            continue
        result.seen[key] = record

        label = make_label(record, settings.key_fields, key)
        old = stored.get(key)

        if old is None:
            result.new.append(ItemChange(key, label, NEW, (), record))
            continue

        changes = tuple(diff_fields(old.data, record, settings))
        if old.status == "removed":
            result.returned.append(ItemChange(key, label, RETURNED, changes, record))
        elif changes:
            result.changed.append(ItemChange(key, label, CHANGED, changes, record))

    result.removals_checked = run_complete
    if run_complete:
        for key in sorted(stored):
            item = stored[key]
            if item.status == "active" and key not in result.seen:
                label = make_label(item.data, settings.key_fields, key)
                result.removed.append(ItemChange(key, label, REMOVED, (), item.data))

    return result


def iter_events(change_set: ChangeSet) -> Iterator[tuple]:
    """
    Flatten a ChangeSet into rows ready for store.add_event():
        (item_key, event_type, field, old_value, new_value)
    A changed item gives one row per changed field. A returned item gives
    a 'returned' row, then a 'changed' row for each field that differs.
    """
    for item in change_set.all_changes:
        if item.kind == CHANGED:
            for fc in item.changes:
                yield (item.item_key, CHANGED, fc.field, fc.old, fc.new)
            continue
        yield (item.item_key, item.kind, None, None, None)
        if item.kind == RETURNED:
            for fc in item.changes:
                yield (item.item_key, CHANGED, fc.field, fc.old, fc.new)