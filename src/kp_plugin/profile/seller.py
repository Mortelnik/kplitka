"""Seller and signatory labels filled by the operator in the profile workbook."""

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from kp_plugin.profile.pilot_xlsx import read_pilot_sheets, table_records, xml_part

SELLER_SHEET = "Реквизиты КП"
SELLER_FIELDS = {
    "Название компании": "company",
    "Телефон": "phone",
    "Электронная почта": "email",
    "ФИО подписанта": "signer",
    "Должность подписанта": "title",
}


def seller_from_workbook(content: bytes) -> dict[str, str]:
    with ZipFile(BytesIO(content)) as archive:
        workbook = xml_part(archive, "xl/workbook.xml")
        if not any(node.get("name") == SELLER_SHEET for node in workbook.iter()):
            return {}
    sheets, _ = read_pilot_sheets(content, (SELLER_SHEET,))
    result = {}
    seen = set()
    for _, row in table_records(sheets[SELLER_SHEET], "Поле"):
        field = SELLER_FIELDS.get(row["Поле"])
        if field is None:
            continue
        if field in seen:
            raise ValueError(f"Дублируется поле реквизитов: {row['Поле']}")
        seen.add(field)
        raw = row.get("Значение")
        if raw is not None and str(raw).strip():
            if not isinstance(raw, str):
                raise TypeError(f"Введите реквизит как текст: {row['Поле']}")
            result[field] = " ".join(raw.split())
    return result


def read_seller(path: Path) -> dict[str, str]:
    if path.suffix.casefold() != ".xlsx" or path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Для реквизитов требуется Excel-файл XLSX размером до 16 МБ")
    return seller_from_workbook(path.read_bytes())
