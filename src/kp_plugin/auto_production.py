"""Run an internal automotive draft using an Excel pilot profile and R2."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from docx import Document
from pydantic import BaseModel, ConfigDict, Field

from kp_plugin.docgen.profile_offer import render_profile_offer
from kp_plugin.docgen.summary import delivery_questions, profile_summary
from kp_plugin.engine.pricing import CalculationBlocked, Line, Order, calculate
from kp_plugin.production import calculate_profile_order
from kp_plugin.profile.auto_xlsx import load_auto_profile


class AutoLine(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    sku: str = Field(min_length=1)
    category: str | None = None
    quantity: int = Field(gt=0)


class AutoInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_xlsx: Path
    as_of: date
    buyer: str = Field(min_length=1)
    destination: str | None = None
    requested_discount_percent: Decimal | None = Field(default=None, ge=0)
    budget_limit: Decimal | None = Field(default=None, gt=0)
    lines: tuple[AutoLine, ...] = Field(min_length=1)


def _price_auto(profile, order):
    # Keep one priced row per SKU, but report errors against the original request.
    grouped = {}
    first_index = {}
    for i, line in enumerate(order.lines):
        first_index.setdefault(line.sku, i)
        previous = grouped.get(line.sku)
        grouped[line.sku] = replace(line, quantity=line.quantity + previous.quantity) if previous else line
    try:
        return calculate(profile, replace(order, lines=tuple(grouped.values())))
    except CalculationBlocked as error:
        if error.code == "PRODUCT_NOT_FOUND":
            sku = tuple(grouped)[int(error.path.split("/")[2])]
            raise CalculationBlocked(error.code, f"/lines/{first_index[sku]}/sku", str(error)) from error
        raise


def run_auto(request, output_dir, base_dir):
    profile_path = (base_dir / request.profile_xlsx).resolve()
    profile = load_auto_profile(profile_path)
    order = Order(request.as_of, tuple(Line(line.sku, Decimal(line.quantity), "pcs") for line in request.lines),
                  request.destination, request.requested_discount_percent)
    calculation = calculate_profile_order(profile.pricing, order, request, price_order=_price_auto)
    if isinstance(calculation, dict):
        return calculation
    rows = [{**row, "quantity": int(row["quantity"]), "product": row["product_name"], "tax": row["vat"],
             "total": row["gross"], "product_source": row["source_refs"][0], "price_source": row["source_refs"][1],
             "discount_source": next((rule["source_ref"] for rule in row["eligible_discounts"]), None)}
            for row in calculation.lines]
    delivery = calculation.delivery
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"run-{uuid4().hex}"
    summary = {
        "ok": True, "gate_status": "INTERNAL_DRAFT", "client_offer": False, "profile_version": profile.version,
        "profile_file": profile_path.name, "seller": profile.seller, "buyer": request.buyer, "as_of": request.as_of.isoformat(),
        "destination": request.destination, "quantity_pcs": sum(line.quantity for line in request.lines), "lines": rows,
        "remaining_questions": delivery_questions(delivery),
        "goods_total": calculation.goods_total, "goods_vat": calculation.goods_vat, "delivery": delivery,
        "known_total": calculation.known_total, "payable_total": calculation.payable_total,
        "implementation_version": calculation.implementation_version, "expires_on": calculation.expires_on,
        "document_path": str(target / "offer.docx"), "summary_path": str(target / "offer.json"),
    }
    profile_summary(summary, profile_path.parent)
    # Publish both files together after verification in a private staging directory.
    with TemporaryDirectory(prefix=".auto-", dir=output_dir) as temporary:
        staging = Path(temporary) / "bundle"
        staging.mkdir()
        word = staging / "offer.docx"
        report = staging / "offer.json"
        render_profile_offer(summary, word, profile_path.parent)
        serialized = json.dumps(summary, default=str, ensure_ascii=False, indent=2)
        report.write_text(serialized, encoding="utf-8")
        Document(word)
        if json.loads(report.read_text(encoding="utf-8")) != json.loads(serialized):
            raise ValueError("Не удалось сверить сохранённую JSON-сводку")
        staging.rename(target)
    return summary
