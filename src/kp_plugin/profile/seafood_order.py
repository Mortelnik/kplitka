"""Normalize the read-only seafood CSV/JSON profile for order pricing."""

import csv
import json
from decimal import Decimal

from kp_plugin.engine.catalog_units import pricing_quantity, unit_code
from kp_plugin.engine.order_calculation import OrderBlocked
from kp_plugin.profile.pricing_rules import price_tax
from kp_plugin.profile.validator import validate_seafood_logistics


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        for row in reader:
            ref = row.get("source_ref")
            if ref and ref.strip() and not ref.startswith("profile.xlsx,"):
                row["source_ref"] = f"{path.name}, строка {reader.line_num}: {ref}"
            yield row


def normalized_bound(row, field, unit):
    value = row.get(field)
    if value in (None, ""):
        return None
    source_unit = row.get("bounds_unit") or unit
    if source_unit == unit or Decimal(value) == 0:
        return value
    return format(pricing_quantity(value, source_unit, unit), "f")


def load_seafood_pricing(folder):
    rules = json.loads((folder / "rules.json").read_text(encoding="utf-8-sig"), parse_float=Decimal)
    logistics = rules.get("seafood_logistics")
    if not isinstance(logistics, dict):
        raise OrderBlocked("RULE_REQUIRED", "/rules/seafood_logistics/container_capacity_tons",
                           "Укажите правила отгрузки и вместимость контейнера.")
    validate_seafood_logistics(logistics)
    catalog = {}
    for row in read_rows(folder / "catalog.csv"):
        sku = row["product_id"]
        if sku in catalog:
            raise OrderBlocked("RULE_INVALID", f"/data/catalog/{sku}", "Артикул дублируется в каталоге.")
        unit = unit_code(row["unit"])
        catalog[sku] = {"name": row["name"], "unit": unit, "status": row.get("status"),
                        "category": row.get("category"), "source_ref": row.get("source_ref"),
                        "min_qty": normalized_bound(row, "min_qty", unit),
                        "max_qty": normalized_bound(row, "max_qty", unit),
                        "container_capacity_tons": row.get("container_capacity_tons"),
                        "season": row.get("season") or None}
        if "is_fictional" in row:
            catalog[sku]["is_fictional"] = row["is_fictional"]
    prices = {}
    for row in read_rows(folder / "price.csv"):
        sku = row["product_id"]
        if sku not in catalog:
            raise OrderBlocked("PRODUCT_NOT_FOUND", f"/data/prices/{sku}", "Прайс ссылается на отсутствующий SKU.")
        raw_unit = row.get("unit") or ("t" if not row.get("unit_price") and row.get("unit_price_rub_per_t") else None)
        price = {"price_id": row.get("price_id"), "unit": unit_code(raw_unit) if raw_unit else None,
                 "unit_price": row.get("unit_price") or row.get("unit_price_rub_per_t"),
                 "currency": row.get("currency"), "source_ref": row.get("source_ref"),
                 "valid_from": row.get("valid_from"), "valid_to": row.get("valid_to"),
                 **price_tax(row.get("vat_basis") or row.get("tax_included"), row.get("tax_rate"))}
        if row.get("vat_rate_percent") not in (None, ""):
            price["vat_rate_percent"] = row["vat_rate_percent"]
        if "is_fictional" in row:
            price["is_fictional"] = row["is_fictional"]
        prices.setdefault(sku, []).append(price)
    stocks = {}
    stock_path = folder / "warehouse_stock.csv"
    if stock_path.is_file():
        seen = set()
        for row in read_rows(stock_path):
            sku = row["product_id"]
            if sku not in catalog:
                raise OrderBlocked("PRODUCT_NOT_FOUND", f"/data/stocks/{sku}", "Склад ссылается на отсутствующий SKU.")
            key = row.get("line_id")
            if not key or key in seen:
                raise OrderBlocked("STOCK_UNKNOWN", f"/data/stocks/{sku}", "Проверьте идентификатор складской записи.")
            seen.add(key)
            unit = catalog[sku]["unit"]
            stock = {"line_id": key,
                     "on_hand": normalized_bound({**row, "bounds_unit": "t"}, "on_hand_tons", unit),
                     "reserved": normalized_bound({**row, "bounds_unit": "t"}, "reserved_other_tons", unit),
                     "saleability": row.get("saleability"), "source_ref": row.get("source_ref"),
                     "expires_on": row.get("expires_on"), "snapshot_date": row["actual_date"]}
            if "is_fictional" in row:
                stock["is_fictional"] = row["is_fictional"]
            stocks.setdefault(sku, []).append(stock)
    seller = {"seller": rules["seller"]} if "seller" in rules else {}
    return {"catalog": catalog, "prices": prices, "stocks": stocks, "rules": rules,
            "stock_policy": "employee_confirmation", "shipping_policy": "containers", **seller}
