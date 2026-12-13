"""Read operator-maintained counterparty dates from an external CSV profile."""

import csv
from datetime import date
from pathlib import Path

FIELDS = (
    "counterparty_id", "company", "inn", "contact_name", "phone", "email",
    "first_deal_on", "last_deal_on", "first_deal_confirmed", "source_ref",
)


def confirmed_first_deal(path: Path, counterparty_id: str, as_of: date) -> tuple[date, str]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("Некорректный заголовок таблицы контрагентов")
        if not set(FIELDS).issubset(reader.fieldnames):
            raise ValueError("В таблице контрагентов отсутствуют обязательные столбцы")
        matching = [row for row in reader if row["counterparty_id"] == counterparty_id]
    if len(matching) != 1:
        raise ValueError("Требуется одна запись с выбранным ID контрагента")
    row = matching[0]
    source = (row["source_ref"] or "").strip()
    if row["first_deal_confirmed"] != "да" or not source or not row["first_deal_on"]:
        raise ValueError("Требуется подтверждённая дата первой сделки и её источник")
    first = date.fromisoformat(row["first_deal_on"])
    last = date.fromisoformat(row["last_deal_on"]) if row["last_deal_on"] else first
    if not first <= last <= as_of or (first.month, first.day) == (2, 29):
        raise ValueError("Даты сделок требуют проверки")
    return first, source
