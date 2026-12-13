"""Profile tariff calculation for the file-based seafood order."""

from datetime import date
from decimal import Decimal

from kp_plugin.engine.catalog_units import decimal_value, money


def calculate_delivery(lines, mass, capacity, containers, remainder, pickup, policy):
    from kp_plugin.engine.order_calculation import calculate_totals

    sums = calculate_totals(lines, [])
    goods = Decimal(sums["goods_gross"])
    delivery = {"status": "requires_confirmation", "direction": policy["direction"],
                "full_containers": int(containers) if containers is not None else None,
                "tariff": None, "amount": None, "gross": None,
                "tax_status": "requires_confirmation", "vat": None,
                "reason": "Тариф отсутствует или неоднозначен"}
    shipping_ready = containers is not None and (not remainder or pickup is not None)
    if not shipping_ready:
        delivery["reason"] = "Условия отгрузки требуют согласования"
    tariff = policy["tariff"]
    if tariff is not None and containers is not None:
        unit_amount = decimal_value(tariff["amount"], "тариф доставки")
        basis = tariff["basis"]
        units = containers if basis == "per_full_container" else 1
        amount = money(unit_amount * units)
        delivery.update(tariff=tariff, amount=str(amount), billing_units=int(units))
        tax_basis = tariff.get("vat_basis")
        raw_rate = tariff.get("vat_rate_percent")
        if tax_basis == "not_applicable":
            vat, gross = Decimal("0.00"), amount
        elif tax_basis in ("included", "excluded") and raw_rate is not None:
            rate = decimal_value(raw_rate, "ставка НДС доставки")
            if rate > 100:
                raise ValueError("Ставка НДС доставки выше 100%")
            vat = money(amount * rate / ((100 + rate) if tax_basis == "included" else 100))
            gross = amount if tax_basis == "included" else amount + vat
        else:
            vat = gross = None
        if gross is not None:
            delivery.update(tax_status=tax_basis, vat=str(vat), gross=str(gross))
        if shipping_ready:
            delivery["status"] = "confirmed" if gross is not None else "requires_confirmation"
            delivery["reason"] = None if gross is not None else "Уточнить НДС доставки"
    payable = goods + Decimal(delivery["gross"]) if delivery["status"] == "confirmed" else None
    return {
        "lines": lines, "goods_total": str(goods), "goods_vat": sums["goods_vat"],
        "total_quantity_tons": format(mass, "f"), "capacity_tons": format(capacity, "f"),
        "full_containers": delivery["full_containers"],
        "remainder_tons": format(remainder, "f") if remainder is not None else None,
        "pickup_tons": format(pickup, "f") if pickup is not None else None,
        "shipping_status": "resolved" if shipping_ready else "requires_confirmation",
        "delivery": delivery, "payable_total": str(payable) if payable is not None else None,
    }


def select_tariff(logistics, address, as_of):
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
