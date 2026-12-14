"""Р2.4: расчёт — Decimal, скидки, НДС (F3), явные точки округления (F6)."""
import math
from decimal import Decimal

from kp_plugin.engine.catalog_units import (
    decimal_value,
    money,
    piece_discount,
    pricing_quantity,
    profile_delivery,
    unit_code,
)


def _eligible_discount_label(rule, containers, client_tenure_years):
    conditions = rule.get("conditions", {})
    rule_id = rule.get("id")
    if not isinstance(conditions, dict):
        raise TypeError(f"Некорректные условия скидки {rule_id}")
    if rule.get("type") == "volume_containers":
        minimum = decimal_value(conditions.get("min_containers", 5), "min_containers")
        if containers >= minimum:
            return f"{rule_id} (от 5 контейнеров)" if minimum == 5 else f"{rule_id} (минимум контейнеров: {minimum})"
    elif rule.get("type") == "loyalty":
        minimum = decimal_value(conditions.get("min_client_tenure_years", 1), "min_client_tenure_years")
        if decimal_value(client_tenure_years, "стаж") >= minimum:
            label = "стаж от 1 года" if minimum == 1 else f"стаж в годах от {minimum}"
            return f"{rule_id} ({label})"
    return None


def calculate_offer(product_id, quantity_tons, catalog, prices, rules, client_tenure_years=0, requested_discount=0, *, quantity_unit=None, destination=None, order_date=None):
    product = catalog.get(product_id)
    price_info = prices.get(product_id)

    if not product:
        return "Ошибка: Продукт не найден в каталоге"
    if not price_info:
        return "Ошибка: Для продукта нет цены в прайсе"

    try:
        catalog_unit = unit_code(product.get("unit", "т"))
        source_unit = quantity_unit if quantity_unit is not None else "t"
        quantity = pricing_quantity(quantity_tons, source_unit, catalog_unit)
        if "unit_price" in price_info:
            if unit_code(price_info.get("unit")) != catalog_unit:
                raise ValueError("Единица цены не совпадает с единицей каталога")
            unit_price = decimal_value(price_info["unit_price"], "цена")
        elif catalog_unit == "t":
            unit_price = decimal_value(price_info["unit_price_rub_per_t"], "цена за тонну")
        else:
            raise ValueError("Для этой единицы нужна цена unit_price с явной единицей unit")
    except (ValueError, TypeError, KeyError) as error:
        return f"Ошибка: {error}"
    try:
        tax_rate = decimal_value(price_info["tax_rate"] if catalog_unit == "pcs" else price_info.get("tax_rate", "0"), "НДС")
    except (ValueError, TypeError, KeyError) as error:
        return f"Ошибка: {error}"

    # --- F3: проверка tax_included ---
    tax_included_raw = str(price_info.get('tax_included', None if catalog_unit == 'pcs' else 'нет')).strip().lower()
    if tax_included_raw in ('да', 'true', '1', 'yes'):
        tax_included = True
    elif tax_included_raw in ('нет', 'false', '0', 'no', ''):
        tax_included = False
    else:
        return f"Ошибка: Неизвестное значение tax_included='{tax_included_raw}'"

    if catalog_unit == "pcs":
        try:
            discount_rate, discount_source = piece_discount(rules, requested_discount)
            base = money(quantity * unit_price)
            discount = money(base * discount_rate)
            after_discount = base - discount
            vat_basis = 1 + tax_rate if tax_included else 1
            tax = money(after_discount * tax_rate / vat_basis)
            total = after_discount if tax_included else after_discount + tax
            delivery = profile_delivery(
                rules.get("delivery_tariffs", []), destination, order_date, quantity,
            )
        except (ValueError, KeyError, TypeError) as error:
            return f"Ошибка: {error}"
        return {
            "product": product["name"], "product_source": product["source_ref"],
            "price_source": price_info["source_ref"], "quantity": quantity, "unit": catalog_unit,
            "unit_price": unit_price, "base_amount": base, "discount_amount": discount,
            "discount_source": discount_source, "tax": tax, "total": total, "delivery": delivery,
        }

    quantity_mass = pricing_quantity(quantity, catalog_unit, "t")
    capacity = Decimal(str(product['container_capacity_tons']))

    containers = math.floor(quantity_mass / capacity)
    pickup_tons = quantity_mass - (containers * capacity)
    base_amount = unit_price * quantity

    applicable_discounts = []

    if containers == 0:
        applied_rule = "Мелкий опт (скидки не предусмотрены)"
        discount_percent = Decimal(0)
    else:
        for rule in rules['discounts']['rules']:
            if type(rule.get('percent')) not in (int, float, Decimal):
                continue

            percent = Decimal(str(rule['percent'])) / Decimal(100)

            if percent > 0:
                try:
                    label = _eligible_discount_label(rule, containers, client_tenure_years)
                except (ValueError, TypeError) as error:
                    return f"Ошибка: {error}"
                if label:
                    applicable_discounts.append((percent, label))

        if applicable_discounts:
            applicable_discounts.sort(key=lambda x: x[0], reverse=True)
            discount_percent, applied_rule = applicable_discounts[0]
        else:
            discount_percent = Decimal(0)
            applied_rule = "Без скидки"

    req_disc_decimal = Decimal(str(requested_discount)) / Decimal(100)
    if req_disc_decimal > discount_percent:
        return f"Ошибка: Запрошенная скидка {requested_discount}% превышает допустимый лимит ({discount_percent * 100}%)"
    if req_disc_decimal > 0:
        discount_percent = req_disc_decimal

    # M2: each following component uses the preceding rounded money values.
    r_base = money(base_amount)
    r_discount = money(r_base * discount_percent)
    amount_after_discount = r_base - r_discount

    # --- F3: Логика НДС ---
    if tax_included:
        # Налог уже включен в цену, выделяем его формулой
        tax_amount = amount_after_discount * tax_rate / (Decimal(1) + tax_rate)
    else:
        # Налог начисляется сверху
        tax_amount = amount_after_discount * tax_rate

    r_tax = money(tax_amount)

    if tax_included:
        r_total = amount_after_discount
    else:
        r_total = amount_after_discount + r_tax

    return {
        **({"quantity": quantity, "unit": catalog_unit, "unit_price": unit_price} if catalog_unit == "kg" else {}),
        "product": product['name'],
        "product_source": product['source_ref'],
        "price_source": price_info['source_ref'],
        "containers": containers,
        "pickup_tons": pickup_tons,
        "base_amount": r_base,
        "discount_rule": applied_rule,
        "discount_amount": r_discount,
        "tax": r_tax,
        "total": r_total
    }
