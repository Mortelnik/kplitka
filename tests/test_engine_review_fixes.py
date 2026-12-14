"""Fixed monetary examples for both public pricing entry points."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from kp_plugin.engine.calculation import calculate_offer
from kp_plugin.engine.pricing import CalculationBlocked, Line, Order, calculate


@pytest.fixture
def profile():
    return {
        "catalog": {"T": {"name": "Товар", "unit": "t", "status": "active", "source_ref": "catalog"}},
        "prices": {"T": [{"unit": "t", "unit_price": "10", "currency": "RUB",
                          "valid_from": "2026-01-01", "valid_to": "2026-12-31",
                          "vat_basis": "not_applicable", "source_ref": "price"}]},
        "shipping_policy": "containers",
        "rules": {
            "pricing": {"currency": "RUB"},
            "seafood_logistics": {"small_wholesale_threshold_tons": "1", "container_capacity_tons": "1",
                                  "destinations": [], "tariffs": []},
            "discounts": {"mode": "best_one", "rules": [
                {"id": "D", "type": "unconditional", "conditions": {}, "percent": 5, "source_ref": "rule"},
            ]},
        },
    }


def order(tons):
    return Order(date(2026, 12, 14), (Line("T", Decimal(tons), "t"),))


@pytest.mark.parametrize("policy_section", ["discounts", "hard_limits"])
def test_small_wholesale_overrides_discount(profile, policy_section):
    profile["rules"].setdefault(policy_section, {})["small_wholesale_no_discounts"] = True
    small = order("0.5")
    result = calculate(profile, small)
    line, = result.lines
    assert result.fulfillment["small_wholesale"] is True
    assert line["discount_rate_percent"] == line["available_discount_percent"] == Decimal("0.00")
    assert line["discount_amount"] == Decimal("0.00")
    assert line["gross"] == Decimal("5.00")
    assert "мелкий опт" in line["discount_reason"].lower()
    assert line["eligible_discounts"] == []
    with pytest.raises(CalculationBlocked, match="0%") as caught:
        calculate(profile, replace(small, requested_discount_percent=Decimal("0.01")))
    assert (caught.value.code, caught.value.path) == ("DISCOUNT_EXCEEDED", "/requested_discount_percent")


@pytest.mark.parametrize(("threshold", "ban"), [("1", False), (None, True)])
def test_small_wholesale_requires_threshold_and_policy(profile, threshold, ban):
    if threshold is None:
        del profile["rules"]["seafood_logistics"]["small_wholesale_threshold_tons"]
    profile["rules"]["discounts"]["small_wholesale_no_discounts"] = ban
    line, = calculate(profile, order("0.5")).lines
    assert line["discount_amount"] == Decimal("0.25")


def test_profile_uses_requested_three_percent(profile):
    profile["rules"]["discounts"]["small_wholesale_no_discounts"] = True
    result = calculate(profile, replace(order("2.501"), requested_discount_percent=Decimal("3.00")))
    line, = result.lines
    assert line["available_discount_percent"] == Decimal("5.00")
    assert line["discount_rate_percent"] == Decimal("3.00")
    assert line["discount_amount"] == Decimal("0.75")
    assert line["gross"] == Decimal("24.26")
    assert result.implementation_version.startswith("1.0.0+profile.sha256.")


@pytest.mark.parametrize(("basis", "rate", "vat", "gross"), [
    ("included", "20", "2.06", "12.35"),
    ("excluded", "20", "2.47", "14.82"),
    ("not_applicable", None, "0.00", "12.35"),
])
def test_fractional_quantity_vat(profile, basis, rate, vat, gross):
    profile["prices"]["T"][0].update(vat_basis=basis, vat_rate_percent=rate)
    profile["rules"]["discounts"]["rules"] = []
    # 1.2345 t at 10 RUB/t rounds to 12.35 before tax.
    result = calculate(profile, order("1.2345"))
    assert result.lines[0]["base_amount"] == Decimal("12.35")
    assert result.goods_vat == Decimal(vat)
    assert result.goods_total == Decimal(gross)


def test_legacy_volume_uses_requested_three_percent():
    catalog = {"T": {"name": "Товар", "source_ref": "catalog", "container_capacity_tons": "1"}}
    prices = {"T": {"unit_price_rub_per_t": "10", "source_ref": "price"}}
    rules = {"discounts": {"rules": [{"id": "V", "type": "volume_containers", "percent": 5,
                                     "conditions": {"min_containers": 2}}]}}
    result = calculate_offer("T", "2.501", catalog, prices, rules, requested_discount=Decimal("3.00"))
    assert result["discount_amount"] == Decimal("0.75")
    assert result["total"] == Decimal("24.26")
    assert isinstance(result["pickup_tons"], Decimal)
    assert result["pickup_tons"] == Decimal("0.501")


@pytest.mark.parametrize(("years", "discount"), [("1.99", "0.00"), ("2", "1.25")])
def test_legacy_loyalty_threshold(years, discount):
    catalog = {"T": {"name": "Товар", "source_ref": "catalog", "container_capacity_tons": "1"}}
    prices = {"T": {"unit_price_rub_per_t": "10", "source_ref": "price"}}
    rules = {"discounts": {"rules": [{"id": "L", "type": "loyalty", "percent": 5,
                                     "conditions": {"min_client_tenure_years": 2}}]}}
    result = calculate_offer("T", "2.501", catalog, prices, rules, client_tenure_years=Decimal(years))
    assert result["discount_amount"] == Decimal(discount)


@pytest.mark.parametrize(("requested", "discount", "total"), [("3", "0.75", "24.26"), ("0", "1.25", "23.76")])
def test_legacy_piece_discount(requested, discount, total):
    catalog = {"P": {"unit": "pcs", "name": "Товар", "source_ref": "catalog"}}
    prices = {"P": {"unit": "pcs", "unit_price": "12.505", "tax_rate": "0", "tax_included": "нет",
                    "source_ref": "price"}}
    rules = {"piece_discount": {"percent": "5", "source_ref": "rule"}}
    result = calculate_offer("P", "2", catalog, prices, rules, requested_discount=Decimal(requested),
                             quantity_unit="pcs")
    assert result["discount_amount"] == Decimal(discount)
    assert result["total"] == Decimal(total)
