import sqlite3
from datetime import datetime, timezone

import pytest

from src.store import SCHEMA_VERSION, Store, StoreError

SITE = "shop"


def fixed_clock():
    return datetime(2026, 1, 15, 9, 30, 0, tzinfo=timezone.utc)


@pytest.fixture
def store():
    s = Store(":memory:", clock=fixed_clock)
    yield s
    s.close()


# ---------- setup ----------

def test_data_survives_closing_and_reopening(tmp_path):
    path = tmp_path / "memory.db"
    with Store(path) as s:
        run = s.start_run(SITE)
        s.upsert_item(SITE, "apple", {"price": "1.00"}, run)

    with Store(path) as s:                      # a brand new connection
        assert "apple" in s.get_items(SITE)


def test_file_database_uses_wal_mode(tmp_path):
    with Store(tmp_path / "memory.db") as s:
        mode = s.conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"


def test_creates_missing_parent_folders(tmp_path):
    path = tmp_path / "deep" / "er" / "memory.db"
    with Store(path):
        pass
    assert path.exists()


def test_reopening_does_not_wipe_or_duplicate_schema(tmp_path):
    path = tmp_path / "memory.db"
    with Store(path) as s:
        s.start_run(SITE)
    with Store(path) as s:
        count = s.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert count == 1


def test_refuses_a_database_from_a_newer_version(tmp_path):
    path = tmp_path / "memory.db"
    raw = sqlite3.connect(str(path))
    raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    raw.close()
    with pytest.raises(StoreError):
        Store(path)


# ---------- runs ----------

def test_run_ids_increase_and_record_what_happened(store):
    first = store.start_run(SITE)
    store.finish_run(first, complete=True, pages_scraped=3, records_seen=30)
    second = store.start_run(SITE)
    assert second == first + 1

    row = store.conn.execute("SELECT * FROM runs WHERE id = ?", (first,)).fetchone()
    assert row["complete"] == 1
    assert row["pages_scraped"] == 3
    assert row["records_seen"] == 30
    assert row["started_at"] == "2026-01-15T09:30:00+00:00"


def test_last_complete_run_ignores_unfinished_and_partial_runs(store):
    good = store.start_run(SITE)
    store.finish_run(good, complete=True, pages_scraped=2, records_seen=5)
    partial = store.start_run(SITE)
    store.finish_run(partial, complete=False, pages_scraped=1, records_seen=2)
    store.start_run(SITE)                        # started, never finished

    assert store.last_complete_run(SITE)["id"] == good


def test_last_complete_run_is_none_for_a_new_site(store):
    assert store.last_complete_run("never-seen") is None


# ---------- items ----------

def test_new_item_remembers_first_and_last_seen(store):
    run = store.start_run(SITE)
    store.upsert_item(SITE, "apple", {"price": "1.00"}, run)
    item = store.get_items(SITE)["apple"]
    assert item.data == {"price": "1.00"}
    assert item.status == "active"
    assert item.first_seen_run == run
    assert item.last_seen_run == run


def test_updating_keeps_first_seen_and_moves_last_seen(store):
    run1 = store.start_run(SITE)
    store.upsert_item(SITE, "apple", {"price": "1.00"}, run1)
    run2 = store.start_run(SITE)
    store.upsert_item(SITE, "apple", {"price": "0.80"}, run2)

    item = store.get_items(SITE)["apple"]
    assert item.data == {"price": "0.80"}
    assert item.first_seen_run == run1
    assert item.last_seen_run == run2


def test_same_key_on_two_sites_stays_separate(store):
    run = store.start_run(SITE)
    store.upsert_item("shop-a", "apple", {"price": "1"}, run)
    store.upsert_item("shop-b", "apple", {"price": "9"}, run)
    assert store.get_items("shop-a")["apple"].data == {"price": "1"}
    assert store.get_items("shop-b")["apple"].data == {"price": "9"}


def test_removed_items_are_hidden_unless_asked_for(store):
    run = store.start_run(SITE)
    store.upsert_item(SITE, "apple", {"price": "1"}, run)
    store.upsert_item(SITE, "pear", {"price": "2"}, run)
    store.mark_removed(SITE, "pear")

    assert set(store.get_items(SITE)) == {"apple"}
    everything = store.get_items(SITE, include_removed=True)
    assert set(everything) == {"apple", "pear"}
    assert everything["pear"].status == "removed"
    assert everything["pear"].data == {"price": "2"}   # last known data is kept


def test_an_item_that_comes_back_becomes_active_again(store):
    run1 = store.start_run(SITE)
    store.upsert_item(SITE, "pear", {"price": "2"}, run1)
    store.mark_removed(SITE, "pear")
    run2 = store.start_run(SITE)
    store.upsert_item(SITE, "pear", {"price": "2"}, run2)

    item = store.get_items(SITE)["pear"]
    assert item.status == "active"
    assert item.first_seen_run == run1                   # still the original
    assert item.last_seen_run == run2


def test_unicode_survives_the_round_trip(store):
    run = store.start_run(SITE)
    store.upsert_item(SITE, "café", {"name": "Café crème", "price": "KES 1,200"}, run)
    assert store.get_items(SITE)["café"].data["name"] == "Café crème"


# ---------- events ----------

def test_events_are_returned_oldest_first_with_text_values(store):
    run = store.start_run(SITE)
    store.add_event(SITE, "apple", run, "new")
    store.add_event(SITE, "apple", run, "changed", field="price",
                    old_value=1.5, new_value=1.2)

    events = store.get_events(SITE)
    assert [e["event_type"] for e in events] == ["new", "changed"]
    assert events[1]["field"] == "price"
    assert events[1]["old_value"] == "1.5"
    assert events[1]["new_value"] == "1.2"
    assert events[0]["old_value"] is None
    assert events[0]["recorded_at"] == "2026-01-15T09:30:00+00:00"


def test_events_can_be_filtered_by_item_and_by_run(store):
    run1 = store.start_run(SITE)
    run2 = store.start_run(SITE)
    store.add_event(SITE, "apple", run1, "new")
    store.add_event(SITE, "pear", run1, "new")
    store.add_event(SITE, "apple", run2, "changed", "price", 1, 2)

    assert len(store.get_events(SITE, item_key="apple")) == 2
    assert len(store.get_events(SITE, run_id=run1)) == 2
    assert len(store.get_events(SITE, item_key="apple", run_id=run2)) == 1


def test_unknown_event_type_is_rejected(store):
    run = store.start_run(SITE)
    with pytest.raises(ValueError):
        store.add_event(SITE, "apple", run, "chnaged")


def test_event_for_a_run_that_does_not_exist_is_rejected(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.add_event(SITE, "apple", 999, "new")


# ---------- transactions: all or nothing ----------

def test_transaction_saves_everything_when_it_succeeds(store):
    run = store.start_run(SITE)
    with store.transaction():
        store.upsert_item(SITE, "apple", {"price": "1"}, run)
        store.add_event(SITE, "apple", run, "new")
    assert "apple" in store.get_items(SITE)
    assert len(store.get_events(SITE)) == 1


def test_transaction_undoes_everything_if_something_fails_midway(store):
    run = store.start_run(SITE)
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.upsert_item(SITE, "apple", {"price": "1"}, run)
            store.add_event(SITE, "apple", run, "new")
            raise RuntimeError("crash half-way through saving")

    assert store.get_items(SITE) == {}                   # nothing half-saved
    assert store.get_events(SITE) == []


def test_nested_transactions_join_the_outer_one(store):
    run = store.start_run(SITE)
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.upsert_item(SITE, "apple", {"price": "1"}, run)
            with store.transaction():
                store.upsert_item(SITE, "pear", {"price": "2"}, run)
            raise RuntimeError("outer block fails after inner finished")
    assert store.get_items(SITE) == {}                   # inner did not commit early