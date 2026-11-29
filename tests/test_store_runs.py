from src.extractor import RunReport
from src.monitor import apply_run
from src.store import Store
from src.tracking import TrackingSettings

SETTINGS = TrackingSettings(site="shop", key_fields=("name",), watch_fields=("price", "stock"),
                            price_fields=("price",))
OTHER = TrackingSettings(site="other", key_fields=("name",), watch_fields=("price",), price_fields=("price",))
OK = RunReport(pages_scraped=1)
BAD = RunReport(pages_scraped=1, failed_urls=["https://x/p2"])


def rec(name, price="$10.00", stock="In stock"):
    return {"name": name, "price": price, "stock": stock}


def test_a_site_with_no_runs_has_an_empty_history():
    with Store(":memory:") as store:
        assert store.list_runs("shop") == []


def test_runs_come_newest_first_and_can_be_limited():
    with Store(":memory:") as store:
        for _ in range(4):
            apply_run(store, SETTINGS, [rec("A")], OK)
        assert [r["id"] for r in store.list_runs("shop")] == [4, 3, 2, 1]
        assert [r["id"] for r in store.list_runs("shop", limit=2)] == [4, 3]


def test_each_run_counts_items_not_field_changes():
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec("Kettle", "$100.00"), rec("Mug"), rec("Lamp")], OK)
        apply_run(store, SETTINGS, [rec("Kettle", "$80.00", "Low"), rec("Mug"), rec("Fan")], OK)
        first, second = store.list_runs("shop")[::-1]
    assert (first["new"], first["changed"], first["removed"], first["returned"]) == (0, 0, 0, 0)
    assert (second["new"], second["changed"], second["removed"], second["returned"]) == (1, 1, 1, 0)
    # Kettle changed in TWO fields (price and stock) but is still ONE changed item.


def test_run_facts_are_recorded():
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec("A"), rec("B")], OK)
        apply_run(store, SETTINGS, [rec("A")], BAD)
        incomplete, complete = store.list_runs("shop")
    assert (complete["complete"], complete["pages_scraped"], complete["records_seen"]) == (1, 1, 2)
    assert incomplete["complete"] == 0 and incomplete["records_seen"] == 1
    assert complete["started_at"] and complete["finished_at"]


def baselines(sequence):
    """(what apply_run decided, what list_runs reports), oldest run first."""
    with Store(":memory:") as store:
        decided = [apply_run(store, SETTINGS, records, report).baseline for records, report in sequence]
        listed = [bool(r["baseline"]) for r in store.list_runs("shop")][::-1]
    return decided, listed


def test_the_baseline_flag_agrees_with_what_each_run_actually_did():
    """An incomplete first run still remembers its items, so the NEXT run is not a baseline."""
    decided, listed = baselines([([rec("A")], BAD), ([rec("A"), rec("B")], OK),
                                 ([rec("A"), rec("B")], OK), ([rec("A")], OK)])
    assert listed == decided == [True, False, False, False]


def test_a_first_run_that_found_nothing_remembers_nothing_so_the_next_run_is_the_baseline():
    decided, listed = baselines([([], OK), ([rec("A")], OK), ([rec("A")], OK)])
    assert listed == decided == [True, True, False]


def test_other_sites_are_not_mixed_in():
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec("A")], OK)
        apply_run(store, OTHER, [rec("Z")], OK)
        apply_run(store, OTHER, [rec("Z", "$5.00")], OK)
        assert len(store.list_runs("shop")) == 1
        assert len(store.list_runs("other")) == 2
        assert store.list_runs("other")[0]["changed"] == 1 and store.list_runs("shop")[0]["changed"] == 0