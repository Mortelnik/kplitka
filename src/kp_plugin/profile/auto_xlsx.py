"""Map the automotive pilot workbook to the inputs of R2."""

import hashlib
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from kp_plugin.engine.catalog_units import decimal_value, unit_code
from kp_plugin.profile.pilot_xlsx import read_pilot_sheets, table_records, workbook_date
from kp_plugin.profile.seller import seller_from_workbook

POLICY_SHEET = "Правила и поставка"
SHEETS = ("Каталог", "Прайс", "Остатки", POLICY_SHEET)


@dataclass(frozen=True)
class AutoProfile:
    version: str
    catalog: dict
    prices: dict
    available: dict
    rules: dict
    seller: dict[str, str]


def index_skus(records):
    result = {}
    for number, row in records:
        sku = str(next(iter(row.values()))).strip()
        if sku in result:
            raise ValueError(f"Повторяется артикул {sku}")
        result[sku] = (number, row)
    return result


def source(sheet, row, label):
    return f"{sheet}, строка {row}: {label}"


def tariff_rows(rows, conditions, base):
    # The optional tabular grid supports independent editable route and date rows.
    if any("Начало действия" in row.values() and "Направление" in row.values() for _, row in rows):
        entries = list(table_records(rows, "Направление"))
    else:
        def value(label):
            return conditions.get(label, (None, {}))[1].get("Значение")

        row, rate = conditions.get("Тариф доставки, ₽", (None, {}))
        label = rate.get("Источник / кто подтвердил")
        basis = value("Базис тарифа")
        if basis is None and isinstance(label, str) and "за заявку" in label.casefold():
            basis = "за заявку"
        entries = [(row, {
            "Направление": value("Направление доставки"), "Тариф, ₽": rate.get("Значение"),
            "Начало действия": value("Тариф действует с") or date.min.isoformat(),
            "Конец действия": value("Тариф действует по"), "Базис": basis, "Источник": label,
        })]

    result = []
    for number, row in entries:
        basis = {"за заявку": "per_order", "за авто": "per_unit"}.get(row.get("Базис"))
        required = ("Направление", "Тариф, ₽", "Начало действия", "Конец действия", "Источник")
        if not basis or any(row.get(name) is None or row[name] == "" for name in required):
            continue
        result.append({
            "destination": str(row["Направление"]).strip(), "currency": "RUB", "basis": basis,
            "gross_amount": str(decimal_value(row["Тариф, ₽"], "тариф доставки")),
            "valid_from": workbook_date(row["Начало действия"], base).isoformat(),
            "valid_to": workbook_date(row["Конец действия"], base).isoformat(),
            "source_ref": source(POLICY_SHEET, number, row["Источник"]),
        })
    return result


def template_discount(conditions):
    row, condition = conditions.get("Условия и предел скидок", (None, {}))
    value = condition.get("Значение")
    matched = re.fullmatch(r"Скидка(?: в примере)?\s+([0-9]+(?:[.,][0-9]+)?)\s*%", str(value), re.IGNORECASE)
    if not matched:
        raise ValueError("Укажите явный процент скидки в строке «Условия и предел скидок»")
    return {"percent": matched[1].replace(",", "."),
            "source_ref": source(POLICY_SHEET, row, "условия скидки")}


def load_auto_profile(path: Path, as_of: date, skus: set[str]):
    if path.suffix.casefold() != ".xlsx" or path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Нужен файл учебного профиля XLSX размером до 16 МБ")
    content = path.read_bytes()
    sheets, base = read_pilot_sheets(content, SHEETS)
    catalog_rows = index_skus(table_records(sheets["Каталог"], "Артикул / ID авто"))
    conditions = index_skus(table_records(sheets[POLICY_SHEET], "Условие"))
    catalog = {}
    for sku in sorted(skus):
        if sku not in catalog_rows:
            raise ValueError(f"Автомобиль {sku} отсутствует в каталоге")
        number, row = catalog_rows[sku]
        if unit_code(row.get("Ед. продажи")) != "pcs" or not row.get("Марка") or not row.get("Модель"):
            raise ValueError(f"Уточните автомобиль или единицу продажи: {sku}")
        name = " ".join(str(row[key]) for key in ("Марка", "Модель", "Комплектация") if row.get(key))
        catalog[sku] = {"name": name, "unit": "pcs", "source_ref": source("Каталог", number, sku)}

    prices = {}
    for number, row in table_records(sheets["Прайс"], "Артикул / ID"):
        sku = row["Артикул / ID"]
        if sku not in skus:
            continue
        start = workbook_date(row["Действует с"], base)
        end = workbook_date(row["Действует по"], base)
        if start > end:
            raise ValueError(f"Неверный период цены: {sku}")
        if not start <= as_of <= end:
            continue
        if sku in prices or row["Валюта"] != "RUB" or unit_code(row["Ед. цены"]) != "pcs":
            raise ValueError(f"Конфликт действующей цены, валюты или единицы: {sku}")
        tax_basis = str(row["НДС в цене"]).strip().casefold()
        if tax_basis == "не применяется" and row["Ставка НДС"] in (None, Decimal(0)):
            tax_rate, tax_basis = Decimal(0), "нет"
        else:
            if tax_basis not in ("да", "нет"):
                raise ValueError(f"Уточните налоговый базис: {sku}")
            tax_rate = decimal_value(row["Ставка НДС"], "доля НДС")
            if tax_rate > 1:
                raise ValueError(f"Укажите ставку НДС в процентной ячейке: {sku}")
        unit_price = decimal_value(row["Цена за единицу"], "цена за автомобиль")
        if not unit_price or not row.get("Источник"):
            raise ValueError(f"Уточните цену и её источник: {sku}")
        prices[sku] = {"unit_price": str(unit_price), "unit": "pcs", "tax_rate": str(tax_rate),
                       "tax_included": tax_basis, "source_ref": source("Прайс", number, row["Источник"])}
    if set(prices) != skus:
        raise ValueError("Для выбранных автомобилей нужны действующие цены")

    available = dict.fromkeys(skus, Decimal(0))
    seen = set()
    for _, row in table_records(sheets["Остатки"], "Артикул / ID"):
        sku = row["Артикул / ID"]
        if sku not in skus or str(row["Статус"]).strip().casefold() != "в наличии":
            continue
        if workbook_date(row["Актуально на"], base) != as_of:
            continue
        key = (sku, row["Площадка"])
        if key in seen or not row["Площадка"] or not row.get("Источник"):
            raise ValueError(f"Дублируется остаток или нет подтверждённой площадки: {sku}")
        seen.add(key)
        stock, reserved, free = (decimal_value(row[column], column)
                                 for column in ("Всего, шт.", "Резерв, шт.", "Доступно, шт."))
        if any(value != value.to_integral_value() for value in (stock, reserved, free)) or stock - reserved != free:
            raise ValueError(f"Расходятся остатки и резервы: {sku}")
        available[sku] += free

    return AutoProfile("sha256:" + hashlib.sha256(content).hexdigest(), catalog, prices, available,
                       {"piece_discount": template_discount(conditions),
                        "delivery_tariffs": tariff_rows(sheets[POLICY_SHEET], conditions, base)},
                       seller_from_workbook(content))
