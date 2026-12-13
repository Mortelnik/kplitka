"""Read the literal cells of the pilot XLSX format without executing formulas."""

import posixpath
import re
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MAX_XML_BYTES = 8 * 1024 * 1024


def xml_part(archive, name):
    if archive.getinfo(name).file_size > MAX_XML_BYTES:
        raise ValueError(f"Слишком большой лист XLSX: {name}")
    content = archive.read(name)
    if b"\0" in content or re.search(rb"<!\s*(DOCTYPE|ENTITY)", content, re.IGNORECASE):
        raise ValueError("Разрешён только XLSX с XML UTF-8 без DTD")
    return ET.fromstring(content)


def rich_text(element):
    return "".join(node.text or "" for node in element.iter(SHEET_NS + "t"))


def cell_value(cell, shared):
    kind = cell.get("t", "n")
    value = cell.findtext(SHEET_NS + "v")
    if cell.find(SHEET_NS + "f") is not None or kind in {"e", "b"}:
        return None  # Additional worksheet calculations are not profile inputs.
    if kind == "inlineStr":
        return rich_text(cell)
    if kind == "s" and value is not None:
        return shared[int(value)]
    if kind == "n" and value is not None:
        return Decimal(value)
    return value


def read_pilot_sheets(content, sheet_names):
    with ZipFile(BytesIO(content)) as archive:
        workbook = xml_part(archive, "xl/workbook.xml")
        links = {
            rel.get("Id"): rel.get("Target") for rel in xml_part(archive, "xl/_rels/workbook.xml.rels")
            if rel.get("TargetMode") != "External" and rel.get("Type", "").endswith("/worksheet")
        }
        sheets = {sheet.get("name"): sheet.get(REL_NS + "id")
                  for sheet in workbook.findall(f"{SHEET_NS}sheets/{SHEET_NS}sheet")}
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared = [rich_text(item) for item in xml_part(archive, "xl/sharedStrings.xml")]
        epoch = workbook.find(SHEET_NS + "workbookPr")
        base = date(1904, 1, 1) if epoch is not None and epoch.get("date1904") in ("1", "true") else date(1899, 12, 30)
        result = {}
        for name in sheet_names:
            target = links.get(sheets.get(name))
            if not target:
                raise ValueError(f"Не найден лист «{name}»")
            path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join("xl", target))
            if not path.startswith("xl/worksheets/"):
                raise ValueError(f"Некорректная ссылка на лист «{name}»")
            result[name] = [
                (row.get("r"), {cell.get("r").rstrip("0123456789"): cell_value(cell, shared)
                                for cell in row.findall(SHEET_NS + "c")})
                for row in xml_part(archive, path).findall(f"{SHEET_NS}sheetData/{SHEET_NS}row")
            ]
        return result, base


def workbook_date(value, base):
    if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value() and value >= 61:
        return base + timedelta(days=int(value))
    if isinstance(value, str):
        return date.fromisoformat(value.split("T", 1)[0].strip())
    raise ValueError("Укажите дату в Excel или в формате ГГГГ-ММ-ДД")


def table_records(rows, first_header):
    """Match columns by their labels so user-visible positions can move."""
    headers = None
    for row_number, cells in rows:
        if headers is None:
            if first_header in cells.values():
                labels = [str(value).strip() for value in cells.values() if value is not None]
                if len(labels) != len(set(labels)):
                    raise ValueError("Дублируются колонки листа")
                headers = {str(value).strip(): column for column, value in cells.items() if value is not None}
        elif cells.get(headers[first_header]) is not None:
            yield row_number, {label: cells.get(column) for label, column in headers.items()}
    if headers is None:
        raise ValueError(f"Не найдена колонка «{first_header}»")
