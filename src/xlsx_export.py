"""
Excel export: one .xlsx workbook with a tab for each thing a client asks.

    Summary   what this run is, and the counts at a glance
    Items     everything found this run
    New       items that appeared
    Changed   one row per changed field, with old value, new value, % change
    Removed   items that disappeared (their last known details)
    Returned  items that came back

Without tracking there are only two tabs: Summary and Items.

Why this file is careful about text:
  * Excel evaluates a cell that starts with "=" as a FORMULA. We store all
    text explicitly as text, so a scraped value like =HYPERLINK(...) is
    shown as plain words and never runs. (No apostrophe is added here:
    in a .xlsx file it would show up as a visible character.)
  * Some control characters are illegal inside .xlsx files and would make
    the library crash. They are stripped.
  * Excel cannot hold more than 32,767 characters in one cell. Longer text
    is shortened rather than producing a file Excel calls "corrupt".
  * Numbers stay real numbers, so the client can sort, sum and chart them.
"""
from __future__ import annotations

import math
from datetime import datetime

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from src.exporters import CHANGE_COLUMNS, changes_table, items_table

MAX_CELL_CHARS = 32000          # Excel's hard limit is 32,767
MAX_COLUMN_WIDTH = 60
WIDTH_SAMPLE_ROWS = 200         # only look at the first rows when sizing columns

HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", start_color="305496")
PERCENT_FORMAT = '0.00"%"'      # the number -16.0 is shown as -16.00%
MONEY_FORMAT = "#,##0.00"

CHANGE_SHEET_COLUMNS = CHANGE_COLUMNS[1:]       # the tab name already says the change type


def _put(cell, value) -> None:
    """Write one value so that Excel can never treat it as a formula."""
    if value is None:
        return
    if isinstance(value, bool):
        cell.value = value
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            cell.value = str(value)         # nan / inf cannot be stored as numbers
            cell.data_type = "s"
            return
        cell.value = value
        return
    text = ILLEGAL_CHARACTERS_RE.sub("", str(value))
    if len(text) > MAX_CELL_CHARS:
        text = text[:MAX_CELL_CHARS - 1] + "…"
    cell.value = text
    cell.data_type = "s"                    # text, whatever it starts with


def _printable(ws) -> None:
    """Print landscape, one page wide, so columns never split across pages."""
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0           # as many pages tall as needed
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def _fit_widths(ws) -> None:
    for column_cells in ws.iter_cols(min_row=1, max_row=min(ws.max_row, WIDTH_SAMPLE_ROWS)):
        longest = max((len(str(c.value)) for c in column_cells if c.value is not None), default=0)
        letter = get_column_letter(column_cells[0].column)
        ws.column_dimensions[letter].width = min(max(longest + 2, 8), MAX_COLUMN_WIDTH)


def _fill_table(ws, columns, rows, formats=None) -> None:
    """A header row, the data, a frozen header and filter buttons."""
    formats = formats or {}
    for c, name in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=c)
        _put(cell, name)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(vertical="center")
    for r, row in enumerate(rows, start=2):
        for c, value in enumerate(row, start=1):
            cell = ws.cell(row=r, column=c)
            _put(cell, value)
            fmt = formats.get(columns[c - 1])
            if fmt and isinstance(value, (int, float)) and not isinstance(value, bool):
                cell.number_format = fmt
    if columns and rows:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{max(len(rows) + 1, 1)}"
    _fit_widths(ws)


def _money_formats(columns) -> dict:
    """Parsed price columns (named like price_value) get a thousands format."""
    return {c: MONEY_FORMAT for c in columns if str(c).endswith("_value")}


def _summary_sheet(ws, site, records, changes, now: datetime) -> None:
    ws.title = "Summary"
    ws["A1"].font = Font(bold=True, size=14)
    _put(ws["A1"], "Monitoring report")

    rows = [("Site", site), ("Generated", now.strftime("%Y-%m-%d %H:%M UTC"))]
    if changes is None:
        rows += [("Items found", len(records)),
                 ("Change tracking", "Not enabled for this site")]
    else:
        rows += [
            ("Run number", changes["run_id"]),
            ("Run type", "First run (starting point, no changes reported)"
             if changes["baseline"] else "Regular run"),
            ("Scrape", "Complete" if changes["scrape_complete"]
             else "Incomplete (some pages failed, so removals were not checked)"),
            ("Suspicious", f"Yes: {changes['suspicious_reason']}"
             if changes["suspicious"] else "No"),
            ("Items found", len(records)),
            ("New", changes["counts"]["new"]),
            ("Changed", changes["counts"]["changed"]),
            ("Removed", changes["counts"]["removed"]),
            ("Returned", changes["counts"]["returned"]),
        ]
        if changes["counts"]["held_back_removals"]:
            rows.append(("Removals held back", changes["counts"]["held_back_removals"]))

    for offset, (label, value) in enumerate(rows):
        row = 3 + offset
        _put(ws.cell(row=row, column=1), label)
        ws.cell(row=row, column=1).font = Font(bold=True)
        _put(ws.cell(row=row, column=2), value)
        ws.cell(row=row, column=2).alignment = Alignment(horizontal="left", wrap_text=True)
    ws.column_dimensions["A"].width = 22
    ws.column_dimensions["B"].width = 60


def write_xlsx(path, site: str, records, columns, changes, now: datetime) -> None:
    """Build the workbook and save it to `path` (the caller makes this atomic)."""
    wb = Workbook()
    _summary_sheet(wb.active, site, records, changes, now)

    item_columns, item_rows = items_table(records, columns)
    items = wb.create_sheet("Items")
    _fill_table(items, item_columns, item_rows, _money_formats(item_columns))

    if changes is not None:
        for title, kind in (("New", "new"), ("Changed", "changed"),
                            ("Removed", "removed"), ("Returned", "returned")):
            ws = wb.create_sheet(title)
            if kind in ("new", "removed"):
                # Whole-item tabs: show the item's details in the same columns as Items.
                cols, rows = items_table([i["record"] for i in changes[kind]], columns)
                _fill_table(ws, cols, rows, _money_formats(cols))
            else:
                _, all_rows = changes_table(changes)
                rows = [r[1:] for r in all_rows if r[0] == kind]
                _fill_table(ws, CHANGE_SHEET_COLUMNS, rows, {"percent_change": PERCENT_FORMAT})

    for ws in wb.worksheets:
        _printable(ws)
    wb.save(path)