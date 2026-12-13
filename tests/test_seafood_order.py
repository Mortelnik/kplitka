import csv
import json

import pytest
from docx import Document

from kp_plugin.production import main


@pytest.fixture
def order_files(tmp_path):
    profile = tmp_path / "seafood"
    profile.mkdir()
    prices = (91250, 98500, 105750, 113000, 120250, 127500, 134750, 142000, 149250, 156500)
    skus = [f"SKU-{index}" for index in range(10)]
    for name, headers, rows in (
        ("catalog.csv", ("product_id", "name", "unit", "status", "source_ref"),
         [(sku, sku, "т", "active", "catalog") for sku in skus]),
        ("price.csv", ("product_id", "unit_price_rub_per_t", "tax_rate", "tax_included", "currency",
                       "valid_from", "valid_to", "source_ref"),
         [(sku, price, "0.10", "да", "RUB", "2026-12-01", "2026-12-31", "price")
          for sku, price in zip(skus, prices, strict=True)]),
    ):
        with (profile / name).open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(headers)
            writer.writerows(rows)

    tariff = {"direction": "Склад Москва", "basis": "per_full_container", "currency": "RUB",
              "amount": "900000", "source_ref": "confirmed tariff"}
    logistics = {"container_capacity_tons": "25", "tariffs": [tariff],
                 "destinations": [{"address": "Селятино", "direction": "Склад Москва"}]}
    request = {"profile_dir": "seafood", "as_of": "2026-12-13", "buyer": "Учебный покупатель",
               "deliver_by": "2026-12-18", "destination": "Селятино", "mixed_loading": True,
               "stock_confirmation": "Учебное подтверждение",
               "lines": [{"sku": sku, "quantity_tons": "5"} for sku in skus]}
    return profile, request, logistics, tariff


def execute(tmp_path, capsys, order_files):
    profile, request, logistics, _ = order_files
    rules = {"pricing": {"currency": "RUB"}, "discounts": {"rules": []}, "seafood_logistics": logistics}
    (profile / "rules.json").write_text(json.dumps(rules), encoding="utf-8")
    source = tmp_path / "request.json"
    source.write_text(json.dumps(request), encoding="utf-8")
    assert main(["--input", str(source), "--output-dir", str(tmp_path / "out"), "--seafood-order"]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(("basis", "vat", "delivery", "total"), [
    ("per_full_container", None, "1800000.00", None),
    ("per_full_container", "included", "1800000.00", "7993750.00"),
    ("per_full_container", "not_applicable", "1800000.00", "7993750.00"),
    ("per_full_container", "excluded", "1800000.00", "8389750.00"),
    ("per_order", "not_applicable", "900000.00", "7093750.00"),
])
def test_seafood_order_totals(tmp_path, capsys, order_files, basis, vat, delivery, total):
    order_files[-1].update(basis=basis, vat_basis=vat, vat_rate_percent="22" if vat in ("included", "excluded") else None)
    value = execute(tmp_path, capsys, order_files)
    assert len(value["lines"]) == 10
    assert value["goods_total"] == "6193750.00"
    assert value["total_quantity_tons"] == "50"
    assert value["full_containers"] == 2
    assert value["delivery"]["amount"] == delivery
    assert value["payable_total"] == total
    assert value["gate_status"] == "INTERNAL_DRAFT" and not value["client_offer"]
    from pathlib import Path

    assert json.loads(Path(value["summary_path"]).read_text(encoding="utf-8")) == value
    doc = Document(value["document_path"])
    assert len(doc.tables[0].rows) == 11
    if basis == "per_full_container":
        assert "Доставка — 2 контейнера × 900 000 ₽ = 1 800 000 ₽" in [p.text for p in doc.paragraphs]


@pytest.mark.parametrize("reason", ["missing", "ambiguous", "remainder", "pickup"])
def test_shipping_uncertainty(tmp_path, capsys, order_files, reason):
    _, request, logistics, tariff = order_files
    tariff["vat_basis"] = "not_applicable"
    if reason in ("remainder", "pickup"):
        request["lines"][0]["quantity_tons"] = "4"
        request["remainder_pickup"] = reason == "pickup"
    elif reason == "missing":
        logistics["tariffs"] = []
    else:
        logistics["tariffs"].append({**tariff})
    value = execute(tmp_path, capsys, order_files)
    if reason == "pickup":
        assert value["pickup_tons"] == "24"
        assert value["payable_total"] is not None
    else:
        assert value["payable_total"] is None
        assert value["pickup_tons"] is None
        assert value["delivery"]["status"] == "requires_confirmation"
    if reason in ("missing", "ambiguous"):
        assert value["delivery"]["amount"] is None
    if reason == "remainder":
        assert value["shipping_status"] == "requires_confirmation"
        assert value["remainder_tons"] == "24"
