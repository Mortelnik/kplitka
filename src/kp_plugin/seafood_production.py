"""Run an internal seafood order directly from company profile files."""

import csv
import hashlib
import json
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from docx import Document
from docxtpl import DocxTemplate
from pydantic import BaseModel, ConfigDict, Field

from kp_plugin.auto_production import rub
from kp_plugin.docgen.corporate import russian_date
from kp_plugin.engine.catalog_units import unit_code
from kp_plugin.engine.order_calculation import calculate_order
from kp_plugin.engine.seafood_delivery import select_tariff
from kp_plugin.profile.loader import load_catalog, load_prices, load_rules
from kp_plugin.profile.seafood_xlsx import import_seafood
from kp_plugin.profile.seller import seller_from_workbook


class SeafoodLine(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    sku: str = Field(min_length=1)
    quantity_tons: Decimal = Field(gt=0)


class SeafoodInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_dir: Path
    as_of: date
    buyer: str = Field(min_length=1)
    buyer_details: tuple[str, ...] = ()
    destination: str = Field(min_length=1)
    deliver_by: date
    mixed_loading: bool = False
    remainder_pickup: bool = False
    stock_confirmation: str = Field(min_length=1)
    lines: tuple[SeafoodLine, ...] = Field(min_length=1)


def prepare_order(request, folder, *, imported=False):
    catalog_path, price_path, rules_path = (folder / name for name in ("catalog.csv", "price.csv", "rules.json"))
    catalog, prices, rules = load_catalog(catalog_path), load_prices(price_path), load_rules(rules_path)
    if rules.get("pricing", {}).get("currency") != "RUB" or rules.get("discounts", {}).get("rules") != []:
        raise ValueError("Этот вход требует профиль RUB с явно заданным отсутствием скидок")
    logistics = rules["seafood_logistics"]
    capacity = Decimal(logistics["container_capacity_tons"])
    if not capacity.is_finite() or capacity <= 0:
        raise ValueError("Некорректная вместимость контейнера")
    direction, tariff = select_tariff(logistics, request.destination, request.as_of)
    policy = {"capacity": capacity, "mixed_loading": request.mixed_loading,
              "remainder": "pickup" if request.remainder_pickup else None,
              "direction": direction, "tariff": tariff}
    sums = Counter()
    lines = []
    for index, line in enumerate(request.lines, 1):
        sums[line.sku] += line.quantity_tons
        lines.append({"item_id": f"item-{index}", "product_id": line.sku,
                      "quantity_tons": format(line.quantity_tons, "f")})
    data = {"catalog": [], "prices": [], "stocks": [], "cases": [], "rules_ref": "rules.json"}
    order_date = request.as_of.isoformat()
    stock_path = folder / "warehouse_stock.csv"
    imported_stocks = {}
    if imported:
        with stock_path.open(encoding="utf-8-sig", newline="") as stream:
            for stock in csv.DictReader(stream):
                if date.fromisoformat(stock["actual_date"]) <= request.as_of:
                    imported_stocks.setdefault(stock["product_id"], []).append(stock)
    for sku, quantity in sums.items():
        product, price = catalog[sku], prices[sku]
        unit = unit_code(product["unit"])
        price_unit = unit_code(price["unit"]) if price.get("unit_price") else "t"
        if price["currency"] != "RUB" or price["tax_included"].strip().casefold() not in ("да", "true", "1", "yes"):
            raise ValueError(f"{sku}: требуется действующая цена в RUB с включённым НДС")
        rate = format((Decimal(price["tax_rate"]) * 100).normalize(), "f")
        if rate not in ("10", "22"):
            raise ValueError(f"{sku}: ставка НДС товара не поддерживается")
        if not product.get("source_ref") or not price.get("source_ref"):
            raise ValueError(f"{sku}: заполните источники каталога и цены")
        data["catalog"].append({"product_id": sku, "name": product["name"], "unit": unit,
                                "season": None, "status": product["status"],
                                "category": "seafood" if rate == "22" else "other_goods",
                                "source_refs": [product["source_ref"]]})
        data["prices"].append({"product_id": sku, "price_id": sku, "unit": price_unit,
                               "unit_price": price.get("unit_price") or price["unit_price_rub_per_t"],
                               "vat_basis": "included", "vat_rate_percent": rate,
                               "valid_from": date.fromisoformat(price["valid_from"]).isoformat(),
                               "valid_to": date.fromisoformat(price["valid_to"]).isoformat(),
                               "source_refs": [price["source_ref"]]})
        if imported:
            stocks = imported_stocks.get(sku, [])
            if not stocks:
                raise ValueError(f"{sku}: нет складской записи на дату расчёта или ранее")
            for stock in stocks:
                data["stocks"].append({"product_id": sku, "stock_id": stock["line_id"],
                                       "on_hand_tons": stock["stock_tons"], "reserved_other_tons": "0",
                                       "saleability": "saleable", "expires_on": None,
                                       "checked_for_order_date": order_date,
                                       "review_record_ref": request.stock_confirmation,
                                       "source_refs": [stock["source_ref"], request.stock_confirmation]})
        else:
            # For legacy file profiles use only the operator-confirmed order volume.
            data["stocks"].append({"product_id": sku, "stock_id": sku, "on_hand_tons": str(quantity),
                                   "reserved_other_tons": "0", "saleability": "saleable", "expires_on": None,
                                   "checked_for_order_date": order_date, "review_record_ref": request.stock_confirmation,
                                   "source_refs": [request.stock_confirmation]})
    result = calculate_order(data, {"lines": lines, "order_date": order_date}, file_policy=policy)
    sources = [catalog_path, price_path, rules_path]
    if imported:
        sources.append(stock_path)
    result["profile_hashes"] = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    return result


def display_rub(value):
    return rub(Decimal(value)).replace(",00 ₽", " ₽")


def render_offer(summary, target):
    seller = summary["seller"]
    contacts = "   ·   ".join(seller[key] for key in ("phone", "email") if seller.get(key))
    signing = ", ".join(seller[key] for key in ("title", "signer") if seller.get(key)) if seller.get("signer") else ""
    lines = []
    for line in summary["lines"]:
        price_unit = {"kg": "кг", "t": "т"}[line["unit"]]
        lines.append({
            "name": line["product_name"], "quantity": line["quantity_tons"],
            "price": f"{display_rub(line['unit_price'])}/{price_unit}",
            "vat": display_rub(line["included_vat"]),
            "amount": display_rub(line["gross_after_discount"]),
        })
    delivery = summary["delivery"]
    shipping = "Доставка — стоимость требует уточнения."
    if delivery["amount"] is not None:
        tariff = delivery["tariff"]
        factor = f"{delivery['billing_units']} контейнера" if tariff["basis"] == "per_full_container" else "1 заявка"
        shipping = f"Доставка — {factor} × {display_rub(tariff['amount'])} = {display_rub(delivery['amount'])}"
    notes = [delivery["reason"]] if delivery["reason"] else []
    if summary["pickup_tons"] and Decimal(summary["pickup_tons"]) > 0:
        notes.append(f"Самовывоз согласован на остаток {summary['pickup_tons']} т.")
    payable = summary["payable_total"]
    document = DocxTemplate(Path(__file__).with_name("templates") / "seafood_offer.docx")
    document.render({
        "company": seller.get("company", ""), "contacts": contacts, "signing": signing,
        "buyer": summary["buyer"], "buyer_details": summary["buyer_details"],
        "date": russian_date(summary["as_of"]), "lines": lines, "weight": summary["total_quantity_tons"],
        "goods": f"Товарный итог — {display_rub(summary['goods_total'])}",
        "goods_vat": f"В том числе НДС по товарам — {display_rub(summary['goods_vat'])}",
        "delivery": shipping, "notes": notes,
        "payable": f"Итог с доставкой — {display_rub(payable)}" if payable is not None
                   else "Окончательная сумма к оплате требует уточнения.",
        "destination": summary["destination"], "deliver_by": russian_date(summary["deliver_by"]),
    }, autoescape=True)
    document.save(target)


def run_seafood(request, output_dir, base_dir):
    if request.deliver_by < request.as_of or not request.stock_confirmation.strip():
        raise ValueError("Проверьте срок доставки и подтверждение наличия")
    folder = (base_dir / request.profile_dir).resolve()
    book = folder / "profile.xlsx"
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"run-{uuid4().hex}"
    with TemporaryDirectory(prefix=".seafood-", dir=output_dir) as temporary:
        staging = Path(temporary) / "bundle"
        staging.mkdir()
        source = {}
        if book.is_file():
            if book.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("Размер профиля XLSX превышает 16 МБ")
            workbook = book.read_bytes()
            snapshot = staging / "profile"
            import_seafood(workbook, snapshot)
            calculation = prepare_order(request, snapshot, imported=True)
            seller = seller_from_workbook(workbook)
            source = {"profile_snapshot": str(target / "profile"),
                      "workbook_sha256": hashlib.sha256(workbook).hexdigest()}
        else:
            calculation = prepare_order(request, folder)
            seller = {}
        summary = {"ok": True, **calculation, **source, "gate_status": "INTERNAL_DRAFT", "client_offer": False,
                   "buyer": request.buyer, "buyer_details": list(request.buyer_details), "seller": seller,
                   "destination": request.destination, "deliver_by": request.deliver_by.isoformat(),
                   "as_of": request.as_of.isoformat(),
                   "document_path": str(target / "offer.docx"), "summary_path": str(target / "offer.json")}
        word = staging / "offer.docx"
        report = staging / "offer.json"
        render_offer(summary, word)
        report.write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        Document(word)
        if json.loads(report.read_text(encoding="utf-8")) != summary:
            raise ValueError("Не удалось сверить JSON-сводку")
        staging.rename(target)
    return summary
