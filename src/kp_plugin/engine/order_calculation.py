"""Order-level calculation for the agreed educational protocol 2.0.0."""

import json
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256

from kp_plugin import __version__
from kp_plugin.engine.catalog_units import money, pricing_quantity


class OrderBlocked(ValueError):
    def __init__(self, code, path, message):
        super().__init__(message)
        self.code = code
        self.path = path


def unique_rows(rows, field, path):
    indexed = {row[field]: row for row in rows}
    if len(indexed) != len(rows):
        raise OrderBlocked("POLICY_UNRESOLVED", path, f"Дублируется {field}.")
    return indexed


def resolve_price(prices, product, order_date):
    matching = [p for p in prices if p["product_id"] == product["product_id"]]
    if any(p["valid_from"] > p["valid_to"] for p in matching):
        raise OrderBlocked("PRICE_CONFLICT", "/data/prices", "Неверный период цены.")
    active = [p for p in matching if p["valid_from"] <= order_date <= p["valid_to"]]
    if not active:
        raise OrderBlocked("PRICE_NOT_FOUND", "/data/prices", "Нет действующей цены.")
    if len(active) > 1:
        terms = {(p["unit_price"], p["vat_rate_percent"]) for p in active}
        code = "PRICE_CONFLICT" if len(terms) > 1 else "POLICY_UNRESOLVED"
        raise OrderBlocked(code, "/data/prices", "Несколько действующих цен на SKU.")
    price = active[0]
    if price["unit"] != product["unit"]:
        raise OrderBlocked("PRICE_CONFLICT", "/data/prices", "Единица цены отличается от единицы каталога.")
    expected_rate = {"seafood": "22", "other_goods": "10"}[product["category"]]
    if price["vat_rate_percent"] != expected_rate or Decimal(price["unit_price"]) <= 0:
        raise OrderBlocked("PRICE_CONFLICT", "/data/prices", "Цена или ставка НДС не соответствует контракту.")
    return price


def available_stock(stocks, product_id, order_date, *, max_age_days=None):
    rows = [s for s in stocks if s["product_id"] == product_id]
    if not rows:
        raise OrderBlocked("STOCK_UNKNOWN", "/data/stocks", "Нет складских записей для SKU.")
    available = Decimal(0)
    sources = []
    for row in rows:
        if row["saleability"] == "unknown":
            raise OrderBlocked("SALEABILITY_UNKNOWN", "/data/stocks", "Пригодность товара не подтверждена.")
        if row["saleability"] == "not_saleable" or (row["expires_on"] and row["expires_on"] < order_date):
            continue
        if (row["checked_for_order_date"] != order_date or not row["review_record_ref"]
                or row["on_hand_tons"] is None or row["reserved_other_tons"] is None):
            raise OrderBlocked("STOCK_UNKNOWN", "/data/stocks", "Остаток и резервы не подтверждены на дату заказа.")
        if max_age_days is not None:
            snapshot_date = row.get("snapshot_date")
            if not snapshot_date or snapshot_date > order_date:
                raise OrderBlocked("STOCK_UNKNOWN", "/data/stocks/snapshot_date", "Проверьте дату снимка остатков.")
            age = date.fromisoformat(order_date) - date.fromisoformat(snapshot_date)
            if age.days > max_age_days:
                raise OrderBlocked("STOCK_STALE", "/data/stocks/snapshot_date", "Нужен более свежий снимок остатков.")
        balance = Decimal(row["on_hand_tons"]) - Decimal(row["reserved_other_tons"])
        if balance < 0:
            raise OrderBlocked("STOCK_UNKNOWN", "/data/stocks", "Резерв превышает остаток.")
        available += balance
        sources.extend([*row["source_refs"], row["review_record_ref"]])
    return available, sources


def loyalty_eligible(request, small):
    if small:
        return False
    since = request["customer_since"]
    if since["state"] != "known" or not request["customer_card_ref"] or not any(
            entry["source_ref"] == request["customer_card_ref"] and entry["origin"] == "profile"
            for entry in since["evidence"]):
        raise OrderBlocked("DISCOUNT_ELIGIBILITY_UNKNOWN", "/data/customer_since", "Уточните дату из карточки клиента.")
    start = date.fromisoformat(since["value"])
    ordered = date.fromisoformat(request["order_date"])
    if start > ordered or (start.month, start.day) == (2, 29):
        raise OrderBlocked("POLICY_UNRESOLVED", "/data/customer_since", "Дата требует отдельной проверки.")
    return (ordered.year, ordered.month, ordered.day) >= (start.year + 1, start.month, start.day)


def calculate_line(line, product, price, rates, rule_sources, stock_sources):
    discounts = [
        {"rule_id": rule, "state": "applied" if rate else "not_applicable",
         "rate_percent": str(rate), "reason": "Условия выполнены" if rate else "Условия не выполнены",
         "source_refs": rule_sources[rule]}
        for rule, rate in rates.items()
    ]
    rate_sum = sum(rates.values())
    quantity = pricing_quantity(line["quantity_tons"], "t", price["unit"])
    base = money(quantity * Decimal(price["unit_price"]))
    discount = money(base * rate_sum / 100)
    gross = base - discount
    vat_rate = Decimal(price["vat_rate_percent"])
    vat = money(gross * vat_rate / (100 + vat_rate))
    return {
        **line, "product_name": product["name"], "season": product["season"], "price_id": price["price_id"],
        "unit": price["unit"], "unit_price": price["unit_price"], "vat_basis": price["vat_basis"],
        "vat_rate_percent": price["vat_rate_percent"], "gross_before_discount": str(base),
        "discounts": discounts, "discount_rate_percent": str(rate_sum), "discount_amount": str(discount),
        "gross_after_discount": str(gross), "included_vat": str(vat), "net_after_discount": str(gross - vat),
        "source_refs": [*product["source_refs"], *price["source_refs"], *stock_sources],
    }


def calculate_costs(logistics, containers, rules_ref):
    costs = unique_rows(logistics["costs"], "component", "/data/logistics/costs")
    if set(costs) != {"delivery", "handling", "storage"}:
        raise OrderBlocked("POLICY_UNRESOLVED", "/data/logistics/costs", "Укажите все три вида расходов.")
    result = []
    for component, entry in costs.items():
        state, reason, sources = entry["state"], entry["reason"], entry["source_refs"]
        net = vat = gross = None
        if component == "delivery" and logistics["tariff_mode"] == "educational_container":
            supplied = tuple(entry[key] for key in ("basis", "amount", "vat_basis", "vat_rate_percent"))
            if not ((state == "unknown" and supplied == (None, None, None, None))
                    or (state == "known" and supplied == ("per_full_container", "900000.00", "excluded", "22")
                        and rules_ref in sources)):
                raise OrderBlocked("POLICY_UNRESOLVED", "/data/logistics/costs", "Учебный тариф конфликтует с входной стоимостью.")
            state, reason, sources = "known", "Учебный тариф за полный контейнер", [rules_ref]
            net = money(Decimal(900000) * containers)
            vat = money(net * Decimal("0.22"))
            gross = net + vat
        elif state == "known":
            if (not sources or any(entry[k] is None for k in ("basis", "amount", "vat_basis", "vat_rate_percent"))
                    or (component == "delivery" and logistics["tariff_mode"] == "pickup")):
                raise OrderBlocked("UNCONFIRMED_FACT", "/data/logistics/costs", "Проверьте основание и источник тарифа.")
            factor = containers if entry["basis"] == "per_full_container" else 1
            base = money(Decimal(entry["amount"]) * factor)
            rate = Decimal(entry["vat_rate_percent"])
            if entry["vat_basis"] == "included":
                gross = base
                vat = money(gross * rate / (100 + rate))
                net = gross - vat
            else:
                net = base
                vat = money(net * rate / 100)
                gross = net + vat
        elif (any(entry[k] is not None for k in ("basis", "amount", "vat_basis", "vat_rate_percent"))
              or (state == "not_applicable" and (not sources or not reason))):
            raise OrderBlocked("UNCONFIRMED_FACT", "/data/logistics/costs", "Проверьте статус расхода.")
        if state == "unknown":
            reason = reason or "Требует согласования"
        result.append({"component": component, "state": state, "net": str(net) if net is not None else None,
                           "vat": str(vat) if vat is not None else None, "gross": str(gross) if gross is not None else None,
                           "reason": reason, "source_refs": sources})
    return result


def calculate_totals(lines, costs):
    fields = {"goods_before_discount": "gross_before_discount", "goods_discount": "discount_amount",
                  "goods_gross": "gross_after_discount", "goods_vat": "included_vat", "goods_net": "net_after_discount"}
    zero = Decimal("0.00")
    totals = {key: sum((Decimal(line[field]) for line in lines), zero) for key, field in fields.items()}
    for key in ("net", "vat", "gross"):
        services = sum((Decimal(cost[key]) for cost in costs if cost["state"] == "known"), zero)
        totals[f"known_services_{key}"] = services
        totals[f"known_total_{key}"] = totals[f"goods_{key}"] + services
    return {key: str(value) for key, value in totals.items()}


def expiry(issued_on):
    day = date.fromisoformat(issued_on)
    for _ in range(7):
        day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
    return day.isoformat()


def calculate_order(profile, request, *, file_policy=None):
    """Calculate from schema-validated snapshots; raise OrderBlocked for unresolved facts."""
    products = unique_rows(profile["catalog"], "product_id", "/data/catalog")
    unique_rows(profile["prices"], "price_id", "/data/prices")
    unique_rows(profile["stocks"], "stock_id", "/data/stocks")
    unique_rows(profile["cases"], "case_id", "/data/cases")
    unique_rows(request["lines"], "item_id", "/data/lines")
    if any(row["product_id"] not in products for row in (*profile["prices"], *profile["stocks"])):
        raise OrderBlocked("PRODUCT_NOT_FOUND", "/data/catalog", "Прайс или склад ссылается на отсутствующий SKU.")
    ordered_quantities = Counter()
    for line in request["lines"]:
        quantity = Decimal(line["quantity_tons"])
        if quantity <= 0:
            raise OrderBlocked("UNCONFIRMED_FACT", "/data/lines", "Количество должно быть положительным.")
        ordered_quantities[line["product_id"]] += quantity
    total_mass = sum(ordered_quantities.values())
    capacity = Decimal(25) if file_policy is None else file_policy["capacity"]
    containers, remainder = divmod(total_mass, capacity)
    pickup = remainder if file_policy is None or file_policy["remainder"] == "pickup" else None
    if file_policy is not None and not file_policy["mixed_loading"] and len(ordered_quantities) > 1:
        containers, remainder, pickup = None, None, None
    small = total_mass <= 1
    order_date = request["order_date"]
    ordered = date.fromisoformat(order_date)
    max_age_days = profile.get("stock_max_age_days")
    if max_age_days is not None and (type(max_age_days) is not int or max_age_days < 0):
        raise OrderBlocked("POLICY_UNRESOLVED", "/rules/stock_max_age_days", "Укажите целое число дней от нуля.")
    prepared = {}
    for product_id, quantity in ordered_quantities.items():
        product = products.get(product_id)
        if not product or product["status"] != "active":
            raise OrderBlocked("PRODUCT_NOT_FOUND", "/data/lines", "Товар не найден среди активных SKU.")
        price = resolve_price(profile["prices"], product, order_date)
        stock, sources = available_stock(profile["stocks"], product_id, order_date, max_age_days=max_age_days)
        if quantity > stock:
            raise OrderBlocked("STOCK_INSUFFICIENT", "/data/stocks", "Суммарное количество SKU превышает доступный остаток.")
        seasonal = file_policy is None and not small and ordered.month <= 6 and product["season"] < ordered.year and quantity == stock
        prepared[product_id] = (product, price, sources, seasonal)
    loyalty = file_policy is None and loyalty_eligible(request, small)
    lines = []
    rules = profile["rules_ref"]
    for line in request["lines"]:
        product, price, stock_sources, seasonal = prepared[line["product_id"]]
        rates = {"loyalty": 3 if loyalty else 0, "seasonal_full_stock": 3 if seasonal else 0,
                     "volume": 5 if file_policy is None and containers >= 5 else 0}
        loyalty_sources = [request["customer_card_ref"]] if loyalty else []
        sources = {"loyalty": [rules, *loyalty_sources], "seasonal_full_stock": [rules, *stock_sources], "volume": [rules]}
        lines.append(calculate_line(line, product, price, rates, sources, stock_sources))
    snapshot = json.dumps(profile, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    profile_hash = sha256(snapshot.encode("utf-8")).hexdigest()
    version = f"{__version__}+profile.sha256.{profile_hash}"
    if file_policy is not None:
        from kp_plugin.engine.seafood_delivery import calculate_delivery

        return {**calculate_delivery(lines, total_mass, capacity, containers, remainder, pickup, file_policy),
                "implementation_version": version}
    costs = calculate_costs(request["logistics"], containers, rules)
    unknown = [cost["component"] for cost in costs if cost["state"] == "unknown"]
    request_hash = request["snapshot"]["sha256"]
    return {
        "calculation_id": sha256(f"{request_hash}:{version}".encode("ascii")).hexdigest(),
        "implementation_version": version,
        **{key: request[key] for key in ("profile_ref", "needs_ref", "selection_ref", "order_date", "issued_on")},
        "expires_on": expiry(request["issued_on"]), "currency": "RUB",
        "rounding_policy": "line_gross_then_discount_then_included_vat_HALF_UP_2",
        "validity_calendar": "MON_FRI_NO_HOLIDAYS_NEXT_WORKDAY_7",
        "lines": lines, "costs": costs, "small_wholesale": small,
        "fulfillment": {"total_quantity_tons": format(total_mass, "f"), "container_capacity_tons": "25",
                        "full_containers": int(containers), "pickup_tons": format(pickup, "f"), "sku_allocation": None,
                        "allocation_state": "not_specified_by_contract"},
        "totals": calculate_totals(lines, costs), "unknown_components": unknown,
        "total_label": "итог по известным компонентам", "review_state": "not_configured", "client_offer": False,
    }
