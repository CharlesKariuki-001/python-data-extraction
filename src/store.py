
"""
Store: the robot's memory.

Until now the scraper forgot everything the moment a run ended. This file
gives it a notebook (a SQLite database file) so that on the next run it
can say "this item is new", "this price dropped", or "this item is gone".

Four tables:
    runs         one row per scrape: when, how many pages, did it finish
    meta         small facts per site (for example when the client last heard from us)
    items        what each item looked like the LAST time we saw it
    item_events  a diary of changes: new / changed / removed / returned

This file only STORES and RETRIEVES. It never decides what counts as a
change. That judgement lives in a separate file (step 3), which keeps
each piece small enough to test on its own.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

SCHEMA_VERSION = 2   # 2 added the meta table (small facts such as "when did we last talk to the client")

# The only kinds of change we record. A typo like "chnaged" is an error,
# not a silently wrong row in someone's price history.
EVENT_TYPES = frozenset({"new", "changed", "removed", "returned"})

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    site          TEXT    NOT NULL,
    started_at    TEXT    NOT NULL,
    finished_at   TEXT,
    complete      INTEGER NOT NULL DEFAULT 0,
    pages_scraped INTEGER NOT NULL DEFAULT 0,
    records_seen  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS items (
    site           TEXT    NOT NULL,
    item_key       TEXT    NOT NULL,
    data           TEXT    NOT NULL,
    status         TEXT    NOT NULL DEFAULT 'active'
                           CHECK (status IN ('active', 'removed')),
    first_seen_run INTEGER NOT NULL REFERENCES runs(id),
    last_seen_run  INTEGER NOT NULL REFERENCES runs(id),
    PRIMARY KEY (site, item_key)
);

CREATE TABLE IF NOT EXISTS item_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    site        TEXT    NOT NULL,
    item_key    TEXT    NOT NULL,
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    event_type  TEXT    NOT NULL
                        CHECK (event_type IN ('new', 'changed', 'removed', 'returned')),
    field       TEXT,
    old_value   TEXT,
    new_value   TEXT,
    recorded_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    site  TEXT NOT NULL,
    key   TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (site, key)
);

CREATE INDEX IF NOT EXISTS idx_events_site_key ON item_events(site, item_key);
CREATE INDEX IF NOT EXISTS idx_events_run      ON item_events(run_id);
"""


class StoreError(Exception):
    """The database cannot be used (for example, it is from a newer version)."""


@dataclass
class StoredItem:
    """One item as remembered from the last time we saw it."""
    item_key: str
    data: dict
    status: str
    first_seen_run: int
    last_seen_run: int


class Store:
    def __init__(self, path, clock=None):
        """
        path:  a file path, or ":memory:" for a throwaway database (tests).
        clock: a function returning the current datetime; tests swap it
               so timestamps are predictable.
        """
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._depth = 0          # how many transaction() blocks we are inside

        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)

        # isolation_level=None = autocommit: every statement saves itself,
        # unless we are inside transaction(), where we control it ourselves.
        self.conn = sqlite3.connect(str(path), isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        # WAL = writers do not block readers, and a crash cannot corrupt the file
        self.conn.execute("PRAGMA journal_mode = WAL")
        self._init_schema()

    # ---------- setup and housekeeping ----------

    def _init_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise StoreError(
                f"This database was created by a newer version of the tool "
                f"(schema {version}, this version understands {SCHEMA_VERSION}). "
                "Upgrade the tool instead of risking damage to your history."
            )
        self.conn.executescript(SCHEMA)
        if version < SCHEMA_VERSION:
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def _now(self) -> str:
        return self._clock().isoformat(timespec="seconds")

    @contextmanager
    def transaction(self):
        """
        Everything inside this block is saved together, or not at all.
        If an error happens half-way, the database is left exactly as it
        was before the block started. Blocks can be nested; only the
        outermost one commits.
        """
        if self._depth > 0:
            yield
            return
        self.conn.execute("BEGIN")
        self._depth += 1
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")
        finally:
            self._depth -= 1

    # ---------- runs ----------

    def start_run(self, site: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (site, started_at) VALUES (?, ?)",
            (site, self._now()),
        )
        return cur.lastrowid

    def finish_run(self, run_id: int, complete: bool,
                   pages_scraped: int, records_seen: int) -> None:
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, complete = ?, pages_scraped = ?, "
            "records_seen = ? WHERE id = ?",
            (self._now(), 1 if complete else 0, pages_scraped, records_seen, run_id),
        )

    def last_complete_run(self, site: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM runs WHERE site = ? AND complete = 1 "
            "ORDER BY id DESC LIMIT 1",
            (site,),
        ).fetchone()
        return dict(row) if row else None

    def list_runs(self, site: str, limit: int = 10) -> list:
        """
        The most recent runs of one site, newest first, each with how many
        DIFFERENT items were new / changed / removed / returned in that run
        (a changed item with two changed fields still counts once) and whether
        it was the baseline: a run that started with nothing remembered yet
        (the same rule apply_run uses). "complete" is 0 when the scrape was
        incomplete OR the run was suspicious and its removals were held back.
        """
        counts = ", ".join(
            f"(SELECT COUNT(DISTINCT e.item_key) FROM item_events e "
            f"WHERE e.run_id = r.id AND e.event_type = '{kind}') AS {kind}"
            for kind in ("new", "changed", "removed", "returned")
        )
        rows = self.conn.execute(
            f"SELECT r.*, {counts}, "
            "NOT EXISTS (SELECT 1 FROM items i WHERE i.site = r.site "
            "AND i.first_seen_run < r.id) AS baseline "
            "FROM runs r WHERE r.site = ? ORDER BY r.id DESC LIMIT ?",
            (site, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------- meta (small facts per site) ----------

    def get_meta(self, site: str, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM meta WHERE site = ? AND key = ?",
                                (site, key)).fetchone()
        return row["value"] if row else None

    def set_meta(self, site: str, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (site, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(site, key) DO UPDATE SET value = excluded.value",
            (site, key, str(value)),
        )

    # ---------- items ----------

    def get_items(self, site: str, include_removed: bool = False) -> dict:
        """Return {item_key: StoredItem} for one site."""
        sql = "SELECT * FROM items WHERE site = ?"
        if not include_removed:
            sql += " AND status = 'active'"
        rows = self.conn.execute(sql, (site,)).fetchall()
        return {
            r["item_key"]: StoredItem(
                item_key=r["item_key"],
                data=json.loads(r["data"]),
                status=r["status"],
                first_seen_run=r["first_seen_run"],
                last_seen_run=r["last_seen_run"],
            )
            for r in rows
        }

    def active_count(self, site: str) -> int:
        """How many items are being watched right now."""
        return self.conn.execute("SELECT COUNT(*) FROM items WHERE site = ? AND status = 'active'",
                                 (site,)).fetchone()[0]

    def upsert_item(self, site: str, item_key: str, data: dict, run_id: int) -> None:
        """
        Remember an item as it looks right now. New item: first and last
        seen are this run. Existing item: its data is replaced, it is
        marked active again, and only last_seen moves forward.
        """
        payload = json.dumps(data, sort_keys=True, ensure_ascii=False)
        self.conn.execute(
            """
            INSERT INTO items (site, item_key, data, status, first_seen_run, last_seen_run)
            VALUES (?, ?, ?, 'active', ?, ?)
            ON CONFLICT(site, item_key) DO UPDATE SET
                data          = excluded.data,
                status        = 'active',
                last_seen_run = excluded.last_seen_run
            """,
            (site, item_key, payload, run_id, run_id),
        )

    def mark_removed(self, site: str, item_key: str) -> None:
        """The item vanished. Keep its last known data and history."""
        self.conn.execute(
            "UPDATE items SET status = 'removed' WHERE site = ? AND item_key = ?",
            (site, item_key),
        )

    # ---------- events (the diary of changes) ----------

    def add_event(self, site: str, item_key: str, run_id: int, event_type: str,
                  field: Optional[str] = None, old_value=None, new_value=None) -> None:
        if event_type not in EVENT_TYPES:
            raise ValueError(
                f"Unknown event type {event_type!r}. Allowed: {sorted(EVENT_TYPES)}"
            )
        # Values are stored as text, so 19.99 and "19.99" are the same thing.
        old_text = None if old_value is None else str(old_value)
        new_text = None if new_value is None else str(new_value)
        self.conn.execute(
            "INSERT INTO item_events "
            "(site, item_key, run_id, event_type, field, old_value, new_value, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (site, item_key, run_id, event_type, field, old_text, new_text, self._now()),
        )

    def get_events(self, site: str, item_key: Optional[str] = None,
                   run_id: Optional[int] = None) -> list:
        """Events oldest-first, optionally narrowed to one item or one run."""
        sql = "SELECT * FROM item_events WHERE site = ?"
        params = [site]
        if item_key is not None:
            sql += " AND item_key = ?"
            params.append(item_key)
        if run_id is not None:
            sql += " AND run_id = ?"
            params.append(run_id)
        sql += " ORDER BY id"
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]
