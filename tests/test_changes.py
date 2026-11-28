from src.changes import (
    CHANGED, NEW, REMOVED, RETURNED,
    FieldChange, detect_changes, diff_fields, iter_events, make_label,
)
from src.store import EVENT_TYPES, Store, StoredItem
from src.tracking import TrackingSettings, make_item_key


def settings(**overrides):
    base = dict(
        site="shop",
        key_fields=("name",),
        watch_fields=("price", "stock"),
        price_fields=("price",),
        min_price_change_percent=0.0,
    )
    base.update(overrides)
    return TrackingSettings(**base)


def stored_item(name, price="$10.00", stock="In stock", status="active", **extra):
    data = {"name": name, "price": price, "stock": stock, **extra}
    key = make_item_key(data, ("name",))
    return key, StoredItem(item_key=key, data=data, status=status,
                           first_seen_run=1, last_seen_run=1)


def notebook(*items):
    return dict(items)


def rec(name, price="$10.00", stock="In stock"):
    return {"name": name, "price": price, "stock": stock}


# ---------- the four outcomes ----------

def test_first_ever_run_everything_is_new():
    result = detect_changes([rec("A"), rec("B")], {}, settings())
    assert [c.label for c in result.new] == ["A", "B"]
    assert not result.changed and not result.removed and not result.returned


def test_identical_run_reports_nothing():
    book = notebook(stored_item("A"), stored_item("B"))
    result = detect_changes([rec("A"), rec("B")], book, settings())
    assert not result.has_changes
    assert result.summary() == "0 new, 0 changed, 0 removed, 0 returned"


def test_price_change_reports_old_new_and_percent():
    book = notebook(stored_item("A", price="$100.00"))
    result = detect_changes([rec("A", price="$84.00")], book, settings())
    (item,) = result.changed
    assert item.kind == CHANGED
    assert item.changes == (FieldChange("price", "$100.00", "$84.00", -16.0),)


def test_price_increase_is_positive():
    book = notebook(stored_item("A", price="$100.00"))
    result = detect_changes([rec("A", price="$110.00")], book, settings())
    assert result.changed[0].changes[0].percent == 10.0


def test_text_field_change_has_no_percent():
    book = notebook(stored_item("A", stock="In stock"))
    result = detect_changes([rec("A", stock="Sold out")], book, settings())
    (fc,) = result.changed[0].changes
    assert (fc.field, fc.old, fc.new, fc.percent) == ("stock", "In stock", "Sold out", None)


def test_several_fields_changing_gives_one_item_with_several_changes():
    book = notebook(stored_item("A", price="$10.00", stock="In stock"))
    result = detect_changes([rec("A", price="$12.00", stock="Low")], book, settings())
    assert len(result.changed) == 1
    assert {c.field for c in result.changed[0].changes} == {"price", "stock"}


def test_item_missing_from_a_complete_run_is_removed():
    book = notebook(stored_item("A"), stored_item("B"))
    result = detect_changes([rec("A")], book, settings(), run_complete=True)
    assert [c.label for c in result.removed] == ["B"]
    assert result.removed[0].record["price"] == "$10.00"   # last known data kept


def test_removed_item_that_reappears_is_returned_not_new():
    book = notebook(stored_item("A", status="removed"))
    result = detect_changes([rec("A")], book, settings())
    assert [c.label for c in result.returned] == ["A"]
    assert not result.new


def test_returned_item_also_reports_what_changed_while_away():
    book = notebook(stored_item("A", price="$20.00", status="removed"))
    result = detect_changes([rec("A", price="$15.00")], book, settings())
    (item,) = result.returned
    assert item.changes[0].percent == -25.0


def test_already_removed_item_that_stays_missing_is_not_reported_again():
    book = notebook(stored_item("A", status="removed"))
    result = detect_changes([], book, settings())
    assert not result.removed


# ---------- safety rules ----------

def test_incomplete_run_never_reports_removals():
    book = notebook(stored_item("A"), stored_item("B"))
    result = detect_changes([rec("A")], book, settings(), run_complete=False)
    assert result.removed == []
    assert result.removals_checked is False
    assert "incomplete" in result.summary()


def test_incomplete_run_still_reports_new_and_changed():
    book = notebook(stored_item("A", price="$10.00"))
    result = detect_changes([rec("A", price="$9.00"), rec("Z")], book, settings(),
                            run_complete=False)
    assert len(result.changed) == 1 and len(result.new) == 1


def test_previously_active_counts_only_live_items():
    book = notebook(stored_item("A"), stored_item("B", status="removed"))
    assert detect_changes([], book, settings()).previously_active == 1


def test_field_never_recorded_before_is_not_a_change():
    # The YAML started watching "stock" after the notebook was written.
    key, item = stored_item("A")
    del item.data["stock"]
    result = detect_changes([rec("A")], {key: item}, settings())
    assert not result.has_changes


def test_field_missing_from_todays_record_is_ignored():
    book = notebook(stored_item("A"))
    result = detect_changes([{"name": "A", "price": "$10.00"}], book, settings())
    assert not result.has_changes


def test_duplicate_key_in_one_run_first_wins_and_is_reported():
    result = detect_changes([rec("A", price="$1.00"), rec("a", price="$2.00")], {}, settings())
    assert len(result.new) == 1
    assert result.new[0].record["price"] == "$1.00"
    assert result.duplicates == [make_item_key({"name": "A"}, ("name",))]


def test_record_without_a_usable_key_is_counted_not_crashed():
    result = detect_changes([{"name": "", "price": "$1"}, rec("A")], {}, settings())
    assert result.unidentifiable == 1
    assert len(result.new) == 1


def test_identity_ignores_case_and_spacing():
    book = notebook(stored_item("Blue Kettle"))
    result = detect_changes([rec("  BLUE   kettle ")], book, settings())
    assert not result.new and not result.removed


# ---------- price maths ----------

def test_price_formatting_noise_is_not_a_change():
    book = notebook(stored_item("A", price="$19.99"))
    result = detect_changes([rec("A", price="$19.990")], book, settings())
    assert not result.has_changes


def test_thousands_separators_are_understood():
    book = notebook(stored_item("A", price="KES 1,200.00"))
    result = detect_changes([rec("A", price="KES 1,080.00")], book, settings())
    assert result.changed[0].changes[0].percent == -10.0


def test_small_moves_below_the_threshold_are_ignored():
    book = notebook(stored_item("A", price="$100.00"))
    result = detect_changes([rec("A", price="$100.50")], book, settings(min_price_change_percent=1))
    assert not result.has_changes


def test_moves_at_or_above_the_threshold_are_reported():
    book = notebook(stored_item("A", price="$100.00"))
    result = detect_changes([rec("A", price="$101.00")], book, settings(min_price_change_percent=1))
    assert result.changed[0].changes[0].percent == 1.0


def test_threshold_applies_to_prices_only_not_to_text():
    book = notebook(stored_item("A", stock="In stock"))
    result = detect_changes([rec("A", stock="Low")], book, settings(min_price_change_percent=50))
    assert len(result.changed) == 1


def test_price_becoming_text_is_reported_even_with_a_threshold():
    book = notebook(stored_item("A", price="$10.00"))
    result = detect_changes([rec("A", price="Sold out")], book, settings(min_price_change_percent=50))
    (fc,) = result.changed[0].changes
    assert (fc.new, fc.percent) == ("Sold out", None)


def test_price_from_zero_is_reported_without_a_percent():
    book = notebook(stored_item("A", price="0"))
    result = detect_changes([rec("A", price="$5.00")], book, settings(min_price_change_percent=10))
    assert result.changed[0].changes[0].percent is None


def test_percent_is_rounded_to_two_decimals():
    book = notebook(stored_item("A", price="$3.00"))
    result = detect_changes([rec("A", price="$4.00")], book, settings())
    assert result.changed[0].changes[0].percent == 33.33


def test_numeric_values_work_too():
    changes = diff_fields({"price": 10}, {"price": 12.5}, settings())
    assert changes[0].percent == 25.0


# ---------- labels, ordering, events ----------

def test_label_joins_key_fields_with_original_text():
    assert make_label({"t": "Dune", "a": "Herbert"}, ("t", "a"), "k") == "Dune / Herbert"


def test_label_falls_back_to_key_when_data_is_empty():
    assert make_label({}, ("t",), "fallback") == "fallback"


def test_new_items_keep_the_order_of_the_page():
    result = detect_changes([rec("Z"), rec("M"), rec("A")], {}, settings())
    assert [c.label for c in result.new] == ["Z", "M", "A"]


def test_removed_items_are_in_a_stable_order():
    book = notebook(stored_item("B"), stored_item("A"), stored_item("C"))
    result = detect_changes([], book, settings())
    assert [c.label for c in result.removed] == ["A", "B", "C"]


def test_seen_holds_every_current_record_by_key():
    result = detect_changes([rec("A"), rec("B")], {}, settings())
    assert set(result.seen) == {make_item_key({"name": n}, ("name",)) for n in "AB"}


def test_iter_events_gives_one_row_per_changed_field():
    book = notebook(stored_item("A", price="$10.00", stock="In stock"))
    result = detect_changes([rec("A", price="$12.00", stock="Low")], book, settings())
    rows = list(iter_events(result))
    assert len(rows) == 2
    assert all(r[1] == CHANGED for r in rows)
    assert {r[2] for r in rows} == {"price", "stock"}


def test_iter_events_returned_item_gives_returned_then_changes():
    book = notebook(stored_item("A", price="$20.00", status="removed"))
    rows = list(iter_events(detect_changes([rec("A", price="$15.00")], book, settings())))
    assert [r[1] for r in rows] == [RETURNED, CHANGED]


def test_every_event_kind_is_accepted_by_the_notebook():
    assert {NEW, CHANGED, REMOVED, RETURNED} <= EVENT_TYPES


def test_a_whole_change_set_can_be_saved_in_the_real_notebook():
    # End to end: the brain's output fits the store from Step 1.
    with Store(":memory:") as store:
        run1 = store.start_run("shop")
        for r in (rec("A", price="$10.00"), rec("B")):
            store.upsert_item("shop", make_item_key(r, ("name",)), r, run1)
        store.finish_run(run1, complete=True, pages_scraped=1, records_seen=2)

        stored = store.get_items("shop", include_removed=True)
        result = detect_changes([rec("A", price="$8.00"), rec("C")], stored, settings())
        assert result.summary() == "1 new, 1 changed, 1 removed, 0 returned"

        run2 = store.start_run("shop")
        for key, event, fld, old, new in iter_events(result):
            store.add_event("shop", key, run2, event, fld, old, new)
        events = store.get_events("shop", run_id=run2)
        assert sorted(e["event_type"] for e in events) == ["changed", "new", "removed"]