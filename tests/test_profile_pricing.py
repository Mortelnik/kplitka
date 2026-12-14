"""Profile-native pricing regressions with invented catalog and workbook data."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

import pytest
from test_auto_xlsx import build_book
from test_seafood_order import order_files  # noqa: F401

from kp_plugin import __version__
from kp_plugin.engine.pricing import CalculationBlocked, Line, Order, calculate
from kp_plugin.production import run_company_profile


def discount_rule(rule_id, percent):
    return {"id": rule_id, "type": "unconditional", "conditions": {}, "percent": percent, "source_ref": "Учебное правило"}


@pytest.fixture
def pricing_order():
    catalog = {sku: {"name": sku, "unit": unit, "status": "active", "source_ref": "Учебный каталог"}
               for sku, unit in (("T", "t"), ("KG", "kg"), ("PC", "pcs"))}
    prices = {sku: [{"unit": unit, "unit_price": price, "currency": "RUB",
                     "valid_from": "2026-12-01", "valid_to": "2026-12-13",
                     "vat_basis": basis, "vat_rate_percent": "20" if basis != "not_applicable" else None,
                     "source_ref": "Учебный прайс"}]
              for sku, unit, price, basis in (("T", "kg", "100", "included"), ("KG", "t", "1000", "excluded"),
                                              ("PC", "pcs", "3.335", "not_applicable"))}
    profile = {"catalog": catalog, "prices": prices, "rules": {"pricing": {"currency": "RUB"}, "discounts": {"rules": []}}}
    order = Order(date(2026, 12, 13), (Line("T", Decimal("0.001"), "t"), Line("KG", Decimal(1), "kg"),
                                      Line("PC", Decimal(1), "pcs")))
    return profile, order


def test_mixed_units_vat_and_unknown_delivery(pricing_order):
    profile, order = pricing_order
    result = calculate(profile, order)
    assert [(row["gross"], row["vat"]) for row in result.lines] == [
        (Decimal("100.00"), Decimal("16.67")),
        (Decimal("1.20"), Decimal("0.20")),
        (Decimal("3.34"), Decimal("0.00")),
    ]
    assert result.goods_total == result.known_total == Decimal("104.54")
    assert result.delivery["amount"] is None
    assert result.payable_total is None
    assert result.implementation_version.startswith(f"{__version__}+profile.sha256.")
    reordered = {**profile, "catalog": dict(reversed(list(profile["catalog"].items())))}
    assert calculate(reordered, replace(order, lines=order.lines[:1])).implementation_version == result.implementation_version
    profile["prices"]["T"][0]["unit_price"] = "105"
    assert calculate(profile, order).implementation_version != result.implementation_version


@pytest.mark.parametrize(("mode", "limit"), [("best_one", "5"), ("sum", "8"), ("sum_capped", "6")])
def test_discount_modes_and_lower_request(pricing_order, mode, limit):
    profile, order = pricing_order
    profile["rules"]["discounts"] = {"mode": mode, "cap_percent": 6,
                                      "rules": [discount_rule("A", 3), discount_rule("B", 5)]}
    assert calculate(profile, order).lines[0]["discount_rate_percent"] == Decimal(limit)
    result = calculate(profile, replace(order, requested_discount_percent=Decimal("2.50")))
    first = result.lines[0]
    assert first["discount_amount"] == Decimal("2.50")
    assert first["gross"] == Decimal("97.50")
    assert first["discount_reason"] == "Запрошенная скидка ниже доступной"
    with pytest.raises(CalculationBlocked) as raised:
        calculate(profile, replace(order, requested_discount_percent=Decimal(limit) + 1))
    assert raised.value.code == "DISCOUNT_EXCEEDED"
    assert raised.value.path == "/requested_discount_percent"
    assert f"{limit}%" in str(raised.value)


@pytest.mark.parametrize("percent", [None, "3", True, -1, 101])
def test_undefined_percent_for_applicable_discount(pricing_order, percent):
    profile, order = pricing_order
    rule = discount_rule("A", percent)
    if percent is None:
        del rule["percent"]
    profile["rules"]["discounts"] = {"mode": "best_one", "rules": [rule]}
    with pytest.raises(CalculationBlocked) as raised:
        calculate(profile, order)
    assert raised.value.code == "DISCOUNT_UNDEFINED"
    assert raised.value.path == "/rules/discounts/rules/0/percent"


@pytest.mark.parametrize(("section", "field", "value", "code", "path"), [
    ("catalog", "status", "inactive", "PRODUCT_NOT_FOUND", "/lines/0/sku"),
    ("catalog", "min_qty", "0.002", "QUANTITY_OUT_OF_RANGE", "/data/catalog/T/min_qty"),
    ("catalog", "max_qty", "0.0009", "QUANTITY_OUT_OF_RANGE", "/data/catalog/T/max_qty"),
    ("prices", "valid_to", "2026-12-12", "PRICE_NOT_FOUND", "/data/prices/T"),
    ("prices", "vat_rate_percent", None, "RULE_REQUIRED", "/data/prices/T/vat_rate_percent"),
])
def test_profile_constraints(pricing_order, section, field, value, code, path):
    profile, order = pricing_order
    row = profile[section]["T"]
    (row if section == "catalog" else row[0])[field] = value
    with pytest.raises(CalculationBlocked) as raised:
        calculate(profile, order)
    assert (raised.value.code, raised.value.path) == (code, path)


def test_category_vat_and_quantity_boundaries(pricing_order):
    profile, order = pricing_order
    profile["catalog"]["T"].update(category="A", min_qty="0.001", max_qty="0.001")
    profile["prices"]["T"][0]["vat_basis"] = None
    profile["rules"]["pricing"]["vat_by_category"] = {
        "A": {"basis": "excluded", "rate_percent": "7.5", "source_ref": "Учебный источник НДС"},
    }
    line = calculate(profile, order).lines[0]
    assert line["gross"] == Decimal("107.50")
    assert "Учебный источник НДС" in line["source_refs"]


def test_auto_profile_discount_request(tmp_path):
    workbook = tmp_path / "profile.xlsx"
    build_book(workbook, 15000)
    with ZipFile(workbook) as source:
        entries = {name: source.read(name) for name in source.namelist()}
    entries["xl/worksheets/s4.xml"] = entries["xl/worksheets/s4.xml"].replace(
        "Скидка в примере 0%".encode(), "Скидка в примере 3%".encode())
    with ZipFile(workbook, "w") as archive:
        for name, value in entries.items():
            archive.writestr(name, value)
    request = {"as_of": "2026-12-11", "buyer": "Учебный", "destination": "Москва",
               "lines": [{"sku": "A", "quantity": 1}], "requested_discount_percent": "1.5"}
    result = run_company_profile(tmp_path, json.dumps(request), tmp_path / "output")
    assert result["goods_total"] == Decimal("1477500.00")
    assert result["payable_total"] == Decimal("1492500.00")
    assert result["lines"][0]["discount_reason"] == "Запрошенная скидка ниже доступной"


def test_seafood_profile_discount_and_unknown_delivery(order_files, tmp_path):  # noqa: F811
    profile, request, logistics, _ = order_files
    logistics["tariffs"] = []
    rules = {"pricing": {"currency": "RUB"}, "seafood_logistics": logistics,
             "discounts": {"mode": "best_one", "rules": [discount_rule("A", 3)]}}
    (profile / "rules.json").write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    request["lines"][0] = {"sku": "SKU-0", "quantity": "5000", "unit": "кг"}
    request["requested_discount_percent"] = "2"
    result = run_company_profile(profile, json.dumps(request), tmp_path / "output")
    summary = json.loads(Path(result["summary_path"]).read_text(encoding="utf-8"))
    assert len(summary["lines"]) == 10
    assert summary["lines"][0]["gross_after_discount"] == "447125.00"
    assert summary["lines"][0]["quantity_tons"] == "5"
    assert summary["goods_total"] == summary["known_total"] == "6069875.00"
    assert summary["delivery"]["status"] == "requires_confirmation"
    assert summary["payable_total"] is None
