"""Excel export."""
from __future__ import annotations

import itertools
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

SEVERITY_FILL = {
    "error": PatternFill("solid", fgColor="F8CBAD"),
    "warning": PatternFill("solid", fgColor="FFE699"),
    "info": PatternFill("solid", fgColor="DDEBF7"),
    "ok": PatternFill("solid", fgColor="C6EFCE"),
}


def _cell(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, (int, float, date, Decimal)):
        return value
    s = ILLEGAL_CHARACTERS_RE.sub("", str(value))
    return s[:32767]


def write_xlsx_stream(path: Path | str, headers: list[str], rows, sheet_title: str = "Export",
                      info: dict | None = None, progress=None) -> int:
    """Write any number of rows (an iterator) with constant memory use. Returns the number of rows."""
    wb = Workbook(write_only=True)
    ws = wb.create_sheet((sheet_title or "Export")[:31])
    it = iter(rows)
    head = list(itertools.islice(it, 200))  # sample for the column widths
    for i, h in enumerate(headers, 1):
        sample = [len(str(h))] + [len(str(r[i - 1])) for r in head if r[i - 1] is not None]
        ws.column_dimensions[get_column_letter(i)].width = min(80, max(8, max(sample) + 2))
    ws.freeze_panes = "A2"
    header_cells = []
    for h in headers:
        c = WriteOnlyCell(ws, value=h)
        c.font = Font(bold=True)
        header_cells.append(c)
    ws.append(header_cells)
    sev_cols = {i for i, h in enumerate(headers) if h.lower() in ("severity", "level", "compliance")}
    count = 0
    for row in itertools.chain(head, it):
        values = []
        for i, v in enumerate(row):
            v = _cell(v)
            fill = SEVERITY_FILL.get(str(v).lower()) if i in sev_cols else None
            if fill:
                c = WriteOnlyCell(ws, value=v)
                c.fill = fill
                values.append(c)
            else:
                values.append(v)
        ws.append(values)
        count += 1
        if progress and count % 10000 == 0:
            progress(count)
    if headers:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count + 1}"
    if info:
        meta = wb.create_sheet("Info")
        for k, v in info.items():
            meta.append([k, _cell(v)])
    wb.save(path)
    return count


def write_xlsx(path: Path | str, headers: list[str], rows: list, sheet_title: str = "Export", info: dict | None = None) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = (sheet_title or "Export")[:31]
    ws.append(list(headers))
    for c in ws[1]:
        c.font = Font(bold=True)
    sev_cols = [i for i, h in enumerate(headers) if h.lower() in ("severity", "level", "compliance")]
    for row in rows:
        ws.append([_cell(v) for v in row])
        if sev_cols:
            r = ws.max_row
            for i in sev_cols:
                fill = SEVERITY_FILL.get(str(row[i]).lower())
                if fill:
                    ws.cell(row=r, column=i + 1).fill = fill
    ws.freeze_panes = "A2"
    if headers:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, ws.max_row)}"
    for i, h in enumerate(headers, 1):
        sample = [len(str(h))] + [len(str(r[i - 1])) for r in rows[:200] if r[i - 1] is not None]
        ws.column_dimensions[get_column_letter(i)].width = min(80, max(8, max(sample) + 2))
    if info:
        meta = wb.create_sheet("Info")
        for k, v in info.items():
            meta.append([k, _cell(v)])
    wb.save(path)
