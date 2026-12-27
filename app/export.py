"""报表导出：Excel / CSV。"""

import csv
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def _headers(columns: list[dict]) -> list[str]:
    return [str(c.get("label") or c.get("name") or "") for c in columns]


def _cell_text(value) -> str:
    return "" if value is None else str(value)


def to_excel(columns: list[dict], rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "报表"
    headers = _headers(columns)
    ws.append(headers)

    header_font = Font(bold=True, color="1F2937")
    header_fill = PatternFill("solid", fgColor="E8EEF9")
    thin = Side(style="thin", color="D0D7E2")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

    for row in rows:
        ws.append([None if v is None else v for v in row])

    widths = [min(max(len(str(h)) * 2, 10), 40) for h in headers]
    for r_idx, row in enumerate(rows, start=2):
        for c_idx, value in enumerate(row, start=1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.border = border
            text = _cell_text(value)
            widths[c_idx - 1] = min(max(widths[c_idx - 1], len(text) + 2), 50)

    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width

    ws.freeze_panes = "A2"
    if headers:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def to_csv(columns: list[dict], rows: list[list]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(_headers(columns))
    for row in rows:
        writer.writerow([_cell_text(v) for v in row])
    return buffer.getvalue().encode("utf-8-sig")
