"""Translate documented workbook values into profile pricing rules."""

import json
import re
from decimal import Decimal

from kp_plugin.engine.order_calculation import OrderBlocked


def vat_basis(value):
    if value is None or value == "":
        return None
    key = str(value).strip().casefold()
    return {
        "да": "included", "true": "included", "1": "included", "yes": "included",
        "включён": "included", "включен": "included", "included": "included",
        "нет": "excluded", "false": "excluded", "0": "excluded", "no": "excluded",
        "сверху": "excluded", "excluded": "excluded", "не применяется": "not_applicable",
        "not_applicable": "not_applicable",
    }.get(key, key)


def price_tax(basis, fraction):
    basis = vat_basis(basis)
    rate = str(Decimal(str(fraction)) * 100) if fraction not in (None, "") else None
    return {"vat_basis": basis, "vat_rate_percent": rate}


def workbook_rules(fields):
    def value(label):
        return fields.get(label, {}).get("value")

    label = "Условия и предел скидок"
    condition = fields.get(label, {})
    raw = condition.get("value")
    if raw in (None, ""):
        label = "Скидка, %"
        condition = fields.get(label, {})
        raw = condition.get("value")
    combination = str(value("Сочетание скидок") or "").strip().casefold()
    no_discounts = combination in {"в учебном примере скидки отсутствуют", "скидки отсутствуют"}
    rules = {"pricing": {"currency": "RUB"}}
    vat = value("НДС по категориям")
    if vat not in (None, ""):
        try:
            policies = json.loads(vat, parse_float=Decimal)
        except (ValueError, TypeError) as error:
            raise OrderBlocked("RULE_INVALID", "/rules/pricing/vat_by_category", "Укажите объект категорий НДС.") from error
        if not isinstance(policies, dict) or any(not isinstance(policy, dict) for policy in policies.values()):
            raise OrderBlocked("RULE_INVALID", "/rules/pricing/vat_by_category", "Укажите объект категорий НДС.")
        rules["pricing"]["vat_by_category"] = policies
    if raw not in (None, ""):
        match = re.fullmatch(r"Скидка(?: в примере)?\s+([0-9]+(?:[.,][0-9]+)?)\s*%", str(raw).strip(), re.IGNORECASE)
        if isinstance(raw, str) and raw.lstrip().startswith("["):
            entries = json.loads(raw, parse_float=Decimal)
            if not isinstance(entries, list) or any(not isinstance(rule, dict) for rule in entries):
                raise OrderBlocked("RULE_INVALID", "/rules/discounts/rules", "Укажите список объектов скидок.")
        else:
            percent = (Decimal(match[1].replace(",", ".")) if match else
                       raw if label == "Скидка, %" and isinstance(raw, Decimal) else None)
            entries = [{"id": "profile_discount", "type": "unconditional", "conditions": {},
                        "percent": percent, "source_ref": f"Правила и поставка, строка {condition['number']}: {label}"}]
        locator = f"profile.xlsx, Правила и поставка!{condition['number']}"
        for entry in entries:
            if entry.get("source_ref"):
                entry["source_ref"] = f"{locator}: {entry['source_ref']}"
        if no_discounts and any(entry.get("percent") not in (None, 0) for entry in entries):
            raise OrderBlocked("RULE_INVALID", "/rules/discounts/mode", "Условия скидки противоречат строке сочетания.")
        mode = combination or ("best_one" if len(entries) == 1 else None)
        if no_discounts:
            mode = "best_one"
        rules["discounts"] = {"rules": entries, "mode": mode}
        cap = value("Предел сочетания скидок, %")
        if cap is not None:
            rules["discounts"]["cap_percent"] = cap
    elif no_discounts:
        rules["discounts"] = {"rules": []}

    validity = value("Срок действия КП")
    match = re.fullmatch(r"([0-9]+) календарных дней(?: в учебном примере)?", str(validity).strip(), re.IGNORECASE)
    if match:
        rules["offer_validity_days"] = int(match[1])
    elif isinstance(validity, Decimal) and validity == validity.to_integral_value():
        rules["offer_validity_days"] = int(validity)
    age = value("Максимальный возраст остатков, дней")
    if age is not None:
        days = Decimal(str(age))
        if not days.is_finite() or days < 0 or days != days.to_integral_value():
            raise OrderBlocked("RULE_INVALID", "/rules/stock_max_age_days", "Укажите целое число дней от нуля.")
        rules["stock_max_age_days"] = int(days)
    return rules
