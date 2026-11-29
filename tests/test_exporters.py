import csv
import json
from datetime import datetime, timezone

import pytest

from src.exporters import (
    CHANGE_COLUMNS, EXPORT_FORMATS, ExportSettings, changes_table, export_run,
    items_table, safe_cell, slugify, write_csv, write_json,
)
from src.extractor import RunReport
from src.monitor import apply_run, changes_to_dict
from src.store import Store
from src.tracking import TrackingSettings


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


# ---------- safe_cell: spreadsheet formula injection ----------

@pytest.mark.parametrize("evil", [
    "=HYPERLINK(\"http://evil.test\",\"click\")", "+1+1", "-2+3", "@SUM(A1)", "\tcmd", "\rcmd",
])
def test_text_that_could_run_as_a_formula_is_neutralised(evil):
    assert safe_cell(evil) == "'" + evil


@pytest.mark.parametrize("fine", ["Blue Kettle", "$19.99", "KES 1,200", "a=b", "", "5 - 3"])
def test_ordinary_text_is_untouched(fine):
    assert safe_cell(fine) == fine


def test_numbers_stay_numbers_even_when_negative():
    assert safe_cell(-16.0) == -16.0
    assert safe_cell(3) == 3
    assert safe_cell(True) is True


def test_none_becomes_an_empty_cell():
    assert safe_cell(None) == ""


# ---------- slugify: safe file names ----------

@pytest.mark.parametrize("name, expected", [
    ("example-shop", "example-shop"),
    ("My Shop (Nairobi)", "my-shop-nairobi"),
    ("Café Crème", "cafe-creme"),
    ("../../etc/passwd", "etc-passwd"),
    ("a/b\\c", "a-b-c"),
    ("", "site"),
    ("日本語", "site"),
])
def test_slugify(name, expected):
    assert slugify(name) == expected


# ---------- tables ----------

def test_items_table_uses_preferred_columns_then_extras_in_order():
    records = [{"price": "$1", "name": "A", "price_value": 1.0}, {"name": "B", "extra": "x"}]
    columns, rows = items_table(records, preferred_columns=["name", "price"])
    assert columns == ["name", "price", "price_value", "extra"]
    assert rows[1] == ["B", None, None, "x"]


def test_empty_run_still_has_a_header():
    columns, rows = items_table([], preferred_columns=["name", "price"])
    assert columns == ["name", "price"] and rows == []


def test_columns_that_no_record_has_still_appear():
    columns, _ = items_table([{"name": "A"}], preferred_columns=["name", "stock"])
    assert columns == ["name", "stock"]


SETTINGS = TrackingSettings(site="shop", key_fields=("name",), watch_fields=("price", "stock"),
                            price_fields=("price",))


def rec(name, price="$10.00", stock="In stock"):
    return {"name": name, "price": price, "stock": stock}


def sample_changes():
    ok = RunReport(pages_scraped=1)
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec("Kettle", "$100.00"), rec("Mug"), rec("Lamp", "$30.00")], ok)
        apply_run(store, SETTINGS, [rec("Kettle", "$84.00", "Low"), rec("Mug")], ok)   # lamp removed
        out = apply_run(store, SETTINGS, [rec("Kettle", "$84.00", "Low"), rec("Mug"),
                                          rec("Lamp", "$24.00"), rec("Clock")], ok)
    return changes_to_dict(out, SETTINGS)


def test_changes_table_flattens_every_kind():
    columns, rows = changes_table(sample_changes())
    assert columns == CHANGE_COLUMNS
    by_kind = {}
    for row in rows:
        by_kind.setdefault(row[0], []).append(row)
    assert by_kind["new"] == [["new", "Clock", None, None, None, None]]
    assert by_kind["returned"] == [["returned", "Lamp", "price", "$30.00", "$24.00", -20.0]]


def test_changed_item_gives_one_row_per_field():
    ok = RunReport(pages_scraped=1)
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec("Kettle", "$100.00", "In stock")], ok)
        out = apply_run(store, SETTINGS, [rec("Kettle", "$84.00", "Low")], ok)
    _, rows = changes_table(changes_to_dict(out, SETTINGS))
    assert sorted(r[2] for r in rows) == ["price", "stock"]
    assert all(r[0] == "changed" and r[1] == "Kettle" for r in rows)


def test_changes_table_with_nothing_is_just_a_header():
    assert changes_table(None) == (CHANGE_COLUMNS, [])


# ---------- CSV writing ----------

def test_csv_has_a_byte_order_mark_so_excel_reads_unicode(tmp_path):
    path = write_csv(tmp_path / "a.csv", ["name"], [["Café Crème – KES 1,200"]])
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert read_csv(path)[1] == ["Café Crème – KES 1,200"]


def test_csv_round_trips_commas_quotes_and_line_breaks(tmp_path):
    nasty = 'He said "hi", then\nleft'
    path = write_csv(tmp_path / "a.csv", ["x", "y"], [[nasty, "plain"]])
    assert read_csv(path)[1] == [nasty, "plain"]


def test_csv_neutralises_formulas_in_values_and_headers(tmp_path):
    path = write_csv(tmp_path / "a.csv", ["=evil"], [["=HYPERLINK(\"x\")"]])
    header, row = read_csv(path)
    assert header == ["'=evil"] and row == ["'=HYPERLINK(\"x\")"]


def test_csv_numbers_and_none(tmp_path):
    path = write_csv(tmp_path / "a.csv", ["n", "p"], [[1200.5, None]])
    assert read_csv(path)[1] == ["1200.5", ""]


# ---------- atomic writing ----------

def test_failed_write_leaves_no_file_and_no_temp_files(tmp_path):
    class Unserialisable:
        pass

    with pytest.raises(TypeError):
        write_json(tmp_path / "a.json", {"x": Unserialisable()})
    assert list(tmp_path.iterdir()) == []


def test_failed_write_does_not_destroy_the_previous_good_file(tmp_path):
    target = tmp_path / "a.json"
    write_json(target, {"good": True})

    class Unserialisable:
        pass

    with pytest.raises(TypeError):
        write_json(target, {"x": Unserialisable()})
    assert json.loads(target.read_text()) == {"good": True}
    assert [p.name for p in tmp_path.iterdir()] == ["a.json"]


def test_successful_write_leaves_no_temp_files(tmp_path):
    write_csv(tmp_path / "a.csv", ["x"], [[1]])
    assert [p.name for p in tmp_path.iterdir()] == ["a.csv"]


# ---------- export_run ----------

def test_export_creates_the_folder_and_writes_each_format(tmp_path):
    settings = ExportSettings(directory=str(tmp_path / "out" / "deep"), formats=("csv", "json"))
    files = export_run(settings, "Example Shop", [rec("A")], changes=sample_changes())
    names = sorted(p.name for p in files)
    assert names == ["example-shop_changes.csv", "example-shop_changes.json",
                     "example-shop_items.csv", "example-shop_items.json"]
    assert all(p.exists() for p in files)


def test_without_tracking_only_item_files_are_written(tmp_path):
    settings = ExportSettings(directory=str(tmp_path), formats=("csv", "json"))
    files = export_run(settings, "shop", [rec("A")], changes=None)
    assert sorted(p.name for p in files) == ["shop_items.csv", "shop_items.json"]


def test_only_the_requested_formats_are_written(tmp_path):
    files = export_run(ExportSettings(directory=str(tmp_path), formats=("json",)),
                       "shop", [rec("A")])
    assert [p.suffix for p in files] == [".json"]


def test_latest_mode_overwrites_the_same_files(tmp_path):
    settings = ExportSettings(directory=str(tmp_path), formats=("csv",))
    export_run(settings, "shop", [rec("First")])
    export_run(settings, "shop", [rec("Second")])
    assert [p.name for p in tmp_path.iterdir()] == ["shop_items.csv"]
    assert read_csv(tmp_path / "shop_items.csv")[1][0] == "Second"


def test_history_mode_keeps_one_set_per_run(tmp_path):
    settings = ExportSettings(directory=str(tmp_path), formats=("csv",), keep_history=True)
    t1 = datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
    export_run(settings, "shop", [rec("A")], now=t1)
    export_run(settings, "shop", [rec("B")], now=t2)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "shop_20261128-090000_items.csv", "shop_20261129-090000_items.csv"]


def test_a_malicious_site_name_cannot_escape_the_export_folder(tmp_path):
    folder = tmp_path / "exports"
    files = export_run(ExportSettings(directory=str(folder), formats=("csv",)),
                       "../../evil", [rec("A")])
    assert all(folder in p.parents for p in files)
    assert not (tmp_path / "evil_items.csv").exists()


def test_empty_run_exports_a_header_only_file(tmp_path):
    files = export_run(ExportSettings(directory=str(tmp_path), formats=("csv",)),
                       "shop", [], columns=["name", "price"])
    assert read_csv(files[0]) == [["name", "price"]]


def test_item_csv_contents_match_the_records(tmp_path):
    files = export_run(ExportSettings(directory=str(tmp_path), formats=("csv",)),
                       "shop", [rec("Kettle", "$84.00")], columns=["name", "price", "stock"])
    assert read_csv(files[0]) == [["name", "price", "stock"], ["Kettle", "$84.00", "In stock"]]


def test_unknown_format_is_refused(tmp_path):
    with pytest.raises(ValueError, match="Unknown export format"):
        export_run(ExportSettings(directory=str(tmp_path), formats=("pdf",)), "shop", [])


def test_export_error_when_the_folder_cannot_be_made(tmp_path):
    blocker = tmp_path / "file.txt"
    blocker.write_text("i am a file, not a folder")
    with pytest.raises(OSError):
        export_run(ExportSettings(directory=str(blocker / "sub"), formats=("csv",)), "shop", [])


def test_supported_formats_list():
    assert set(EXPORT_FORMATS) == {"csv", "json", "xlsx"}