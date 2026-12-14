"""Normalized profile diagnostics and workbook seller consistency."""

from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from test_auto_xlsx import NS, build_book
from test_profile_offer_docx import write_seller_sheet

from kp_plugin.profile.auto_xlsx import load_auto_profile
from kp_plugin.profile.seafood_order import load_seafood_pricing
from kp_plugin.profile.seafood_xlsx import import_seafood
from kp_plugin.profile.validator import validate_normalized_profile, validate_profile

MINIMAL_PROFILE = Path(__file__).parent / "fixtures" / "minimal_profile"


@pytest.fixture
def profile():
    return load_seafood_pricing(MINIMAL_PROFILE)


def test_minimal_profile_loads_as_explicitly_fictional(profile):
    assert len(profile["catalog"]) == 2
    assert not validate_normalized_profile(profile, require_fictional=True)
    assert "вымышлено" in (MINIMAL_PROFILE / "cases.md").read_text(encoding="utf-8")


def test_collects_and_sorts_independent_errors(profile):
    rules = profile["rules"]
    rules["pricing"]["currency"] = ""
    rules["offer_validity_days"] = 0
    rules["discounts"]["mode"] = "sum_capped"
    discount = rules["discounts"]["rules"][0]
    del discount["percent"], discount["conditions"], discount["source_ref"]
    rules["seafood_logistics"]["tariffs"][0]["source_ref"] = "  "
    rules["delivery_tariffs"] = [{"destination": "Учебный причал", "source_ref": " "}]
    rules["seller_name"] = "ТД Рыба и партнеры"
    profile["seller"]["company"] = 'ООО "Рыба и партнеры"'

    profile["catalog"]["DEMO-01"]["source_ref"] = ""
    price = profile["prices"]["DEMO-01"][0]
    price.update(unit="pcs", valid_from="2026-12-20", valid_to="2026-12-10", source_ref=None)
    profile["prices"]["неизвестный/SKU"] = profile["prices"].pop("DEMO-02")
    profile["stocks"]["неизвестный~SKU"] = profile["stocks"].pop("DEMO-02")
    profile["stocks"]["DEMO-01"][0].pop("source_ref")

    issues = validate_normalized_profile(profile)
    diagnostics = {(item["code"], item["field_path"]) for item in issues}
    assert {
        ("RULE_INVALID", "/rules/pricing/currency"),
        ("RULE_INVALID", "/rules/offer_validity_days"),
        ("RULE_REQUIRED", "/rules/discounts/cap_percent"),
        ("RULE_REQUIRED", "/rules/discounts/rules/0/percent"),
        ("RULE_REQUIRED", "/rules/discounts/rules/0/conditions"),
        ("SOURCE_REF_REQUIRED", "/rules/discounts/rules/0/source_ref"),
        ("SOURCE_REF_REQUIRED", "/rules/delivery_tariffs/0/source_ref"),
        ("SOURCE_REF_REQUIRED", "/rules/seafood_logistics/tariffs/0/source_ref"),
        ("SOURCE_REF_REQUIRED", "/data/catalog/DEMO-01/source_ref"),
        ("SOURCE_REF_REQUIRED", "/data/prices/DEMO-01/0/source_ref"),
        ("SOURCE_REF_REQUIRED", "/data/stocks/DEMO-01/0/source_ref"),
        ("PRICE_PERIOD_INVALID", "/data/prices/DEMO-01/0/valid_to"),
        ("PRICE_UNIT_INCOMPATIBLE", "/data/prices/DEMO-01/0/unit"),
        ("PRICE_NOT_FOUND", "/data/catalog/DEMO-02/product_id"),
        ("PRODUCT_NOT_FOUND", "/data/prices/неизвестный~1SKU/0/product_id"),
        ("PRODUCT_NOT_FOUND", "/data/stocks/неизвестный~0SKU/0/product_id"),
        ("SELLER_DETAILS_CONFLICT", "/seller/company"),
    } <= diagnostics
    seller_error = next(item for item in issues if item["code"] == "SELLER_DETAILS_CONFLICT")
    assert "ТД Рыба и партнеры" in seller_error["message_ru"]
    assert 'ООО "Рыба и партнеры"' in seller_error["message_ru"]
    assert issues == sorted(issues, key=lambda item: (item["field_path"], item["code"], item["message_ru"]))
    assert issues == validate_normalized_profile(profile)


def test_duplicate_ids_and_overlapping_inclusive_price_dates(profile):
    profile["catalog"] = [
        {"product_id": sku, **row} for sku, row in profile["catalog"].items()
    ]
    profile["catalog"].append(dict(profile["catalog"][0]))
    prices = profile["prices"]["DEMO-01"]
    prices[0]["valid_to"] = "2026-12-15"
    prices.append({**prices[0], "valid_from": "2026-12-15", "valid_to": "2026-12-18", "unit_price": "185"})
    prices.append({**prices[0], "price_id": "DEMO-PRICE-03", "valid_from": "2026-12-19", "valid_to": "2026-12-19"})
    prices.append({**prices[0], "price_id": "DEMO-PRICE-04", "valid_from": "2026-02-29"})
    profile["stocks"]["DEMO-02"][0]["line_id"] = profile["stocks"]["DEMO-01"][0]["line_id"]
    discounts = profile["rules"]["discounts"]["rules"]
    discounts.append(dict(discounts[0]))

    assert {(item["code"], item["field_path"]) for item in validate_normalized_profile(profile)} == {
        ("DUPLICATE_ID", "/data/catalog/2/product_id"),
        ("DUPLICATE_ID", "/data/prices/DEMO-01/1/price_id"),
        ("PRICE_CONFLICT", "/data/prices/DEMO-01/1/valid_from"),
        ("PRICE_DATE_INVALID", "/data/prices/DEMO-01/3/valid_from"),
        ("DUPLICATE_ID", "/data/stocks/DEMO-02/0/line_id"),
        ("DUPLICATE_ID", "/rules/discounts/rules/1/id"),
    }


def test_inactive_sku_does_not_require_a_price(profile):
    profile["catalog"]["DEMO-02"]["status"] = "inactive"
    del profile["prices"]["DEMO-02"]
    assert not validate_normalized_profile(profile)


def test_fictional_markers_are_explicit_and_opt_in(profile):
    profile["seller"]["is_fictional"] = "нет"
    profile["catalog"]["DEMO-01"]["is_fictional"] = "возможно вымышлено"
    profile["prices"]["DEMO-01"][0].pop("is_fictional")
    profile["stocks"]["DEMO-01"][0]["is_fictional"] = False
    profile["rules"]["discounts"]["rules"][0].pop("is_fictional")
    profile["rules"]["seafood_logistics"]["tariffs"][0].pop("is_fictional")
    assert not validate_normalized_profile(profile)
    issues = validate_normalized_profile(profile, require_fictional=True)
    assert {item["code"] for item in issues} == {"FICTIONAL_MARKER_REQUIRED"}
    assert {item["field_path"] for item in issues} == {
        "/seller/is_fictional", "/data/catalog/DEMO-01/is_fictional", "/data/prices/DEMO-01/0/is_fictional",
        "/data/stocks/DEMO-01/0/is_fictional", "/rules/discounts/rules/0/is_fictional",
        "/rules/seafood_logistics/tariffs/0/is_fictional",
    }


def test_bad_structure_does_not_hide_unrelated_diagnostics(profile):
    profile["rules"] = []
    profile["catalog"]["DEMO-01"]["unit"] = "ящик"
    profile["stocks"] = [{"source_ref": "Учебный источник"}, None]
    profile["prices"]["DEMO-02"][0]["product_id"] = "DEMO-01"
    assert {(item["code"], item["field_path"]) for item in validate_normalized_profile(profile)} == {
        ("RULE_INVALID", "/rules"),
        ("CATALOG_UNIT_INVALID", "/data/catalog/DEMO-01/unit"),
        ("SKU_REQUIRED", "/data/stocks/0/product_id"),
        ("PROFILE_INVALID", "/data/stocks/1"),
        ("SKU_MISMATCH", "/data/prices/DEMO-02/0/product_id"),
        ("PRICE_NOT_FOUND", "/data/catalog/DEMO-02/product_id"),
        ("PRICE_CONFLICT", "/data/prices/DEMO-02/0/valid_from"),
    }


def test_legacy_validator_reports_missing_seasonal_percent_as_text():
    rules = {"discounts": {"rules": [{"id": "seasonal", "type": "seasonal_full_stock"}]}}
    assert validate_profile({}, {}, rules) == ["В правиле seasonal не задан процент (поле 'percent')"]
    rules["discounts"]["rules"][0]["percent"] = 3
    assert validate_profile({}, {}, rules) == []


def _append_rows(sheet_data, rows):
    for values in rows:
        number = len(sheet_data) + 1
        row = ET.SubElement(sheet_data, f"{{{NS}}}row", r=str(number))
        for column, value in enumerate(values):
            cell = ET.SubElement(row, f"{{{NS}}}c", r=f"{chr(65 + column)}{number}", t="inlineStr")
            ET.SubElement(ET.SubElement(cell, f"{{{NS}}}is"), f"{{{NS}}}t").text = value


def _seller_book(path, kind, seller_name):
    build_book(path, None)
    write_seller_sheet(path)
    with ZipFile(path) as book:
        parts = {name: book.read(name) for name in book.namelist()}
    sheet4 = "xl/worksheets/s4.xml"
    policies = ET.fromstring(parts[sheet4])
    rows = policies.find(f"{{{NS}}}sheetData")
    _append_rows(rows, [["Название продавца", seller_name]])
    if kind == "seafood":
        _append_rows(rows, [["Вместимость контейнера, т", "20"]])
        for index, records in enumerate((
            [["Артикул", "Название", "Категория", "Ед. продажи", "Статус", "Источник"],
             ["A", "Лазорь", "рыба", "т", "Активен", "Учебный источник"]],
            [["Артикул / ID", "Ед. цены", "Цена за единицу", "Действует с", "Действует по", "Валюта", "Источник"],
             ["A", "кг", "180", "2026-12-01", "2026-12-31", "RUB", "Учебный источник"]],
            [["Артикул / ID", "Склад", "Партия", "Всего, т", "Резерв, т", "Актуально на", "Источник"],
             ["A", "Учебный склад", "1", "4", "0", "2026-12-14", "Учебный источник"]],
        ), 1):
            sheet = ET.Element(f"{{{NS}}}worksheet")
            _append_rows(ET.SubElement(sheet, f"{{{NS}}}sheetData"), records)
            parts[f"xl/worksheets/s{index}.xml"] = ET.tostring(sheet, encoding="utf-8")
    parts[sheet4] = ET.tostring(policies, encoding="utf-8")
    with ZipFile(path, "w") as book:
        for name, content in parts.items():
            book.writestr(name, content)


def _load_workbook(kind, path, snapshot):
    if kind == "auto":
        return load_auto_profile(path).pricing
    import_seafood(path.read_bytes(), snapshot)
    return load_seafood_pricing(snapshot)


@pytest.mark.parametrize("kind", ["auto", "seafood"])
def test_workbook_conflicting_seller_names_stop_import(kind, tmp_path):
    book = tmp_path / "profile.xlsx"
    snapshot = tmp_path / "snapshot"
    _seller_book(book, kind, 'ООО "Рыба и партнеры"')
    with pytest.raises(ValueError) as caught:
        _load_workbook(kind, book, snapshot)
    for value in ("/seller/company", "Правила и поставка", "Реквизиты КП", 'ООО "Рыба и партнеры"', "Учебная компания"):
        assert value in str(caught.value)
    assert not snapshot.exists()


@pytest.mark.parametrize("kind", ["auto", "seafood"])
@pytest.mark.parametrize("seller_name", ["Учебная  компания", ""])
def test_workbook_matching_or_empty_rules_seller_name(kind, seller_name, tmp_path):
    book = tmp_path / "profile.xlsx"
    _seller_book(book, kind, seller_name)
    normalized = _load_workbook(kind, book, tmp_path / "snapshot")
    assert normalized["seller"]["company"] == "Учебная компания"
    assert normalized["rules"].get("seller_name", "") == seller_name
