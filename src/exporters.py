"""
Exporters: turn a run's results into files a client can open.

Two datasets are exported:
  * items    - everything the scraper found this run
  * changes  - what is new / changed / removed / returned (tracking only)

Three things here protect the client, and they are easy to get wrong:

1. SPREADSHEET FORMULA INJECTION. A scraped value that starts with "=",
   "+", "-" or "@" can be run as a formula when the file is opened in
   Excel. Attackers plant text like =HYPERLINK(...) on pages that get
   scraped. Every text cell is neutralised with a leading apostrophe.
2. UNICODE. CSV files are written with a byte-order mark so Excel shows
   "KES", "Café" and other non-English text correctly.
3. HALF-WRITTEN FILES. Every file is written to a temporary name and then
   renamed into place. A crash or a full disk never leaves a client with
   a broken file, and never destroys yesterday's good one.

The Excel workbook is built in xlsx_export.py (it needs openpyxl).
"""
from __future__ import annotations

import csv
import json
import os
import re
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# The formats this version can write. The config checks against this list.
EXPORT_FORMATS = ("csv", "json", "xlsx")

CHANGE_COLUMNS = ["change_type", "item", "field", "old_value", "new_value", "percent_change"]

# A cell starting with one of these may be treated as a formula by Excel.
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


class ExportError(Exception):
    """An export could not be produced for a reason other than the disk."""


@dataclass(frozen=True)
class ExportSettings:
    directory: str = "exports"
    formats: tuple = ("csv",)
    keep_history: bool = False      # False: overwrite the latest files. True: keep one set per run.


# ---------------------------------------------------------------- helpers

def safe_cell(value):
    """
    Make one value safe to put in a spreadsheet cell.
    None becomes empty. Numbers stay numbers. Text that could run as a
    formula gets a leading apostrophe, which shows as plain text.
    """
    if value is None:
        return ""
    if isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    if text.startswith(_FORMULA_STARTS):
        return "'" + text
    return text


def slugify(name: str) -> str:
    """
    A filesystem-safe version of a site name. Also blocks path tricks:
    a name like "../../etc" cannot make the tool write outside its folder.
    """
    ascii_name = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.casefold()).strip("-")
    return slug or "site"


def items_table(records, preferred_columns=()):
    """
    Turn a list of record dicts into (columns, rows).
    Columns: the preferred ones first (the config's field order, so an
    empty run still gets a proper header), then any extra keys in the
    order they first appear (such as price_value).
    """
    columns = list(preferred_columns)
    for record in records:
        for key in record:
            if key not in columns:
                columns.append(key)
    rows = [[record.get(c) for c in columns] for record in records]
    return columns, rows


def changes_table(changes: Optional[dict]):
    """
    Flatten the changes dictionary (from monitor.changes_to_dict) into
    spreadsheet rows. A changed item gives one row per changed field.
    """
    rows = []
    if not changes:
        return list(CHANGE_COLUMNS), rows
    for kind in ("new", "changed", "removed", "returned"):
        for item in changes.get(kind, []):
            if item["changes"]:
                for c in item["changes"]:
                    rows.append([kind, item["label"], c["field"], c["old"], c["new"], c["percent"]])
            else:
                rows.append([kind, item["label"], None, None, None, None])
    return list(CHANGE_COLUMNS), rows


@contextmanager
def _atomic_path(target: Path):
    """
    Yield a temporary path next to the target. If the block finishes, the
    temporary file replaces the target in one step. If it fails, the
    temporary file is deleted and the old target is untouched.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    os.close(fd)
    try:
        yield Path(temp_name)
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def write_csv(path, columns, rows) -> Path:
    path = Path(path)
    with _atomic_path(path) as temp:
        # utf-8-sig adds the byte-order mark Excel needs to read Unicode.
        with open(temp, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([safe_cell(c) for c in columns])
            for row in rows:
                writer.writerow([safe_cell(v) for v in row])
    return path


def write_xlsx_file(path, site, records, columns, changes, now) -> Path:
    """Write the Excel workbook (the openpyxl library is only needed for this)."""
    try:
        from src.xlsx_export import write_xlsx
    except ImportError as e:
        raise ExportError(
            "Excel export needs the openpyxl package. Install it with: pip install openpyxl"
        ) from e
    path = Path(path)
    with _atomic_path(path) as temp:
        write_xlsx(temp, site, records, columns, changes, now)
    return path


def write_json(path, data) -> Path:
    path = Path(path)
    with _atomic_path(path) as temp:
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    return path


# ------------------------------------------------------------- the export

def export_run(settings: ExportSettings, site: str, records, changes: Optional[dict] = None,
               columns=(), now: Optional[datetime] = None) -> list:
    """
    Write this run's results in every requested format. Returns the paths.

    records: the cleaned records from this run
    changes: monitor.changes_to_dict(...) output, or None when tracking is off
    columns: the config's field names, so an empty run still has a header
    now:     the time shown in the Excel summary and stamped into file
             names when keep_history is on
    """
    unknown = [f for f in settings.formats if f not in EXPORT_FORMATS]
    if unknown:
        raise ValueError(f"Unknown export format(s) {unknown}. Supported: {list(EXPORT_FORMATS)}")

    now = now or datetime.now(timezone.utc)
    directory = Path(settings.directory)
    stem = slugify(site)
    if settings.keep_history:
        stem = f"{stem}_{now.strftime('%Y%m%d-%H%M%S')}"

    item_columns, item_rows = items_table(records, columns)
    change_columns, change_rows = changes_table(changes)

    written = []
    for fmt in settings.formats:
        if fmt == "csv":
            written.append(write_csv(directory / f"{stem}_items.csv", item_columns, item_rows))
            if changes is not None:
                written.append(write_csv(directory / f"{stem}_changes.csv", change_columns, change_rows))
        elif fmt == "json":
            written.append(write_json(directory / f"{stem}_items.json", records))
            if changes is not None:
                written.append(write_json(directory / f"{stem}_changes.json", changes))
        elif fmt == "xlsx":
            written.append(write_xlsx_file(directory / f"{stem}.xlsx", site, records,
                                           list(columns), changes, now))
    return written