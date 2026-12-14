"""Fulfillment and profile tariffs for orders shipped in containers."""

from datetime import date
from decimal import Decimal

from kp_plugin.engine.catalog_units import (
    decimal_value,
    money,
    pricing_quantity,
    vat_amounts,
)
from kp_plugin.engine.order_calculation import OrderBlocked


def seafood_shipping(rules, order, catalog, ordered):
    logistics = rules.get("seafood_logistics", {})
    capacities = logistics.get("capacity_tons_by_sku", {})
    default_capacity = logistics.get("container_capacity_tons")
    by_sku = {}
    mass = {}
    for sku, quantity in ordered.items():
        product = catalog[sku]
        raw = capacities.get(sku, product.get("container_capacity_tons") or default_capacity)
        if raw in (None, ""):
            raise OrderBlocked("RULE_REQUIRED", "/rules/seafood_logistics/container_capacity_tons",
                               "Укажите вместимость контейнера для SKU или общую вместимость.")
        capacity = decimal_value(raw, "вместимость контейнера")
        if capacity <= 0:
            raise OrderBlocked("RULE_INVALID", "/rules/seafood_logistics/container_capacity_tons",
                               "Вместимость контейнера должна быть положительной.")
        by_sku[sku] = capacity
        mass[sku] = pricing_quantity(quantity, product["unit"], "t")
    total = sum(mass.values())
    capacity = next(iter(by_sku.values()))
    containers = remainder = pickup = None
    if len(ordered) == 1 or (order.mixed_loading and len(set(by_sku.values())) == 1):
        containers, remainder = divmod(total, capacity)
        pickup = remainder if order.remainder_pickup else None
    direction, tariff = select_tariff(logistics, order.destination, order.as_of)
    shipping_ready = containers is not None and (not remainder or pickup is not None)
    delivery = {"status": "requires_confirmation", "direction": direction,
                "full_containers": int(containers) if containers is not None else None,
                "tariff": None, "amount": None, "gross": None,
                "tax_status": "requires_confirmation", "vat": None,
                "reason": "Тариф отсутствует или неоднозначен" if shipping_ready
                else "Условия отгрузки требуют согласования"}
    if tariff is not None and containers is not None:
        units = containers if tariff["basis"] == "per_full_container" else 1
        amount = money(decimal_value(tariff["amount"], "тариф доставки") * units)
        delivery.update(tariff=tariff, amount=str(amount), billing_units=int(units))
        basis = tariff.get("vat_basis")
        raw_rate = tariff.get("vat_rate_percent")
        if basis == "not_applicable" or (basis in ("included", "excluded") and raw_rate is not None):
            rate = Decimal(0) if basis == "not_applicable" else decimal_value(raw_rate, "ставка НДС доставки")
            if rate > 100:
                raise OrderBlocked("RULE_INVALID", "/rules/seafood_logistics/tariffs/vat_rate_percent",
                                   "Ставка НДС доставки выше 100%.")
            vat, gross = vat_amounts(amount, basis, rate)
            delivery.update(tax_status=basis, vat=str(vat), gross=str(gross))
            if shipping_ready:
                delivery.update(status="confirmed", reason=None)
        elif shipping_ready:
            delivery["reason"] = "Уточнить НДС доставки"
    threshold = logistics.get("small_wholesale_threshold_tons")
    fulfillment = {
        "total_quantity_tons": format(total, "f"),
        "capacity_tons": format(capacity, "f") if len(set(by_sku.values())) == 1 else None,
        "full_containers": delivery["full_containers"],
        "remainder_tons": format(remainder, "f") if remainder is not None else None,
        "pickup_tons": format(pickup, "f") if pickup is not None else None,
        "shipping_status": "resolved" if shipping_ready else "requires_confirmation",
        "small_wholesale": total <= decimal_value(threshold, "порог мелкого опта") if threshold is not None else None,
    }
    return delivery, fulfillment


def select_tariff(logistics, address, as_of):
    if not address:
        return None, None
    directions = {row["direction"] for row in logistics["destinations"]
                  if row["address"].strip().casefold() == address.strip().casefold()}
    if len(directions) != 1:
        return None, None
    direction = directions.pop()
    found = [row for row in logistics["tariffs"] if row["direction"] == direction
             and date.fromisoformat(row.get("valid_from") or "0001-01-01") <= as_of
             <= date.fromisoformat(row.get("valid_to") or "9999-12-31")]
    if len(found) != 1:
        return direction, None
    tariff = found[0]
    if (tariff.get("currency") != "RUB" or tariff.get("basis") not in ("per_order", "per_full_container")
            or tariff.get("amount") is None or not tariff.get("source_ref")):
        return direction, None
    return direction, tariff
