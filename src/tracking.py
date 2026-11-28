"""
Tracking: the rules for WHAT the robot remembers and HOW it recognises
an item from one run to the next.

Two things live here:

1. TrackingSettings - the validated "tracking:" part of a site's YAML.
2. make_item_key()  - turns a record into a stable identity string.

Identity is the hardest part of change detection. To say "this price
changed", the robot must be sure today's "Blue Kettle" is the SAME item
as yesterday's "Blue Kettle". The key is built from the fields you name
in key_fields. If a site renames a product, the robot cannot know it is
the same thing: it will report one item removed and one item new.
"""
from __future__ import annotations

import json
from dataclasses import dataclass


@dataclass(frozen=True)
class TrackingSettings:
    site: str                          # the config's name; the history is filed under it
    key_fields: tuple                  # fields that identify an item
    watch_fields: tuple                # fields whose changes are reported
    price_fields: tuple = ()           # watched fields that are prices (get a % change)
    min_price_change_percent: float = 0.0   # ignore price moves smaller than this
    database: str = "data/monitor.db"
    max_removed_percent: float = 50.0  # more removals than this = suspicious run (100 = never)


def normalize_key_part(value) -> str:
    """
    Make the text part of an identity forgiving about harmless differences:
    extra spaces, line breaks, and CAPITALS. The original text is still
    stored untouched; only the identity ignores these.
    """
    return " ".join(str(value).split()).casefold()


def make_item_key(record: dict, key_fields) -> str:
    """
    Build the identity string for a record from its key fields.

    The parts are stored as a JSON list, not glued together with a
    separator, so ["a|b", "c"] and ["a", "b|c"] can never be confused.
    """
    parts = []
    for name in key_fields:
        value = record.get(name)
        if value is None or str(value).strip() == "":
            raise ValueError(
                f"Record has no value for key field {name!r}, "
                "so this item cannot be identified."
            )
        parts.append(normalize_key_part(value))
    return json.dumps(parts, ensure_ascii=False)
