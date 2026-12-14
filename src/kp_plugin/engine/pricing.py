"""Price normalized profile orders with the same rules for all catalog units."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256

from kp_plugin import __version__
from kp_plugin.engine.catalog_units import (
    decimal_value,
    money,
    pricing_quantity,
    profile_delivery,
    vat_amounts,
)
from kp_plugin.engine.order_calculation import OrderBlocked
from kp_plugin.engine.seafood_delivery import seafood_shipping

CalculationBlocked = OrderBlocked
ZERO = Decimal("0.00")


@dataclass(frozen=True)
class Line:
    sku: str
    quantity: Decimal
    unit: str


@dataclass(frozen=True)
class Order:
    as_of: date
    lines: tuple[Line, ...]
    destination: str | None = None
    requested_discount_percent: Decimal | None = None
    mixed_loading: bool = False
    remainder_pickup: bool = False
    stock_confirmation: dict | None = None
    client_tenure_years: Decimal | None = None


@dataclass(frozen=True)
class Calculation:
    lines: tuple[dict, ...]
    goods_total: Decimal
    goods_vat: Decimal
    delivery: dict
    known_total: Decimal
    payable_total: Decimal | None
    implementation_version: str
    expires_on: str | None
    fulfillment: dict


def required(mapping, field, prefix):
    value = mapping.get(field)
    if value is None or value == "":
        raise CalculationBlocked("RULE_REQUIRED", f"{prefix}/{field}", f"Укажите «{field}» в правилах профиля.")
    return value


def number(value, path, *, ceiling=None):
    try:
        result = decimal_value(value, path)
        if ceiling is None or result <= ceiling:
            return result
    except (ValueError, TypeError):
        pass
    raise CalculationBlocked("RULE_INVALID", path, "Укажите допустимое неотрицательное число.")


def canonical(value):
    if isinstance(value, Decimal):
        decimal_text = format(value, "f")
        return {"decimal": decimal_text.rstrip("0").rstrip(".") if "." in decimal_text else decimal_text}
    raise TypeError(type(value).__name__)


def version(profile):
    snapshot = json.dumps(profile, sort_keys=True, ensure_ascii=False, default=canonical,
                          separators=(",", ":"), allow_nan=False)
    return f"{__version__}+profile.sha256.{sha256(snapshot.encode('utf-8')).hexdigest()}"


def dated_price(prices, product, sku, as_of):
    prefix = f"/data/prices/{sku}"
    current = []
    for row in prices.get(sku, ()):
        dates = [required(row, field, prefix) for field in ("valid_from", "valid_to")]
        try:
            start, end = map(date.fromisoformat, dates)
        except (ValueError, TypeError) as error:
            raise CalculationBlocked("PRICE_CONFLICT", prefix, "Неверная дата начала или окончания цены.") from error
        if start > end:
            raise CalculationBlocked("PRICE_CONFLICT", prefix, "Неверный период цены.")
        if start <= as_of <= end:
            current.append(row)
    if not current:
        raise CalculationBlocked("PRICE_NOT_FOUND", prefix, "Нет действующей цены на дату заказа.")
    if len(current) > 1:
        raise CalculationBlocked("PRICE_CONFLICT", prefix, "Несколько действующих цен на SKU.")
    row = current[0]
    price_unit = required(row, "unit", prefix)
    if row.get("currency") != "RUB" or ("pcs" in (product["unit"], price_unit) and product["unit"] != price_unit):
        raise CalculationBlocked("PRICE_CONFLICT", prefix, "Проверьте валюту и единицу цены.")
    return row


def valid_quantity(quantity, product, sku):
    prefix = f"/data/catalog/{sku}"
    for field in ("min_qty", "max_qty"):
        if product.get(field) not in (None, ""):
            limit = number(product[field], f"{prefix}/{field}")
            if (field == "min_qty" and quantity < limit) or (field == "max_qty" and quantity > limit):
                raise CalculationBlocked("QUANTITY_OUT_OF_RANGE", f"{prefix}/{field}",
                                         f"{sku}: количество {quantity}, ограничение {field} — {limit}.")


def check_stock(profile, order, ordered):
    policy = profile.get("stock_policy")
    if policy is None:
        return {}, {}
    confirmation = order.stock_confirmation
    day = order.as_of.isoformat()
    if policy == "employee_confirmation" and (
        not confirmation or not all(confirmation.get(field, "").strip() for field in ("confirmed_by", "source_ref"))
        or confirmation.get("confirmed_on") != day
    ):
        raise CalculationBlocked("STOCK_UNKNOWN", "/stock_confirmation/confirmed_on",
                                 "Сотрудник должен подтвердить снимок остатков на дату заказа.")
    balances, sources = {}, {}
    max_age = profile["rules"].get("stock_max_age_days")
    if max_age is not None and (type(max_age) is not int or max_age < 0):
        raise CalculationBlocked("RULE_INVALID", "/rules/stock_max_age_days", "Укажите целое число дней от нуля.")
    for sku, quantity in ordered.items():
        path = f"/data/stocks/{sku}"
        rows = [row for row in profile["stocks"].get(sku, ()) if row["snapshot_date"] <= day]
        if policy == "dated_workbook":
            rows = [row for row in rows if row["snapshot_date"] == day]
        if not rows:
            raise CalculationBlocked("STOCK_UNKNOWN", path, f"{sku}: нет подтверждённого снимка остатков.")
        available = Decimal(0)
        refs = []
        for row in rows:
            if policy == "employee_confirmation":
                if row.get("saleability") == "not_saleable" or (row.get("expires_on") and row["expires_on"] < day):
                    continue
                if row.get("saleability") != "saleable":
                    raise CalculationBlocked("STOCK_UNKNOWN", f"{path}/saleability", f"{sku}: подтвердите пригодность товара.")
            elif row.get("availability_status") != "in_stock":
                continue
            if any(row.get(field) in (None, "") for field in ("on_hand", "reserved", "source_ref")):
                raise CalculationBlocked("STOCK_UNKNOWN", path, f"{sku}: укажите остаток, резерв и источник.")
            if max_age is not None:
                age = (order.as_of - date.fromisoformat(row["snapshot_date"])).days
                if age > max_age:
                    raise CalculationBlocked("STOCK_STALE", f"{path}/snapshot_date", "Нужен более свежий снимок остатков.")
            balance = decimal_value(row["on_hand"], "остаток") - decimal_value(row["reserved"], "резерв")
            if balance < 0:
                raise CalculationBlocked("STOCK_UNKNOWN", path, "Резерв превышает остаток.")
            available += balance
            refs.append(row["source_ref"])
        if quantity > available:
            label = {"pcs": "шт.", "t": "т", "kg": "кг"}[profile["catalog"][sku]["unit"]]
            raise CalculationBlocked("STOCK_INSUFFICIENT", path, f"{sku}: заказано {quantity}, доступно {available} {label}")
        balances[sku] = available
        sources[sku] = [*refs, *([confirmation["source_ref"]] if confirmation else [])]
    return balances, sources


def discount_applies(rule, path, order, product, quantity, balance, fulfillment):
    kind = required(rule, "type", path)
    conditions = required(rule, "conditions", path)
    prefix = f"{path}/conditions"
    if not isinstance(conditions, dict):
        raise CalculationBlocked("RULE_INVALID", prefix, "Укажите объект условий скидки.")
    if kind == "unconditional" and conditions == {}:
        return True
    if kind == "volume_containers" and conditions.keys() <= {"min_containers"}:
        minimum = number(required(conditions, "min_containers", prefix), f"{prefix}/min_containers")
        value = fulfillment.get("full_containers")
    elif kind == "loyalty" and conditions.keys() <= {"min_client_tenure_years"}:
        minimum = number(required(conditions, "min_client_tenure_years", prefix), f"{prefix}/min_client_tenure_years")
        value = order.client_tenure_years
    elif kind == "seasonal_full_stock" and conditions.keys() <= {"max_order_month"}:
        month = number(required(conditions, "max_order_month", prefix), f"{prefix}/max_order_month", ceiling=12)
        if month < 1 or month != month.to_integral_value():
            raise CalculationBlocked("RULE_INVALID", f"{prefix}/max_order_month", "Укажите номер месяца от 1 до 12.")
        if order.as_of.month > month:
            return False
        if product.get("season") is None or balance is None:
            raise CalculationBlocked("DISCOUNT_ELIGIBILITY_UNKNOWN", prefix, "Подтвердите сезон и остаток товара.")
        return int(product["season"]) < order.as_of.year and quantity == balance
    else:
        raise CalculationBlocked("RULE_INVALID", prefix, "Неизвестный тип скидки или условия применения.")
    if value is None:
        raise CalculationBlocked("DISCOUNT_ELIGIBILITY_UNKNOWN", prefix, "Подтвердите условие применения скидки.")
    return value >= minimum


def discount(rules, order, product, quantity, balance, fulfillment):
    policy = required(rules, "discounts", "/rules")
    if not isinstance(policy, dict):
        raise CalculationBlocked("RULE_INVALID", "/rules/discounts", "Укажите объект правил скидок.")
    entries = required(policy, "rules", "/rules/discounts")
    if not isinstance(entries, list):
        raise CalculationBlocked("RULE_INVALID", "/rules/discounts/rules", "Укажите список скидок.")
    if fulfillment.get("small_wholesale") is True and (
        policy.get("small_wholesale_no_discounts") is True
        or rules.get("hard_limits", {}).get("small_wholesale_no_discounts") is True
    ):
        reason = "Мелкий опт (скидки не предусмотрены)"
        if order.requested_discount_percent is not None and order.requested_discount_percent > 0:
            raise CalculationBlocked("DISCOUNT_EXCEEDED", "/requested_discount_percent", f"{reason}. Лимит 0%.")
        return ZERO, ZERO, reason, []
    applied = []
    ids = set()
    for index, rule in enumerate(entries):
        path = f"/rules/discounts/rules/{index}"
        if not isinstance(rule, dict):
            raise CalculationBlocked("RULE_INVALID", path, "Укажите объект правила скидки.")
        rule_id = required(rule, "id", path)
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise CalculationBlocked("RULE_INVALID", f"{path}/id", "Укажите идентификатор скидки.")
        if rule_id in ids:
            raise CalculationBlocked("RULE_INVALID", f"{path}/id", "Идентификатор скидки дублируется.")
        ids.add(rule_id)
        if not discount_applies(rule, path, order, product, quantity, balance, fulfillment):
            continue
        raw = rule.get("percent")
        percent = Decimal(str(raw)) if type(raw) in (int, float, Decimal) else None
        if percent is None or not percent.is_finite() or not 0 <= percent <= 100:
            raise CalculationBlocked("DISCOUNT_UNDEFINED", f"{path}/percent", "Укажите числовой процент скидки от 0 до 100.")
        source = required(rule, "source_ref", path)
        if not isinstance(source, str) or not source.strip():
            raise CalculationBlocked("RULE_INVALID", f"{path}/source_ref", "Укажите источник скидки.")
        applied.append({"rule_id": rule_id, "rate_percent": percent, "source_ref": source})
    limit = Decimal(0)
    if entries:
        mode = required(policy, "mode", "/rules/discounts")
        if mode == "best_one":
            applied = sorted(applied, key=lambda rule: (-rule["rate_percent"], rule["rule_id"]))[:1]
            limit = applied[0]["rate_percent"] if applied else limit
        elif mode in ("sum", "sum_capped"):
            limit = sum((entry["rate_percent"] for entry in applied), limit)
            if mode == "sum_capped":
                cap = number(required(policy, "cap_percent", "/rules/discounts"), "/rules/discounts/cap_percent", ceiling=100)
                limit = min(limit, cap)
            elif limit > 100:
                raise CalculationBlocked("RULE_INVALID", "/rules/discounts/mode", "Совокупная скидка выше 100%.")
        else:
            raise CalculationBlocked("RULE_INVALID", "/rules/discounts/mode", "Укажите режим сочетания скидок.")
    requested = order.requested_discount_percent
    if requested is not None and requested > limit:
        raise CalculationBlocked("DISCOUNT_EXCEEDED", "/requested_discount_percent",
                                 f"Запрошенная скидка превышает допустимый лимит {limit}%.")
    reason = "Запрошенная скидка ниже доступной" if requested is not None and requested < limit else None
    return (limit if requested is None else requested), limit, reason, applied


def price_line(rules, order, line, product, price, quantity, balance, fulfillment, stock_sources):
    pricing = rules["pricing"]
    by_category = pricing.get("vat_by_category", {})
    category = product.get("category")
    explicit = price.get("vat_basis") not in (None, "")
    policy = price if explicit or category not in by_category else by_category[category]
    prefix = f"/data/prices/{line.sku}" if policy is price else f"/rules/pricing/vat_by_category/{category}"
    basis_field, rate_field = ("vat_basis", "vat_rate_percent") if policy is price else ("basis", "rate_percent")
    basis = required(policy, basis_field, prefix)
    if basis not in ("included", "excluded", "not_applicable"):
        raise CalculationBlocked("RULE_INVALID", f"{prefix}/{basis_field}", "Укажите режим НДС.")
    raw_rate = policy.get(rate_field)
    rate_path = f"{prefix}/{rate_field}"
    if basis == "not_applicable":
        rate = Decimal(0) if raw_rate in (None, "") else number(raw_rate, rate_path, ceiling=0)
    else:
        rate = number(required(policy, rate_field, prefix), rate_path, ceiling=100)
    percent, limit, reason, discounts = discount(rules, order, product, quantity, balance, fulfillment)
    price_path = f"/data/prices/{line.sku}"
    unit_price = number(required(price, "unit_price", price_path), f"{price_path}/unit_price")
    if unit_price == 0:
        raise CalculationBlocked("PRICE_CONFLICT", f"/data/prices/{line.sku}/unit_price", "Цена должна быть больше нуля.")
    base = money(pricing_quantity(line.quantity, line.unit, price["unit"]) * unit_price)
    deducted = money(base * percent / 100)
    vat, gross = vat_amounts(base - deducted, basis, rate)
    source_refs = [required(product, "source_ref", f"/data/catalog/{line.sku}"),
                   required(price, "source_ref", f"/data/prices/{line.sku}"), *stock_sources]
    if policy is not price:
        source_refs.append(required(policy, "source_ref", prefix))
    return {"sku": line.sku, "product_name": product["name"], "season": product.get("season"),
            "price_id": price.get("price_id") or line.sku, "quantity": line.quantity, "quantity_unit": line.unit,
            "unit": price["unit"], "unit_price": unit_price, "vat_basis": basis, "vat_rate_percent": rate,
            "base_amount": base, "discount_amount": deducted, "discount_rate_percent": percent,
            "available_discount_percent": limit, "discount_reason": reason, "eligible_discounts": discounts,
            "gross": gross, "vat": vat, "net": gross - vat, "source_refs": source_refs,
            "price_source": source_refs[1], "stock_sources": stock_sources}


def calculate(profile, order: Order) -> Calculation:
    rules = profile["rules"]
    pricing = required(rules, "pricing", "/rules")
    if required(pricing, "currency", "/rules/pricing") != "RUB":
        raise CalculationBlocked("RULE_INVALID", "/rules/pricing/currency", "Для этого расчёта требуется RUB.")
    ordered = Counter()
    prices = {}
    catalog = profile["catalog"]
    if not order.lines:
        raise CalculationBlocked("QUANTITY_OUT_OF_RANGE", "/lines", "Укажите хотя бы одну позицию.")
    for index, line in enumerate(order.lines):
        product = catalog.get(line.sku)
        if not product or product.get("status") != "active":
            raise CalculationBlocked("PRODUCT_NOT_FOUND", f"/lines/{index}/sku", "Товар не найден среди активных SKU.")
        try:
            ordered[line.sku] += pricing_quantity(line.quantity, line.unit, product["unit"])
        except (ValueError, TypeError) as error:
            raise CalculationBlocked("QUANTITY_OUT_OF_RANGE", f"/lines/{index}/quantity", str(error)) from error
    for sku, quantity in ordered.items():
        valid_quantity(quantity, catalog[sku], sku)
        prices[sku] = dated_price(profile["prices"], catalog[sku], sku, order.as_of)

    fulfillment = {}
    if profile.get("shipping_policy") == "containers":
        delivery, fulfillment = seafood_shipping(rules, order, catalog, ordered)
    else:
        delivery = profile_delivery(rules.get("delivery_tariffs", []), order.destination, order.as_of.isoformat(),
                                    sum(ordered.values()) if all(catalog[s]["unit"] == "pcs" for s in ordered) else None)
    if order.requested_discount_percent is not None:
        number(order.requested_discount_percent, "/requested_discount_percent")
    balances, stock_sources = check_stock(profile, order, ordered)
    lines = tuple(price_line(rules, order, line, catalog[line.sku], prices[line.sku],
                             ordered[line.sku], balances.get(line.sku), fulfillment, stock_sources.get(line.sku, []))
                  for line in order.lines)
    goods_total = sum((line["gross"] for line in lines), ZERO)
    goods_vat = sum((line["vat"] for line in lines), ZERO)
    payable = None
    if delivery["status"] == "confirmed":
        payable = goods_total + Decimal(delivery.get("gross", delivery["amount"]))
    days = rules.get("offer_validity_days")
    if days is not None and (type(days) is not int or days < 1):
        raise CalculationBlocked("RULE_INVALID", "/rules/offer_validity_days", "Укажите положительный срок действия КП.")
    expires = (order.as_of + timedelta(days=days)).isoformat() if days is not None else None
    return Calculation(lines, goods_total, goods_vat, delivery, goods_total if payable is None else payable,
                       payable, version(profile), expires, fulfillment)
