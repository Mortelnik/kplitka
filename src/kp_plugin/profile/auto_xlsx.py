"""Map the automotive pilot workbook to the inputs of R2."""

import hashlib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from kp_plugin.engine.catalog_units import decimal_value, unit_code
from kp_plugin.profile.pilot_xlsx import read_pilot_sheets, table_records, workbook_date
from kp_plugin.profile.pricing_rules import price_tax, workbook_rules
from kp_plugin.profile.seller import seller_from_workbook
from kp_plugin.profile.validator import seller_name_conflict

POLICY_SHEET = "Правила и поставка"
SHEETS = ("Каталог", "Прайс", "Остатки", POLICY_SHEET)


@dataclass(frozen=True)
class AutoProfile:
    version: str
    pricing: dict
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


def load_auto_profile(path: Path):
    if path.suffix.casefold() != ".xlsx" or path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Нужен файл учебного профиля XLSX размером до 16 МБ")
    content = path.read_bytes()
    sheets, base = read_pilot_sheets(content, SHEETS)
    conditions = index_skus(table_records(sheets[POLICY_SHEET], "Условие"))
    seller_name = str(conditions.get("Название продавца", (None, {}))[1].get("Значение") or "").strip()
    seller = seller_from_workbook(content)
    if conflict := seller_name_conflict(seller_name, seller.get("company")):
        raise ValueError(f"/seller/company — {conflict}")
    catalog_rows = index_skus(table_records(sheets["Каталог"], "Артикул / ID авто"))
    catalog = {}
    for sku, (number, row) in catalog_rows.items():
        if unit_code(row.get("Ед. продажи")) != "pcs" or not row.get("Марка") or not row.get("Модель"):
            raise ValueError(f"Уточните автомобиль или единицу продажи: {sku}")
        name = " ".join(str(row[key]) for key in ("Марка", "Модель", "Комплектация") if row.get(key))
        status = str(row.get("Статус") or ("active" if "Статус" not in row else "")).strip().casefold()
        catalog[sku] = {"name": name, "unit": "pcs", "category": row.get("Категория"),
                        "status": {"активен": "active", "неактивен": "inactive"}.get(status, status),
                        "min_qty": row.get("Мин. партия, шт."), "max_qty": row.get("Макс. партия, шт."),
                        "source_ref": source("Каталог", number, sku)}

    prices = {}
    for number, row in table_records(sheets["Прайс"], "Артикул / ID"):
        sku = row["Артикул / ID"]
        price = {"unit_price": str(row["Цена за единицу"]) if row["Цена за единицу"] is not None else None,
                 "unit": unit_code(row["Ед. цены"]), "currency": row["Валюта"],
                 "valid_from": workbook_date(row["Действует с"], base).isoformat(),
                 "valid_to": workbook_date(row["Действует по"], base).isoformat(),
                 "source_ref": source("Прайс", number, row["Источник"]) if row.get("Источник") else None,
                 **price_tax(row.get("НДС в цене"), row.get("Ставка НДС"))}
        prices.setdefault(sku, []).append(price)

    stocks = {}
    seen = set()
    for number, row in table_records(sheets["Остатки"], "Артикул / ID"):
        sku = row["Артикул / ID"]
        if str(row["Статус"]).strip().casefold() != "в наличии":
            continue
        snapshot = workbook_date(row["Актуально на"], base).isoformat()
        key = (sku, row["Площадка"], snapshot)
        if key in seen or not row["Площадка"] or not row.get("Источник"):
            raise ValueError(f"Дублируется остаток или нет подтверждённой площадки: {sku}")
        seen.add(key)
        stock, reserved, free = (decimal_value(row[column], column)
                                 for column in ("Всего, шт.", "Резерв, шт.", "Доступно, шт."))
        if any(value != value.to_integral_value() for value in (stock, reserved, free)) or stock - reserved != free:
            raise ValueError(f"Расходятся остатки и резервы: {sku}")
        stocks.setdefault(sku, []).append({"snapshot_date": snapshot, "on_hand": str(stock), "reserved": str(reserved),
                                          "availability_status": "in_stock",
                                          "source_ref": source("Остатки", number, row["Источник"])})

    rules = workbook_rules({label: {"number": number, "value": row.get("Значение")}
                            for label, (number, row) in conditions.items()})
    rules["delivery_tariffs"] = tariff_rows(sheets[POLICY_SHEET], conditions, base)
    if seller_name:
        rules["seller_name"] = seller_name
    return AutoProfile("sha256:" + hashlib.sha256(content).hexdigest(),
                       {"catalog": catalog, "prices": prices, "stocks": stocks, "rules": rules,
                        "stock_policy": "dated_workbook", "seller": seller}, seller)
