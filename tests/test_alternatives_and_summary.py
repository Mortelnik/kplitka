"""Profile route contracts, exercised with synthetic profiles through their public entry points."""

import csv
import json
from decimal import Decimal
from pathlib import Path

import pytest
from docx import Document
from test_auto_xlsx import build_book
from test_production_wiring import payload, write_csv  # noqa: F401
from test_seafood_order import order_files  # noqa: F401

from kp_plugin.production import main, run_company_profile
from scripts.run_eval import evaluate_case


def rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.parametrize("shipping,modern", [(None, False), ("23.45", True)])
def test_needs_document_uses_saved_totals_and_sources(payload, tmp_path, shipping, modern):  # noqa: F811
    folder = Path(payload["profile_dir"])
    (folder / "cases.md").write_text("## Учебная поставка\nSKU: P1\n", encoding="utf-8")
    (folder / "rules.json").write_text(json.dumps({
        "pricing": {"currency": "RUB"}, "discounts": {"rules": [
            {"id": "test", "type": "loyalty", "percent": 5, "source_ref": "Учебное правило стажа"}]},
    }), encoding="utf-8")
    payload["raw_text"] = "Учебный товар 26 т"
    payload["needs"]["items"][0]["quantity"] = "26"
    payload["settings"]["client_tenure_years"] = "1"
    if modern:
        prices = rows(folder / "price.csv")
        prices[0].update(unit_price="120", unit="т")
        write_csv(folder / "price.csv", prices)
    if shipping is not None:
        payload["settings"].update(delivery_cost=shipping, delivery_sources=[
            {**payload["settings"]["input_sources"][0], "source_id": "Учебный тариф"}])
    result = run_company_profile(folder, json.dumps(payload), tmp_path / "output")
    summary = json.loads(Path(result["summary_path"]).read_text(encoding="utf-8"))
    word = Document(result["document_path"])
    paragraphs = [p.text for p in word.paragraphs]
    goods = Decimal("3260.40" if modern else "2717.00")
    known = goods if shipping is None else goods + Decimal(shipping)
    assert Decimal(summary["goods_total"]) == goods
    assert Decimal(summary["known_total"]) == known
    assert f"Итог по известным компонентам — {money_text(known)}" in paragraphs
    if shipping is None:
        assert summary["payable_total"] is None
        assert "/delivery" in summary["unknown_conditions"]
        assert "Сумма к оплате требует согласования." in paragraphs
    else:
        assert Decimal(summary["payable_total"]) == known
        assert "/delivery" not in summary["unknown_conditions"]
        assert f"К оплате — {money_text(known)}" in paragraphs
        assert f"Доставка отдельно — {money_text(Decimal(shipping))}" in paragraphs
        assert "Сумма к оплате требует согласования." not in paragraphs
    price_cell = word.tables[0].rows[1].cells[2].text.replace("\u00a0", " ")
    assert price_cell == ("120,00 ₽" if modern else "100,00 ₽") + "\nза т"
    assert any(summary["case_refs"][0]["source_ref"] in p for p in paragraphs)
    refs = {(item["kind"], item["source_ref"]) for item in summary["sources"]}
    assert {("discount", "Учебное правило стажа"), ("catalog", "TEST ONLY catalog")} <= refs
    questions = summary["remaining_questions"]
    assert len(questions) == len({q["field_path"] for q in questions})
    assert all("Уточните Уточните" not in q["question_ru"] for q in questions)


def money_text(amount):
    return f"{amount:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def test_missing_needs_fields_have_one_question_each(payload, tmp_path):  # noqa: F811
    payload.update(raw_text="Учебный товар", needs={"items": [{"product_name": "Учебный товар"}]})
    result = run_company_profile(Path(payload["profile_dir"]), json.dumps(payload), tmp_path / "out")
    questions = result["remaining_questions"]
    paths = [q["field_path"] for q in questions]
    for field in ("quantity", "unit"):
        assert paths.count(f"/needs/positions/1/{field}") == 1
        assert f"items[0].{field}" not in paths
    assert all("Уточните Уточните" not in q["question_ru"] for q in questions)


@pytest.fixture
def seafood(order_files):  # noqa: F811
    profile, request, logistics, _ = order_files
    rules = {"pricing": {"currency": "RUB"}, "discounts": {"rules": []}, "seafood_logistics": logistics}
    (profile / "rules.json").write_text(json.dumps(rules), encoding="utf-8")
    return profile, request, rules


@pytest.mark.parametrize("partial", [{}, {"quantity": "10"}, {"unit": "кг"}])
def test_seafood_missing_quantity_points_to_original_line(seafood, tmp_path, partial):
    profile, request, _ = seafood
    request["lines"][2] = {"sku": "SKU-2", **partial}
    result = evaluate_case(profile, {"request": request, "expected_outcome": "clarify",
                           "required_clarifications": ["/lines/2/quantity_tons"]}, tmp_path / "out")
    assert result["passed"]
    assert "количество" in result["remaining_questions"][0]["question_ru"]


def test_empty_seafood_line_exposes_both_missing_fields(seafood, tmp_path):
    profile, request, _ = seafood
    request["lines"] = [{}]
    assert evaluate_case(profile, {"request": request, "expected_outcome": "clarify",
                         "required_clarifications": ["/lines/0/sku", "/lines/0/quantity_tons"]},
                         tmp_path / "out")["passed"]


def test_discount_refusal_is_priced_and_cli_keeps_changes(seafood, tmp_path, capsys):
    profile, request, rules = seafood
    rules["discounts"] = {"mode": "best_one", "rules": [
        {"id": "test", "type": "unconditional", "percent": 3, "conditions": {}, "source_ref": "Учебная скидка"}]}
    (profile / "rules.json").write_text(json.dumps(rules), encoding="utf-8")
    request.update(requested_discount_percent="4", lines=request["lines"][:1])
    path = tmp_path / "input.json"
    path.write_text(json.dumps(request), encoding="utf-8")
    assert main(["--input", str(path), "--profile", str(profile), "--output-dir", str(tmp_path / "out")]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["code"] == "DISCOUNT_EXCEEDED" and result["ok"] is False
    alt, = result["alternatives"]
    assert alt["request_changes"] == result["request_changes"] == [
        {"field_path": "/requested_discount_percent", "before": "4", "after": "3"}]
    assert alt["goods_total"] == alt["known_total"] == "442562.50"
    assert alt["payable_total"] is None and alt["delivery"]["status"] == "requires_confirmation"
    assert not list((tmp_path / "out").glob("run-*"))
    assert evaluate_case(profile, {"request": request, "expected_outcome": "refuse_with_alternatives"},
                         tmp_path / "eval")["passed"]


def test_missing_sku_search_checks_category_price_stock_and_order(seafood, tmp_path):
    profile, request, _ = seafood
    catalog = rows(profile / "catalog.csv")
    for row in catalog:
        row["category"] = "рыба"
    catalog[0]["category"] = "икра"
    catalog[1]["status"] = "inactive"
    write_csv(profile / "catalog.csv", catalog)
    prices = rows(profile / "price.csv")
    prices[2]["valid_to"] = "2026-12-11"
    write_csv(profile / "price.csv", prices)
    stocks = rows(profile / "warehouse_stock.csv")
    stocks[3]["on_hand_tons"] = "1"
    write_csv(profile / "warehouse_stock.csv", stocks)
    request["lines"] = [request["lines"][9], {"sku": "?", "category": "рыба", "quantity_tons": "5"}]
    result = run_company_profile(profile, json.dumps(request), tmp_path / "out")
    assert result["code"] == "PRODUCT_NOT_FOUND" and result["ok"] is False
    for i, alt in enumerate(result["alternatives"], 4):
        assert alt["request_changes"] == [{"field_path": "/lines/1/sku", "before": "?", "after": f"SKU-{i}"}]
        assert alt["lines"][0]["sku"] == "SKU-9"
        assert alt["known_total"] == 5 * (Decimal(prices[9]["unit_price_rub_per_t"]) + Decimal(prices[i]["unit_price_rub_per_t"]))
    assert len(result["alternatives"]) == 3


@pytest.mark.parametrize("destination,limit,count", [("Москва", "4514999.99", True),
                                                    ("Без тарифа", "3000000", True),
                                                    ("Москва", "1514999.99", False)])
def test_auto_budget_respects_payable_and_unknown_shipping(tmp_path, destination, limit, count):
    build_book(tmp_path / "profile.xlsx", 15000)
    request = {"as_of": "2026-12-11", "buyer": "Тест", "lines": [{"sku": "A", "quantity": 3}],
               "destination": destination, "budget_limit": limit}
    result = run_company_profile(tmp_path, json.dumps(request), tmp_path / "out")
    assert result["code"] == "BUDGET_EXCEEDED" and result["ok"] is False
    assert result["delivery"]["status"] == ("confirmed" if destination == "Москва" else "requires_confirmation")
    assert bool(result["alternatives"]) == count
    for alt in result["alternatives"]:
        change, = alt["request_changes"]
        assert change["field_path"] == "/lines/0/quantity" and change["before"] == 3
        assert type(change["after"]) is int and 1 <= change["after"] < 3
        revised = {**request, "lines": [{"sku": "A", "quantity": change["after"]}]}
        replay = run_company_profile(tmp_path, json.dumps(revised), tmp_path / "replay")
        assert replay["ok"] and replay["payable_total"] == alt["payable_total"]
        assert replay["known_total"] == alt["known_total"] <= Decimal(limit)
    if not count:
        assert "нет варианта" in result["error"]


def test_category_vat_and_catalog_sources(seafood, tmp_path):
    profile, request, rules = seafood
    request["lines"] = request["lines"][:1]
    catalog = rows(profile / "catalog.csv")
    catalog[0]["category"] = "рыба"
    write_csv(profile / "catalog.csv", [{**row, "category": row.get("category", "")} for row in catalog])
    prices = rows(profile / "price.csv")
    prices[0]["tax_included"] = ""
    rules["pricing"]["vat_by_category"] = {"рыба": {"basis": "included", "rate_percent": "10", "source_ref": "Учебный НДС"}}
    write_csv(profile / "price.csv", prices)
    (profile / "rules.json").write_text(json.dumps(rules), encoding="utf-8")
    result = run_company_profile(profile, json.dumps(request), tmp_path / "out")
    refs = {(item["kind"], item["source_ref"]) for item in result["sources"]}
    assert {("vat", "Учебный НДС"), ("catalog", "catalog.csv, строка 2: catalog")} <= refs


def test_seafood_budget_switches_sku_at_minimum_lot(seafood, tmp_path):
    profile, request, _ = seafood
    catalog = rows(profile / "catalog.csv")
    for row in catalog:
        row.update(min_qty="5", max_qty="5")
    write_csv(profile / "catalog.csv", catalog)
    request.update(lines=[{"sku": "SKU-9", "quantity": "5000", "unit": "кг"}], budget_limit="456250.00")
    result = run_company_profile(profile, json.dumps(request), tmp_path / "out")
    alt, = result["alternatives"]
    change, = alt["request_changes"]
    assert change == {"field_path": "/lines/0/sku", "before": "SKU-9", "after": "SKU-0"}
    assert alt["payable_total"] is None and alt["known_total"] == Decimal(request["budget_limit"])
    request["lines"][0]["sku"] = change["after"]
    assert run_company_profile(profile, json.dumps(request), tmp_path / "replay")["ok"]


def test_auto_substitution_preserves_original_indices_and_group_pricing(tmp_path):
    build_book(tmp_path / "profile.xlsx", 15000)
    request = {"as_of": "2026-12-11", "buyer": "Тест", "destination": "Москва",
               "lines": [{"sku": sku, "quantity": 1} for sku in ("A", "A", "?")]}
    result = run_company_profile(tmp_path, json.dumps(request), tmp_path / "out")
    assert result["field_path"] == "/lines/2/sku"
    alt, = result["alternatives"]
    assert alt["request_changes"] == [{"field_path": "/lines/2/sku", "before": "?", "after": "A"}]
    assert len(alt["lines"]) == 1 and alt["lines"][0]["quantity"] == 3
    assert alt["payable_total"] == 4515000


def test_two_minimum_lots_need_two_cheaper_substitutions(seafood, tmp_path):
    profile, request, _ = seafood
    catalog = rows(profile / "catalog.csv")
    for row in catalog:
        row.update(min_qty="5", max_qty="5")
    write_csv(profile / "catalog.csv", catalog)
    request.update(lines=request["lines"][-2:], budget_limit="948750.00")
    result = run_company_profile(profile, json.dumps(request), tmp_path / "out")
    alt = result["alternatives"][0]
    assert {row["sku"] for row in alt["lines"]} == {"SKU-0", "SKU-1"}
    assert {change["field_path"] for change in alt["request_changes"]} == {"/lines/0/sku", "/lines/1/sku"}
    assert alt["known_total"] == Decimal(request["budget_limit"])
