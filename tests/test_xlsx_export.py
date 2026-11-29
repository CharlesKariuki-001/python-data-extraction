import sys
import zipfile
from datetime import datetime, timezone

import pytest
from openpyxl import load_workbook

from src.exporters import ExportError, ExportSettings, export_run
from src.extractor import RunReport
from src.monitor import apply_run, changes_to_dict
from src.store import Store
from src.tracking import TrackingSettings

NOW = datetime(2026, 11, 28, 9, 30, tzinfo=timezone.utc)
SETTINGS = TrackingSettings(site="shop", key_fields=("name",), watch_fields=("price", "stock"),
                            price_fields=("price",))
OK = RunReport(pages_scraped=1)


def rec(name, price="$10.00", stock="In stock", **extra):
    record = {"name": name, "price": price, "stock": stock}
    record.update(extra)
    return record


def with_value(record):
    """Records as the cleaner produces them: price text plus a parsed number."""
    digits = "".join(ch for ch in record["price"] if ch.isdigit() or ch == ".")
    return {**record, "price_value": float(digits) if digits else None}


def run_changes():
    """Three runs. The last one has a price change, a removal, a return and a new item."""
    first = [with_value(rec("Kettle", "$100.00")), with_value(rec("Mug", "$12.00", None)),
             with_value(rec("Lamp", "$30.00")), with_value(rec("Clock", "$20.00"))]
    second = [with_value(rec("Kettle", "$84.00")), with_value(rec("Mug", "$12.00", None)),
              with_value(rec("Clock", "$20.00"))]                                  # Lamp vanishes
    final = [with_value(rec("Kettle", "$70.00")), with_value(rec("Mug", "$12.00", None)),
             with_value(rec("Lamp", "$24.00")),                                    # Lamp returns
             with_value(rec("Fan", "$50.00"))]                                     # Fan is new; Clock vanishes
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, first, OK)
        apply_run(store, SETTINGS, second, OK)
        out = apply_run(store, SETTINGS, final, OK)
    return final, changes_to_dict(out, SETTINGS)


def build(tmp_path, records, changes=None, columns=("name", "price", "stock")):
    files = export_run(ExportSettings(directory=str(tmp_path), formats=("xlsx",)),
                       "Example Shop", records, changes=changes, columns=list(columns), now=NOW)
    assert [f.name for f in files] == ["example-shop.xlsx"]
    return files[0], load_workbook(files[0])


def sheet_rows(ws):
    return [[c.value for c in row] for row in ws.iter_rows()]


# ---------- structure ----------

def test_with_tracking_the_workbook_has_every_tab_in_order(tmp_path):
    records, changes = run_changes()
    _, wb = build(tmp_path, records, changes)
    assert wb.sheetnames == ["Summary", "Items", "New", "Changed", "Removed", "Returned"]


def test_without_tracking_there_are_only_summary_and_items(tmp_path):
    _, wb = build(tmp_path, [rec("A")])
    assert wb.sheetnames == ["Summary", "Items"]
    summary = dict(row[:2] for row in sheet_rows(wb["Summary"])[2:])
    assert summary["Change tracking"] == "Not enabled for this site"
    assert summary["Items found"] == 1


# ---------- the data tabs ----------

def test_items_tab_has_header_data_and_real_numbers(tmp_path):
    records, changes = run_changes()
    _, wb = build(tmp_path, records, changes, columns=("name", "price", "stock"))
    rows = sheet_rows(wb["Items"])
    assert rows[0] == ["name", "price", "stock", "price_value"]
    kettle = next(r for r in rows if r[0] == "Kettle")
    assert kettle[1] == "$70.00"
    assert kettle[3] == 70 and isinstance(kettle[3], (int, float))     # a number, not text
    mug = next(r for r in rows if r[0] == "Mug")
    assert mug[2] is None                                           # optional field left empty


def test_changed_tab_has_one_row_per_field_and_a_numeric_percent(tmp_path):
    records, changes = run_changes()
    _, wb = build(tmp_path, records, changes)
    ws = wb["Changed"]
    rows = sheet_rows(ws)
    assert rows[0] == ["item", "field", "old_value", "new_value", "percent_change"]
    assert rows[1] == ["Kettle", "price", "$84.00", "$70.00", -16.67]
    assert len(rows) == 2                                           # only Kettle changed
    assert ws["E2"].number_format == '0.00"%"'


def test_new_removed_and_returned_tabs(tmp_path):
    records, changes = run_changes()
    _, wb = build(tmp_path, records, changes)
    assert [r[0] for r in sheet_rows(wb["New"])[1:]] == ["Fan"]
    removed = sheet_rows(wb["Removed"])
    assert removed[0][:3] == ["name", "price", "stock"]
    assert [r[0] for r in removed[1:]] == ["Clock"]
    assert removed[1][1] == "$20.00"                                # its last known details
    returned = sheet_rows(wb["Returned"])
    assert returned[1] == ["Lamp", "price", "$30.00", "$24.00", -20.0]


def test_empty_tabs_still_have_a_header(tmp_path):
    _, changes = run_changes()
    records = [rec("A")]
    quiet = dict(changes, removed=[], counts=dict(changes["counts"], removed=0))
    _, wb = build(tmp_path, records, quiet)
    assert sheet_rows(wb["Removed"]) == [["name", "price", "stock"]]


def test_parsed_price_columns_get_a_thousands_format(tmp_path):
    records = [with_value(rec("Big", "KES 1,200.50"))]
    records[0]["price_value"] = 1200.5
    _, wb = build(tmp_path, records)
    ws = wb["Items"]
    assert ws["D2"].number_format == "#,##0.00"


# ---------- the summary tab ----------

def test_summary_tab_reports_the_run(tmp_path):
    records, changes = run_changes()
    _, wb = build(tmp_path, records, changes)
    summary = dict(row[:2] for row in sheet_rows(wb["Summary"])[2:])
    assert summary["Site"] == "Example Shop"
    assert summary["Generated"] == "2026-11-28 09:30 UTC"
    assert summary["Run type"] == "Regular run"
    assert summary["Scrape"] == "Complete"
    assert summary["Suspicious"] == "No"
    assert (summary["New"], summary["Changed"], summary["Removed"], summary["Returned"]) == (1, 1, 1, 1)


def test_summary_says_so_for_a_first_run_an_incomplete_scrape_and_a_suspicious_run(tmp_path):
    with Store(":memory:") as store:
        out = apply_run(store, SETTINGS, [rec("A")], OK)
    _, wb = build(tmp_path, [rec("A")], changes_to_dict(out, SETTINGS))
    summary = dict(row[:2] for row in sheet_rows(wb["Summary"])[2:])
    assert summary["Run type"].startswith("First run")

    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec(f"i{n}") for n in range(10)], OK)
        out = apply_run(store, SETTINGS, [], OK)
    _, wb = build(tmp_path, [], changes_to_dict(out, SETTINGS))
    summary = dict(row[:2] for row in sheet_rows(wb["Summary"])[2:])
    assert summary["Suspicious"].startswith("Yes: ")
    assert summary["Removals held back"] == 10

    bad = RunReport(pages_scraped=1, failed_urls=["https://x/p2"])
    with Store(":memory:") as store:
        apply_run(store, SETTINGS, [rec("A")], OK)
        out = apply_run(store, SETTINGS, [rec("A")], bad)
    _, wb = build(tmp_path, [rec("A")], changes_to_dict(out, SETTINGS))
    summary = dict(row[:2] for row in sheet_rows(wb["Summary"])[2:])
    assert summary["Scrape"].startswith("Incomplete")


# ---------- safety ----------

def test_formula_text_is_stored_as_text_and_never_as_a_formula(tmp_path):
    evil = '=HYPERLINK("http://evil.test","Click for a discount")'
    path, wb = build(tmp_path, [rec(evil), rec("+1+1"), rec("@SUM(A1)")])
    ws = wb["Items"]
    assert ws["A2"].value == evil and ws["A2"].data_type == "s"
    assert ws["A3"].value == "+1+1" and ws["A3"].data_type == "s"
    with zipfile.ZipFile(path) as z:                         # look at the raw file, too
        sheet_xml = z.read("xl/worksheets/sheet2.xml").decode()
    assert "<f>" not in sheet_xml and "<f " not in sheet_xml


def test_a_malicious_site_name_cannot_become_a_formula_either(tmp_path):
    files = export_run(ExportSettings(directory=str(tmp_path), formats=("xlsx",)),
                       "=1+1", [rec("A")], now=NOW)
    wb = load_workbook(files[0])
    cell = wb["Summary"]["B3"]
    assert cell.value == "=1+1" and cell.data_type == "s"


def test_illegal_control_characters_are_removed_instead_of_crashing(tmp_path):
    _, wb = build(tmp_path, [rec("Bell\x07 and null\x00 chars")])
    assert wb["Items"]["A2"].value == "Bell and null chars"


def test_overlong_text_is_shortened_to_fit_excels_limit(tmp_path):
    _, wb = build(tmp_path, [rec("x" * 40000)])
    value = wb["Items"]["A2"].value
    assert len(value) <= 32000 and value.endswith("…")


def test_unicode_survives(tmp_path):
    _, wb = build(tmp_path, [rec("Café Crème", "KES 1,200 – sale")])
    assert wb["Items"]["A2"].value == "Café Crème"
    assert wb["Items"]["B2"].value == "KES 1,200 – sale"


def test_nan_and_infinity_become_text_not_a_corrupt_file(tmp_path):
    _, wb = build(tmp_path, [{**rec("A"), "price_value": float("nan")}])
    assert wb["Items"]["D2"].value == "nan"


# ---------- presentation ----------

def test_header_is_styled_frozen_and_filterable(tmp_path):
    records, changes = run_changes()
    _, wb = build(tmp_path, records, changes)
    ws = wb["Items"]
    assert ws["A1"].font.bold is True
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref.startswith("A1:")


def test_columns_are_sized_to_their_content_with_a_cap(tmp_path):
    _, wb = build(tmp_path, [rec("A very long product name " * 10)])
    width = wb["Items"].column_dimensions["A"].width
    assert 8 <= width <= 60


# ---------- file handling ----------

def test_workbook_is_written_atomically(tmp_path):
    path, _ = build(tmp_path, [rec("A")])
    assert sorted(p.name for p in tmp_path.iterdir()) == ["example-shop.xlsx"]
    build(tmp_path, [rec("B")])                               # overwrite in place
    assert sorted(p.name for p in tmp_path.iterdir()) == ["example-shop.xlsx"]
    assert load_workbook(path)["Items"]["A2"].value == "B"


def test_xlsx_sits_alongside_the_other_formats(tmp_path):
    records, changes = run_changes()
    files = export_run(ExportSettings(directory=str(tmp_path), formats=("csv", "xlsx")),
                       "shop", records, changes=changes, now=NOW)
    assert sorted(p.name for p in files) == ["shop.xlsx", "shop_changes.csv", "shop_items.csv"]


def test_history_mode_stamps_the_workbook_name(tmp_path):
    files = export_run(ExportSettings(directory=str(tmp_path), formats=("xlsx",), keep_history=True),
                       "shop", [rec("A")], now=NOW)
    assert files[0].name == "shop_20261128-093000.xlsx"


def test_missing_openpyxl_gives_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "src.xlsx_export", None)     # makes the import fail
    with pytest.raises(ExportError, match="pip install openpyxl"):
        export_run(ExportSettings(directory=str(tmp_path), formats=("xlsx",)), "shop", [rec("A")])
    assert list(tmp_path.iterdir()) == []


def test_every_tab_prints_landscape_one_page_wide(tmp_path):
    records, changes = run_changes()
    _, wb = build(tmp_path, records, changes)
    for ws in wb.worksheets:
        assert ws.page_setup.orientation == "landscape"
        assert ws.page_setup.fitToWidth == 1 and ws.page_setup.fitToHeight == 0
        assert ws.sheet_properties.pageSetUpPr.fitToPage is True