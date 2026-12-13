"""Open reference cases for R2 orders; expected money is fixed outside R2."""

import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from docx import Document
from test_production_v2 import ready_bundle, refresh_snapshot, synthetic_document_bundle

from kp_plugin.engine.order_calculation import OrderBlocked, calculate_order
from kp_plugin.order_production import calculate_order_bundle


def refresh(bundle):
    profile, selection, request = (bundle[key] for key in ("profile", "selection", "calculation_request"))
    refresh_snapshot(profile)
    selection["data"]["profile_ref"] = profile["data"]["snapshot"]
    refresh_snapshot(selection)
    request["data"]["profile_ref"] = profile["data"]["snapshot"]
    request["data"]["selection_ref"] = selection["data"]["snapshot"]
    refresh_snapshot(request)


def approve_test_stocks(bundle):
    ordered = bundle["calculation_request"]["data"]["order_date"]
    for row in bundle["profile"]["data"]["stocks"]:
        row["checked_for_order_date"] = ordered
        row["review_record_ref"] = row["source_refs"][0]
    refresh(bundle)


@pytest.fixture
def order_data():
    bundle = ready_bundle()
    approve_test_stocks(bundle)
    return bundle["profile"]["data"], bundle["calculation_request"]["data"]


@pytest.mark.parametrize(("a", "b", "containers", "pickup", "small", "rates"), [
    ("13", "13", 1, "1", False, ["3", "3"]),
    ("0.500", "0.499", 0, "0.999", True, ["0", "0"]),
    ("0.500", "0.500", 0, "1.000", True, ["0", "0"]),
    ("0.500", "0.501", 0, "1.001", False, ["3", "3"]),
    ("75", "49.999", 4, "24.999", False, ["6", "3"]),
    ("75", "50", 5, "0", False, ["11", "8"]),
    ("75", "51", 5, "1", False, ["11", "11"]),
])
def test_order_thresholds(order_data, a, b, containers, pickup, small, rates):
    profile, request = order_data
    for line, qty in zip(request["lines"], (a, b), strict=True):
        line["quantity_tons"] = qty
    result = calculate_order(profile, request)
    assert result["fulfillment"]["full_containers"] == containers
    assert Decimal(result["fulfillment"]["pickup_tons"]) == Decimal(pickup)
    assert result["small_wholesale"] is small
    assert [line["discount_rate_percent"] for line in result["lines"]] == rates


def test_manual_money_reference(order_data):
    profile, request = order_data
    request["lines"][1]["quantity_tons"] = "50"
    # 7.5m * 0.89 = 6.675m and 10m * 0.92 = 9.2m.
    # Included VAT: 6.675m / 11 and 9.2m * 22 / 122, rounded independently.
    result = calculate_order(profile, request)
    assert result["totals"] == {
        "goods_before_discount": "17500000.00", "goods_discount": "1625000.00",
        "goods_gross": "15875000.00", "goods_vat": "2265834.57", "goods_net": "13609165.43",
        "known_services_net": "4500000.00", "known_services_vat": "990000.00",
        "known_services_gross": "5490000.00", "known_total_net": "18109165.43",
        "known_total_vat": "3255834.57", "known_total_gross": "21365000.00",
    }
    assert result["unknown_components"] == ["handling", "storage"]


@pytest.mark.parametrize(("problem", "code"), [
    ("unknown stock", "STOCK_UNKNOWN"),
    ("duplicate price", "POLICY_UNRESOLVED"),
    ("expired price", "PRICE_NOT_FOUND"),
    ("unknown tenure", "DISCOUNT_ELIGIBILITY_UNKNOWN"),
    ("repeat sku", "STOCK_INSUFFICIENT"),
])
def test_block_whole_order(order_data, problem, code):
    profile, request = order_data
    if problem == "unknown stock":
        profile["stocks"][1]["reserved_other_tons"] = None
    elif problem == "duplicate price":
        profile["prices"].append({**profile["prices"][1], "price_id": "duplicate"})
    elif problem == "expired price":
        profile["prices"][1]["valid_to"] = "2026-02-09"
    elif problem == "unknown tenure":
        request["customer_since"] = {"state": "unknown", "value": None, "evidence": []}
    else:
        request["lines"][1]["product_id"] = request["lines"][0]["product_id"]
    with pytest.raises(OrderBlocked) as caught:
        calculate_order(profile, request)
    assert caught.value.code == code


def test_blocked_envelope_contains_no_money():
    bundle = ready_bundle()
    result = calculate_order_bundle(bundle)["data"]
    assert result["status"] == "blocked"
    assert result["result"] is None
    assert result["issues"][0]["code"] == "STOCK_UNKNOWN"


def test_launcher_creates_order_document_pair(tmp_path):
    bundle = synthetic_document_bundle(tmp_path)
    approve_test_stocks(bundle)
    source = tmp_path / "input.json"
    source.write_text(json.dumps({key: bundle[key] for key in
                                 ("profile", "needs", "selection", "calculation_request")}), encoding="utf-8")
    output = tmp_path / "output"
    repo = Path(__file__).resolve().parents[1]
    launcher = repo / "plugins/fish-kp/skills/generate-fish-kp/scripts/run_production.py"
    run = subprocess.run(
        [sys.executable, "-I", str(launcher), "--runtime-root", str(repo), "--protocol-v2",
         "--input", str(source), "--output-dir", str(output)],
        capture_output=True, encoding="utf-8", timeout=30, check=True,
    )
    response = json.loads(run.stdout)
    calculation = response["calculation_result"]["data"]["result"]
    assert len(calculation["lines"]) == 2
    assert calculation["totals"]["goods_gross"] == "15753000.00"
    word, = output.rglob("*.docx")
    summary, = output.rglob("*.json")
    assert json.loads(summary.read_text(encoding="utf-8"))["data"]["calculation"] == calculation
    doc = Document(word)
    tables = "\n".join(cell.text for table in doc.tables for row in table.rows for cell in row.cells)
    assert all(line["product_name"] in tables for line in calculation["lines"])



def test_unknown_individual_delivery_does_not_increase_total(order_data):
    profile, request = order_data
    request["logistics"]["tariff_mode"] = "individual"
    request["logistics"]["costs"][0].update(
        state="unknown", basis=None, amount=None, vat_basis=None, vat_rate_percent=None, source_refs=[],
    )
    result = calculate_order(profile, request)
    assert result["unknown_components"] == ["delivery", "handling", "storage"]
    assert result["costs"][0]["gross"] is None
    assert result["totals"]["known_total_gross"] == "15753000.00"


def test_season_cutoff_and_discount_after_reserves(order_data):
    profile, request = order_data
    profile["stocks"][1]["reserved_other_tons"] = "1"
    request["lines"][1]["quantity_tons"] = "50"
    assert [row["discount_rate_percent"] for row in calculate_order(profile, request)["lines"]] == ["11", "11"]
    request["order_date"] = "2026-07-01"
    for row in profile["stocks"]:
        row["checked_for_order_date"] = request["order_date"]
    for row in profile["prices"]:
        row["valid_to"] = request["order_date"]
    assert [row["discount_rate_percent"] for row in calculate_order(profile, request)["lines"]] == ["8", "8"]


def test_new_revision_recalculates_both_lines_and_preserves_old_totals():
    bundle = ready_bundle()
    approve_test_stocks(bundle)
    first = calculate_order_bundle(bundle)["data"]["result"]
    bundle["needs"]["data"]["items"][1]["quantity_tons"]["value"] = "49"
    bundle["selection"]["data"]["items"][1]["quantity_tons"] = "49"
    bundle["calculation_request"]["data"]["lines"][1]["quantity_tons"] = "49"
    for key in ("profile", "needs", "selection", "calculation_request"):
        bundle[key]["meta"]["input_revision"] = 2
    refresh_snapshot(bundle["needs"])
    for key in ("selection", "calculation_request"):
        bundle[key]["data"]["needs_ref"] = bundle["needs"]["data"]["snapshot"]
    refresh(bundle)
    second = calculate_order_bundle(bundle)["data"]["result"]
    assert first["calculation_id"] != second["calculation_id"]
    assert first["fulfillment"]["full_containers"] == 5
    assert second["fulfillment"]["full_containers"] == 4
    assert [row["discount_rate_percent"] for row in second["lines"]] == ["6", "3"]
    assert second["totals"]["goods_gross"] == "16556000.00"
    assert second["totals"]["known_services_gross"] == "4392000.00"
