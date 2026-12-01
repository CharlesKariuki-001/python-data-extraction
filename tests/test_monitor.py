
import pytest

from src.extractor import RunReport
from src.monitor import (
    MIN_ITEMS_FOR_PERCENT_GUARD,
    apply_run,
    changes_to_dict,
    check_suspicious,
    format_report,
)
from src.changes import detect_changes
from src.store import Store
from src.tracking import TrackingSettings, make_item_key


def settings(**overrides):
    base = dict(
        site="shop",
        key_fields=("name",),
        watch_fields=("price", "stock"),
        price_fields=("price",),
        min_price_change_percent=0.0,
        max_removed_percent=50.0,
    )
    base.update(overrides)
    return TrackingSettings(**base)


def rec(name, price="$10.00", stock="In stock"):
    return {"name": name, "price": price, "stock": stock}


OK = RunReport(pages_scraped=1, records_kept=1)
BAD = RunReport(pages_scraped=1, records_kept=1, failed_urls=["https://x/p2"])


@pytest.fixture
def store():
    with Store(":memory:") as s:
        yield s


def names(n):
    return [rec(f"item{i}") for i in range(n)]


# ---------- baseline ----------

def test_first_run_is_a_baseline_and_records_no_events(store):
    out = apply_run(store, settings(), names(3), OK)
    assert out.baseline is True
    assert len(store.get_items("shop")) == 3
    assert store.get_events("shop") == []
    assert "First run" in format_report(out, settings())


def test_second_run_is_not_a_baseline(store):
    apply_run(store, settings(), names(3), OK)
    out = apply_run(store, settings(), names(3), OK)
    assert out.baseline is False
    assert "No changes since the last run." in format_report(out, settings())


# ---------- saving ----------

def test_changes_are_saved_to_items_and_events(store):
    apply_run(store, settings(), [rec("A", "$100.00"), rec("B")], OK)
    out = apply_run(store, settings(), [rec("A", "$80.00"), rec("C")], OK)

    assert out.change_set.summary() == "1 new, 1 changed, 1 removed, 0 returned"

    items = store.get_items("shop", include_removed=True)
    key = lambda n: make_item_key({"name": n}, ("name",))

    assert items[key("A")].data["price"] == "$80.00"
    assert items[key("B")].status == "removed"
    assert items[key("C")].status == "active"

    kinds = sorted(
        e["event_type"]
        for e in store.get_events("shop", run_id=out.run_id)
    )
    assert kinds == ["changed", "new", "removed"]


def test_returned_item_becomes_active_again(store):
    apply_run(store, settings(), [rec("A"), rec("B")], OK)
    apply_run(store, settings(), [rec("A")], OK)  # B removed

    out = apply_run(store, settings(), [rec("A"), rec("B", "$5.00")], OK)

    assert [c.label for c in out.change_set.returned] == ["B"]

    key = make_item_key({"name": "B"}, ("name",))
    assert store.get_items("shop")[key].status == "active"


def test_removal_is_reported_once_not_every_run(store):
    apply_run(store, settings(), [rec("A"), rec("B")], OK)

    first = apply_run(store, settings(), [rec("A")], OK)
    second = apply_run(store, settings(), [rec("A")], OK)

    assert len(first.change_set.removed) == 1
    assert second.change_set.removed == []


def test_incomplete_run_saves_what_it_saw_but_never_removes(store):
    apply_run(store, settings(), [rec("A"), rec("B")], OK)

    out = apply_run(store, settings(), [rec("A", "$9.00")], BAD)

    key = lambda n: make_item_key({"name": n}, ("name",))
    items = store.get_items("shop")

    assert items[key("B")].status == "active"  # not removed
    assert items[key("A")].data["price"] == "$9.00"  # still updated
    assert "incomplete" in format_report(out, settings())
    assert store.last_complete_run("shop")["id"] == 1  # run 2 is not complete


def test_each_site_has_its_own_history(store):
    apply_run(store, settings(site="one"), [rec("A")], OK)
    out = apply_run(store, settings(site="two"), [rec("A")], OK)

    assert out.baseline is True


def test_failure_half_way_leaves_the_notebook_untouched(store, monkeypatch):
    apply_run(store, settings(), [rec("A")], OK)

    before = store.get_items("shop", include_removed=True)

    def boom(*a, **k):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(store, "add_event", boom)

    with pytest.raises(RuntimeError):
        apply_run(store, settings(), [rec("A", "$1.00"), rec("Z")], OK)

    assert store.get_items("shop", include_removed=True) == before

    runs = store.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert runs == 1  # the failed run left no trace


# ---------- the mass-disappearance guard ----------

def test_guard_holds_back_mass_removals(store):
    apply_run(store, settings(), names(10), OK)

    out = apply_run(store, settings(), names(3), OK)  # 7 of 10 vanish = 70%

    assert out.suspicious
    assert len(out.held_back) == 7
    assert out.change_set.removed == []
    assert len(store.get_items("shop")) == 10  # nobody marked removed
    assert store.last_complete_run("shop")["id"] == 1  # suspicious run is not complete
    assert "WARNING" in format_report(out, settings())


def test_held_back_removals_are_reported_by_the_next_normal_run(store):
    apply_run(store, settings(), names(10), OK)
    apply_run(store, settings(), names(3), OK)  # suspicious, held back

    out = apply_run(
        store,
        settings(max_removed_percent=100),
        names(3),
        OK,
    )

    assert len(out.change_set.removed) == 7  # owner accepted the drop


def test_normal_sized_removals_pass_the_guard(store):
    apply_run(store, settings(), names(10), OK)

    out = apply_run(store, settings(), names(7), OK)  # 30%

    assert not out.suspicious
    assert len(out.change_set.removed) == 3


def test_empty_result_when_items_were_tracked_is_suspicious(store):
    apply_run(store, settings(), names(2), OK)  # even a tiny catalogue

    out = apply_run(store, settings(), [], OK)

    assert out.suspicious
    assert "no usable items" in out.suspicious_reason
    assert len(store.get_items("shop")) == 2


def test_guard_can_be_switched_off(store):
    apply_run(store, settings(), names(10), OK)

    out = apply_run(
        store,
        settings(max_removed_percent=100),
        [],
        OK,
    )

    assert not out.suspicious
    assert len(out.change_set.removed) == 10


def test_percent_guard_ignores_tiny_catalogues():
    below = MIN_ITEMS_FOR_PERCENT_GUARD - 1

    with Store(":memory:") as s:
        apply_run(s, settings(), names(below), OK)
        stored = s.get_items("shop", include_removed=True)

    cs = detect_changes([rec("item0")], stored, settings())

    assert check_suspicious(cs, settings()) is None


def test_guard_does_not_apply_to_a_baseline_that_found_items(store):
    out = apply_run(store, settings(), names(3), OK)

    assert out.baseline and not out.suspicious


def test_exactly_at_the_limit_is_allowed(store):
    apply_run(store, settings(), names(10), OK)

    out = apply_run(store, settings(), names(5), OK)  # exactly 50%

    assert not out.suspicious


# ---------- the report ----------

def test_report_shows_prices_with_percent(store):
    apply_run(store, settings(), [rec("Kettle", "$100.00")], OK)

    out = apply_run(store, settings(), [rec("Kettle", "$84.00")], OK)
    text = format_report(out, settings())

    assert "CHANGED (1)" in text
    assert "~ Kettle" in text
    assert "price: $100.00 -> $84.00 (-16.00%)" in text


def test_report_lists_new_items_with_a_glance(store):
    apply_run(store, settings(), [rec("A")], OK)

    out = apply_run(store, settings(), [rec("A"), rec("Mug", "$7.00")], OK)
    text = format_report(out, settings())

    assert "+ Mug" in text and "price: $7.00" in text


def test_report_shortens_long_lists(store):
    apply_run(store, settings(), [rec("seed")], OK)

    out = apply_run(store, settings(), [rec("seed")] + names(40), OK)
    text = format_report(out, settings(), max_per_section=5)

    assert "and 35 more" in text


def test_report_mentions_duplicates_and_unusable_records(store):
    apply_run(store, settings(), [rec("A")], OK)

    out = apply_run(
        store,
        settings(),
        [rec("A"), rec("A"), {"name": "", "price": "1"}],
        OK,
    )

    text = format_report(out, settings())

    assert "appeared twice" in text and "no usable key" in text


def test_changes_to_dict_is_json_ready_and_complete(store):
    import json

    apply_run(store, settings(), [rec("A", "$100.00"), rec("B")], OK)

    out = apply_run(store, settings(), [rec("A", "$90.00")], OK)
    data = changes_to_dict(out, settings())

    json.dumps(data)  # must not raise

    assert data["counts"] == {
        "new": 0,
        "changed": 1,
        "removed": 1,
        "returned": 0,
        "held_back_removals": 0,
    }

    assert data["changed"][0]["changes"][0]["percent"] == -10.0
    assert data["site"] == "shop" and data["baseline"] is False
