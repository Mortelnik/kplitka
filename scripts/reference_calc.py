"""Calculate independent expected totals from explicitly declared monetary inputs.

Input lines use the price unit, with all numeric values represented as decimal
strings. Delivery is a gross amount, null when unknown, or "0" when explicitly
confirmed as free or not applicable.
"""

import argparse
import json
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path


def decimal_value(value: str) -> Decimal:
    if not isinstance(value, str):
        raise TypeError("Expected a decimal string")
    number = Decimal(value)
    if not number.is_finite() or number < 0:
        raise ValueError("Expected a finite nonnegative decimal")
    return number


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def reference_totals(inputs: dict) -> dict:
    goods_total = goods_vat = Decimal("0.00")
    for row in inputs["lines"]:
        quantity = decimal_value(row["pricing_quantity"])
        price = decimal_value(row["unit_price"])
        discount = decimal_value(row["expected_discount_percent"])
        vat_rate = decimal_value(row["vat_rate_percent"])
        vat_basis = row["vat_basis"]
        if not quantity or not price or discount > 100 or vat_rate > 100:
            raise ValueError("Invalid line quantity, price, discount or VAT rate")
        if vat_basis not in {"included", "excluded", "not_applicable"}:
            raise ValueError("Unknown VAT basis")
        base = cents(quantity * price)
        discounted = base - cents(base * discount / 100)
        if vat_basis == "included":
            goods_vat += cents(discounted * vat_rate / (100 + vat_rate))
            goods_total += discounted
        elif vat_basis == "excluded":
            vat = cents(discounted * vat_rate / 100)
            goods_vat += vat
            goods_total += discounted + vat
        else:
            if vat_rate:
                raise ValueError("VAT rate must be zero when VAT does not apply")
            goods_total += discounted
    delivery = inputs["expected_delivery_gross"]
    if delivery is None:
        return {"goods_total": str(goods_total), "goods_vat": str(goods_vat),
                "delivery_gross": None, "known_total": str(goods_total), "payable_total": None}
    gross = cents(decimal_value(delivery))
    return {"goods_total": str(goods_total), "goods_vat": str(goods_vat), "delivery_gross": str(gross),
            "known_total": str(goods_total + gross), "payable_total": str(goods_total + gross)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    inputs = json.loads(args.input.read_text(encoding="utf-8-sig"))
    print(json.dumps(reference_totals(inputs), ensure_ascii=False))


if __name__ == "__main__":
    main()
