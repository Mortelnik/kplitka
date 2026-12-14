"""Catalog-unit pricing and profile-driven conditions for piece goods."""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

UNITS = {"т": "t", "t": "t", "кг": "kg", "kg": "kg", "шт": "pcs", "pcs": "pcs"}


def unit_code(value):
    if not isinstance(value, str) or value.strip().lower().rstrip(".") not in UNITS:
        raise ValueError(f"Неподдерживаемая единица: {value}")
    return UNITS[value.strip().lower().rstrip(".")]


def decimal_value(value, label):
    if isinstance(value, bool):
        raise TypeError(f"Некорректное значение: {label}")
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"Некорректное значение: {label}") from error
    if not result.is_finite() or result < 0:
        raise ValueError(f"Некорректное значение: {label}")
    return result


def pricing_quantity(quantity, input_unit, catalog_unit):
    """Express a positive quantity in the unit used by the catalog price."""
    amount = decimal_value(quantity, "количество")
    source, target = unit_code(input_unit), unit_code(catalog_unit)
    if amount == 0:
        raise ValueError("Количество должно быть больше нуля")
    if "pcs" in (source, target):
        if source != target or amount != amount.to_integral_value():
            raise ValueError("Штучный товар требует целого количества в штуках")
    elif source != target:
        amount = amount * 1000 if source == "t" else amount / 1000
    return amount


def money(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def vat_amounts(amount, basis, rate):
    if basis == "not_applicable":
        return Decimal("0.00"), amount
    if basis == "included":
        return money(amount * rate / (100 + rate)), amount
    vat = money(amount * rate / 100)
    return vat, amount + vat


def profile_delivery(tariffs, destination, order_date, quantity):
    """Use only the explicitly selected destination and current profile rates."""
    unknown = {
        "status": "requires_confirmation", "amount": None, "currency": "RUB",
        "included_in_goods_total": False, "reason": "Стоимость доставки требует согласования",
    }
    if not destination or order_date is None:
        return unknown
    order_day = date.fromisoformat(order_date)
    key = destination.strip().casefold()
    matches = []
    for tariff in tariffs:
        if tariff["destination"].strip().casefold() != key:
            continue
        start = date.fromisoformat(tariff["valid_from"])
        end = date.fromisoformat(tariff["valid_to"])
        if start > end:
            raise ValueError("Некорректный период тарифа доставки")
        if start <= order_day <= end:
            matches.append(tariff)
    if len(matches) != 1:
        return unknown | {"reason": "Действующие тарифы конфликтуют"} if matches else unknown
    tariff = matches[0]
    if (tariff.get("currency") != "RUB" or tariff.get("basis") not in ("per_order", "per_unit")
            or not tariff.get("source_ref") or tariff.get("gross_amount") is None
            or (tariff["basis"] == "per_unit" and quantity is None)):
        return unknown
    amount = decimal_value(tariff["gross_amount"], "тариф доставки")
    factor = quantity if tariff["basis"] == "per_unit" else 1
    return {
        "status": "confirmed", "amount": money(amount * factor), "currency": "RUB",
        "included_in_goods_total": False, "source_ref": tariff["source_ref"],
    }


def piece_discount(rules, requested_discount):
    """Apply the explicit automotive discount configured in the profile."""
    policy = rules.get("piece_discount")
    if not policy or "percent" not in policy or not policy.get("source_ref"):
        raise ValueError("Уточните скидку в автомобильном профиле, включая явно установленный 0%")
    percent = decimal_value(policy["percent"], "скидка профиля")
    requested = decimal_value(requested_discount, "запрошенная скидка")
    if percent > 100 or requested > percent:
        raise ValueError("Запрошенная или настроенная скидка превышает допустимый предел")
    return (requested or percent) / 100, policy["source_ref"]
