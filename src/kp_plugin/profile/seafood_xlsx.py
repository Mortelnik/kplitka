"""Compile one validated seafood workbook into the file formats used by P2."""

import csv
import json
from decimal import Decimal

from kp_plugin.engine.catalog_units import decimal_value, unit_code
from kp_plugin.engine.order_calculation import OrderBlocked
from kp_plugin.profile.pilot_xlsx import read_pilot_sheets, table_records, workbook_date
from kp_plugin.profile.pricing_rules import vat_basis, workbook_rules
from kp_plugin.profile.seller import seller_from_workbook
from kp_plugin.profile.validator import seller_name_conflict

SHEETS = ("Каталог", "Прайс", "Остатки", "Правила и поставка")


def required(row, field):
    value = row.get(field)
    if value is None or not str(value).strip():
        raise ValueError(f"Заполните «{field}»")
    return str(value).strip()


def records(rows, header, convert, sheet, key):
    if sheet != "Правила и поставка":
        key_column = None
        for number, cells in rows:
            if key_column is None:
                key_column = next((column for column, value in cells.items() if value == header), None)
            elif not str(cells.get(key_column) or "").strip() and any(
                value is not None and str(value).strip() for value in cells.values()
            ):
                raise ValueError(f"{sheet}, строка {number}: заполните «{header}»")
    result = []
    seen = set()
    for number, row in table_records(rows, header):
        try:
            value = convert(row, number)
            identity = tuple(value[field] for field in key)
            if identity in seen:
                raise ValueError(f"Дублируется запись {identity}")
            seen.add(identity)
            result.append(value)
        except (ValueError, TypeError, OverflowError) as error:
            raise ValueError(f"{sheet}, строка {number}: {error}") from error
    if not result:
        raise ValueError(f"Лист «{sheet}» пуст")
    return result


def import_seafood(content, folder):
    if len(content) > 16 * 1024 * 1024:
        raise ValueError("Размер профиля XLSX превышает 16 МБ")
    sheets, epoch = read_pilot_sheets(content, SHEETS)
    policies = records(sheets["Правила и поставка"], "Условие", delivery_field,
                       "Правила и поставка", ("key",))
    fields = {row["key"]: row for row in policies}
    seller_name = str(fields.get("Название продавца", {}).get("value") or "").strip()
    company = seller_from_workbook(content).get("company")
    if conflict := seller_name_conflict(seller_name, company):
        raise ValueError(f"/seller/company — {conflict}")

    def source(sheet, number, row):
        return f"profile.xlsx, {sheet}!{number}: {required(row, 'Источник')}"

    def product(row, number):
        status = required(row, "Статус").casefold()
        if status not in {"активен", "неактивен"}:
            raise ValueError("Статус должен быть «Активен» или «Неактивен»")
        unit = required(row, "Ед. продажи")
        if unit.casefold() == "коробка":
            if decimal_value(required(row, "Тонн в ед. продажи"), "масса упаковки") <= 0:
                raise ValueError("Масса упаковки должна быть положительной")
            unit = "t"  # Order mass is normalized to tons; pricing has its own unit.
        unit = unit_code(unit)
        if unit not in {"t", "kg"}:
            raise ValueError("Для seafood требуется весовая единица")
        return {"product_id": required(row, "Артикул"), "name": required(row, "Название"),
                "category": required(row, "Категория"), "unit": unit,
                "description": row.get("Фасовка") or "", "sale_unit": required(row, "Ед. продажи"),
                "tons_per_sale_unit": row.get("Тонн в ед. продажи"),
                "min_qty": row.get("Мин. партия, т"), "max_qty": row.get("Макс. партия, т"), "bounds_unit": "t",
                "season": row.get("Сезон"), "container_capacity_tons": row.get("Вместимость контейнера, т"),
                "status": "active" if status == "активен" else "inactive", "source_ref": source("Каталог", number, row)}

    def price(row, number):
        unit = unit_code(required(row, "Ед. цены"))
        amount = decimal_value(required(row, "Цена за единицу"), "цена")
        rate = row.get("Ставка НДС")
        start, end = (workbook_date(row.get(field), epoch) for field in ("Действует с", "Действует по"))
        currency = required(row, "Валюта")
        if unit not in {"kg", "t"} or currency != "RUB" or amount <= 0 or start > end:
            raise ValueError("Проверьте единицу цены, валюту, сумму и период")
        return {"product_id": required(row, "Артикул / ID"), "unit_price": amount, "unit": unit,
                "tax_rate": rate, "tax_included": vat_basis(row.get("НДС в цене")), "currency": currency,
                "valid_from": start, "valid_to": end,
                "source_ref": source("Прайс", number, row)}

    def stock(row, number):
        total = decimal_value(required(row, "Всего, т"), "остаток")
        reserved = decimal_value(required(row, "Резерв, т"), "резерв")
        if reserved > total:
            raise ValueError("Резерв превышает остаток")
        return {"line_id": f"xlsx-{number}", "product_id": required(row, "Артикул / ID"),
                "warehouse": required(row, "Склад"), "batch": required(row, "Партия"),
                "stock_tons": total - reserved, "status": "active",
                "on_hand_tons": total, "reserved_other_tons": reserved,
                "saleability": {"пригоден": "saleable", "непригоден": "not_saleable"}.get(
                    str(row.get("Пригодность") or "").strip().casefold(), "unknown"),
                "actual_date": workbook_date(row.get("Актуально на"), epoch),
                "source_ref": source("Остатки", number, row)}

    catalog = records(sheets["Каталог"], "Артикул", product, "Каталог", ("product_id",))
    prices = records(sheets["Прайс"], "Артикул / ID", price, "Прайс", ("product_id", "valid_from", "valid_to"))
    stocks = records(sheets["Остатки"], "Артикул / ID", stock, "Остатки", ("product_id", "warehouse", "batch"))
    ids = {row["product_id"] for row in catalog}
    for row in prices + stocks:
        if row["product_id"] not in ids:
            raise ValueError(f"Артикул отсутствует в каталоге: {row['product_id']}")
    if len({row["warehouse"] for row in stocks}) != 1:
        raise ValueError("Профиль seafood поддерживает один склад")
    rules = workbook_rules(fields)
    rules["seafood_logistics"] = logistics(fields, epoch, catalog)
    if seller_name:
        rules["seller_name"] = seller_name
    if company:
        rules["seller"] = {"company": company}
    folder.mkdir()
    for filename, rows in (("catalog.csv", catalog), ("price.csv", prices), ("warehouse_stock.csv", stocks)):
        with (folder / filename).open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    (folder / "rules.json").write_text(rules_json(rules), encoding="utf-8")


def rules_json(value):
    """Write numeric Excel rules without a binary floating-point conversion."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Число в правилах профиля должно быть конечным")
        return format(value, "f")
    if isinstance(value, dict):
        return "{" + ", ".join(f"{rules_json(key)}: {rules_json(item)}" for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(rules_json, value)) + "]"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def delivery_field(row, number):
    return {"key": required(row, "Условие"), "value": row.get("Значение"),
            "source": row.get("Источник / кто подтвердил"), "number": number}


def logistics(fields, epoch, catalog):
    values = {key: item["value"] for key, item in fields.items()}
    def rule(label, path):
        if not str(values.get(label) or "").strip() and values.get(label) != 0:
            raise OrderBlocked("RULE_REQUIRED", f"/rules/seafood_logistics/{path}", f"Заполните «{label}».")
        return required(values, label)

    result = {"destinations": [], "tariffs": []}
    capacities = {product["product_id"]: str(product["container_capacity_tons"]) for product in catalog
                  if product.get("container_capacity_tons") not in (None, "")}
    if capacities:
        result["capacity_tons_by_sku"] = capacities
    if values.get("Вместимость контейнера, т") not in (None, "") or len(capacities) < len(catalog):
        result["container_capacity_tons"] = rule("Вместимость контейнера, т", "container_capacity_tons")
    threshold = values.get("Порог мелкого опта, т")
    if threshold not in (None, ""):
        result["small_wholesale_threshold_tons"] = str(threshold)
    if values.get("Тариф доставки, ₽") in (None, ""):
        return result
    direction = rule("Направление доставки", "tariffs/0/direction")
    address = rule("Адрес доставки", "destinations/0/address")
    basis = rule("Базис тарифа", "tariffs/0/basis")
    if basis not in {"per_order", "per_full_container"}:
        raise ValueError("Базис тарифа — per_order или per_full_container")
    rule("Тариф действует по", "tariffs/0/valid_to")
    end = workbook_date(values["Тариф действует по"], epoch)
    start_value = values.get("Тариф действует с")
    start = workbook_date(start_value, epoch) if start_value is not None else None
    if start is not None and start > end:
        raise ValueError("Некорректный период тарифа")
    vat = values.get("Базис НДС доставки") or None
    if vat not in {None, "included", "excluded", "not_applicable"}:
        raise ValueError("Некорректный базис НДС доставки")
    raw_rate = values.get("Ставка НДС доставки, %")
    rate = decimal_value(raw_rate, "НДС доставки") if raw_rate is not None else None
    if rate is not None and (rate > 100 or vat not in {"included", "excluded"}):
        raise ValueError("Ставка НДС доставки требует базиса included или excluded и значения от 0 до 100")
    entry = fields["Тариф доставки, ₽"]
    result["destinations"].append({"address": address, "direction": direction})
    result["tariffs"].append({
        "direction": direction, "basis": basis, "currency": "RUB",
        "amount": str(decimal_value(values["Тариф доставки, ₽"], "тариф")),
        "valid_from": start.isoformat() if start else None, "valid_to": end.isoformat(),
        "vat_basis": vat, "vat_rate_percent": str(rate) if rate is not None else None,
        "source_ref": f"profile.xlsx, Правила и поставка!{entry['number']}: {required(entry, 'source')}",
    })
    return result
