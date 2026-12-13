"""Regression cases for catalog pricing units and automotive profile tariffs."""

from decimal import Decimal

import pytest
from test_order_calculation import approve_test_stocks, refresh
from test_production_v2 import ready_bundle

from kp_plugin.engine.calculation import calculate_offer
from kp_plugin.order_production import calculate_order_bundle


@pytest.mark.parametrize(("quantity", "input_unit", "catalog_unit", "price"), [
    ("2.5", "т", "т", "110000"),
    ("2500", "кг", "т", "110000"),
    ("2.5", "t", "кг", "110"),
    ("2500", "kg", "кг", "110"),
])
def test_fish_priced_in_catalog_unit(quantity, input_unit, catalog_unit, price):
    result = calculate_offer(
        "sku", quantity,
        {"sku": {"name": "Кальмар", "source_ref": "catalog", "unit": catalog_unit, "container_capacity_tons": "25"}},
        {"sku": {"unit_price": price, "unit": catalog_unit, "tax_rate": "0.10",
                 "tax_included": "да", "source_ref": "price"}},
        {"discounts": {"rules": []}}, quantity_unit=input_unit,
    )
    assert result["total"] == Decimal("275000.00")
    assert result["tax"] == Decimal("25000.00")
    assert result["pickup_tons"] == 2.5


def car_offer(quantity, tariffs, *, unit="pcs", discount="5", date="2026-12-13"):
    return calculate_offer(
        "car", quantity, {"car": {"name": "Учебное авто", "unit": "шт.", "source_ref": "catalog"}},
        {"car": {"unit": "шт", "unit_price": "1220000", "tax_rate": "0.22",
                 "tax_included": "да", "source_ref": "price"}},
        {"piece_discount": {"percent": discount, "source_ref": "car-profile"},
         "delivery_tariffs": tariffs}, quantity_unit=unit, destination="Москва", order_date=date,
    )


@pytest.fixture
def tariff():
    return {"destination": "Москва", "currency": "RUB", "basis": "per_unit", "gross_amount": "30000",
            "valid_from": "2026-12-01", "valid_to": "2026-12-13", "source_ref": "auto-profile:delivery"}


def test_cars_use_piece_profile_rules(tariff):
    result = car_offer("3", [tariff])
    assert result["quantity"] == 3
    assert result["base_amount"] == Decimal("3660000.00")
    assert result["discount_amount"] == Decimal("183000.00")
    assert result["tax"] == Decimal("627000.00")
    assert result["total"] == Decimal("3477000.00")
    assert result["delivery"]["amount"] == Decimal("90000.00")
    assert result["delivery"]["included_in_goods_total"] is False
    assert "containers" not in result


def test_changed_profile_tariff_applies_without_changing_goods(tariff):
    old = car_offer("3", [tariff])
    new = car_offer("3", [{**tariff, "basis": "per_order", "gross_amount": "55000"}])
    assert new["total"] == old["total"]
    assert new["delivery"]["amount"] == Decimal("55000.00")


@pytest.mark.parametrize("reason", ["missing", "expired", "conflict"])
def test_unknown_car_delivery(tariff, reason):
    tariffs = [] if reason == "missing" else [tariff]
    if reason == "conflict":
        tariffs.append({**tariff, "gross_amount": "40000"})
    date = "2026-12-14" if reason == "expired" else "2026-12-13"
    result = car_offer("3", tariffs, date=date)
    assert result["delivery"]["status"] == "requires_confirmation"
    assert result["delivery"]["amount"] is None
    assert result["total"] == Decimal("3477000.00")


@pytest.mark.parametrize(("qty", "unit"), [("1.5", "pcs"), ("3", "т"), ("0", "pcs")])
def test_cars_reject_fractional_count_or_mass(qty, unit):
    assert isinstance(car_offer(qty, [], unit=unit), str)


def test_weight_order_accepts_kg_price_and_keeps_fulfillment_in_tons():
    bundle = ready_bundle()
    approve_test_stocks(bundle)
    profile = bundle["profile"]["data"]
    profile["catalog"][0]["unit"] = "kg"
    profile["prices"][0].update(unit="kg", unit_price="100.00")
    refresh(bundle)
    result = calculate_order_bundle(bundle)["data"]["result"]
    first = result["lines"][0]
    assert first["quantity_tons"] == "75"
    assert first["unit"] == "kg"
    assert first["unit_price"] == "100.00"
    assert first["gross_before_discount"] == "7500000.00"
    assert result["fulfillment"]["full_containers"] == 5
    assert result["totals"]["goods_gross"] == "15753000.00"


def test_selection_normalizes_kg_catalog_limits_but_preserves_stock_tons():
    from kp_plugin.llm.p4_catalog import P4Catalog
    from kp_plugin.llm.protocol_v2 import select_products_v2
    from kp_plugin.llm.selection import CatalogProduct, SelectionSource

    bundle = ready_bundle()
    profile = bundle["profile"]["data"]
    profile["catalog"][0]["unit"] = "kg"
    profile["prices"][0].update(unit="kg", unit_price="100.00")
    refresh(bundle)
    products = []
    for row in profile["catalog"]:
        source = SelectionSource(**row["source_refs"][0])
        in_kg = row["unit"] == "kg"
        products.append(CatalogProduct(
            product_id=row["product_id"], name=row["name"], status="active", sources=(source,),
            unit="кг" if in_kg else "т", min_quantity=Decimal(1000) if in_kg else None,
            stock_quantity=Decimal(100), stock_sources=(source,), constraints_check="passed",
            constraint_sources=(source,),
        ))
    result = select_products_v2(bundle["needs"], bundle["profile"], P4Catalog(tuple(products), (), ()),
                                meta=bundle["selection"]["meta"], product_ids={1: "fish-2025", 2: "shrimp-2024"})
    assert result["data"]["items"][0]["quantity_tons"] == "75"
    assert result["data"]["items"][0]["state"] == "selected"
