"""Run an internal seafood order directly from company profile files."""

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from docx import Document
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from pydantic_core import PydanticCustomError

from kp_plugin.docgen.profile_offer import render_profile_offer
from kp_plugin.docgen.summary import delivery_questions, profile_summary
from kp_plugin.engine.catalog_units import pricing_quantity, unit_code
from kp_plugin.engine.pricing import CalculationBlocked, Line, Order
from kp_plugin.production import calculate_profile_order, input_error_result
from kp_plugin.profile.seafood_order import load_seafood_pricing
from kp_plugin.profile.seafood_xlsx import import_seafood
from kp_plugin.profile.seller import seller_from_workbook


class SeafoodLine(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    sku: str = Field(min_length=1)
    category: str | None = None
    quantity: Decimal | None = Field(default=None, gt=0)
    unit: str | None = None
    quantity_tons: Decimal | None = Field(default=None, gt=0, validate_default=True)

    @field_validator("quantity_tons")
    @classmethod
    def check_quantity(cls, tons, info: ValidationInfo):
        quantity, unit = info.data.get("quantity"), info.data.get("unit")
        if tons is None and (quantity is None or unit is None):
            raise PydanticCustomError("seafood_quantity_missing", "Укажите количество в тоннах или количество и единицу (т/кг).")
        if tons is not None and quantity is None and unit is None:
            return tons
        if tons is None and unit_code(unit) in {"t", "kg"}:
            return None
        raise ValueError("Укажите quantity_tons или пару quantity и unit в т/кг.")


class StockConfirmation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    confirmed_by: str = Field(min_length=1, pattern=r"\S")
    confirmed_on: date
    source_ref: str = Field(min_length=1, pattern=r"\S")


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
    stock_confirmation: StockConfirmation
    requested_discount_percent: Decimal | None = Field(default=None, ge=0)
    budget_limit: Decimal | None = Field(default=None, gt=0)
    lines: tuple[SeafoodLine, ...] = Field(min_length=1)

    @field_validator("mixed_loading", "remainder_pickup", mode="before")
    @classmethod
    def normalize_boolean(cls, value):
        if isinstance(value, str):
            return {"да": True, "нет": False}.get(value.strip().casefold(), value)
        return value


def prepare_order(request, folder):
    try:
        profile = load_seafood_pricing(folder)
    except CalculationBlocked as error:
        if error.code != "PRODUCT_NOT_FOUND":
            raise
        # A dangling price/stock SKU blocks loading the profile itself.
        return {**input_error_result(error, profile_mode=True), "alternatives": [], "request_changes": []}
    lines = tuple(Line(item.sku, item.quantity_tons, "t") if item.quantity_tons is not None
                  else Line(item.sku, item.quantity, unit_code(item.unit)) for item in request.lines)
    order = Order(request.as_of, lines, request.destination, request.requested_discount_percent,
                  request.mixed_loading, request.remainder_pickup, request.stock_confirmation.model_dump(mode="json"))
    calculation = calculate_profile_order(profile, order, request)
    if isinstance(calculation, dict):
        return calculation
    rows = [{**row, "item_id": f"item-{index}", "product_id": row["sku"],
             "quantity_tons": format(pricing_quantity(row["quantity"], row["quantity_unit"], "t"), "f"),
             "gross_before_discount": row["base_amount"], "gross_after_discount": row["gross"],
             "included_vat": row["vat"], "net_after_discount": row["net"]}
            for index, row in enumerate(calculation.lines, 1)]
    source_files = ("catalog.csv", "price.csv", "rules.json", "warehouse_stock.csv")
    return {"lines": rows, **calculation.fulfillment, "goods_total": calculation.goods_total,
            "goods_vat": calculation.goods_vat, "known_total": calculation.known_total,
            "payable_total": calculation.payable_total, "delivery": calculation.delivery,
            "implementation_version": calculation.implementation_version, "expires_on": calculation.expires_on,
            "profile_hashes": {name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
                               for name in source_files if (folder / name).is_file()}}


def run_seafood(request, output_dir, base_dir):
    if request.deliver_by < request.as_of:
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
            calculation = prepare_order(request, snapshot)
            seller = seller_from_workbook(workbook)
            source = {"profile_snapshot": str(target / "profile"),
                      "workbook_sha256": hashlib.sha256(workbook).hexdigest()}
        else:
            calculation = prepare_order(request, folder)
            seller = {}
        if calculation.get("ok") is False:
            return calculation
        summary = {"ok": True, **calculation, **source, "gate_status": "INTERNAL_DRAFT", "client_offer": False,
                   "buyer": request.buyer, "buyer_details": list(request.buyer_details), "seller": seller,
                   "destination": request.destination, "deliver_by": request.deliver_by.isoformat(),
                   "remaining_questions": delivery_questions(calculation["delivery"]),
                   "as_of": request.as_of.isoformat(),
                   "document_path": str(target / "offer.docx"), "summary_path": str(target / "offer.json")}
        profile_summary(summary, folder)
        word = staging / "offer.docx"
        report = staging / "offer.json"
        render_profile_offer(summary, word, folder)
        serialized = json.dumps(summary, ensure_ascii=False, indent=2, default=str, allow_nan=False)
        summary = json.loads(serialized)
        report.write_text(serialized, encoding="utf-8")
        Document(word)
        if json.loads(report.read_text(encoding="utf-8")) != summary:
            raise ValueError("Не удалось сверить JSON-сводку")
        staging.rename(target)
    return summary
