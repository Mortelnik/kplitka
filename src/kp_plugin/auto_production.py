"""Run an internal automotive draft using an Excel pilot profile and R2."""

import json
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from docx import Document
from pydantic import BaseModel, ConfigDict, Field

from kp_plugin.docgen.corporate import apply_corporate_style
from kp_plugin.docgen.seller import apply_seller
from kp_plugin.engine.calculation import calculate_offer
from kp_plugin.engine.catalog_units import profile_delivery
from kp_plugin.profile.auto_xlsx import load_auto_profile


class AutoLine(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    sku: str = Field(min_length=1)
    quantity: int = Field(gt=0)


class AutoInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_xlsx: Path
    as_of: date
    buyer: str = Field(min_length=1)
    destination: str | None = None
    lines: tuple[AutoLine, ...] = Field(min_length=1)


def rub(value):
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def render_auto(summary, path):
    doc = Document()
    apply_corporate_style(doc)
    doc.add_heading("Внутренний черновик КП", 0)
    doc.add_paragraph("INTERNAL_DRAFT. Учебные данные. Не для клиента.")
    doc.add_paragraph(f"Покупатель — {summary['buyer']}")
    doc.add_paragraph(f"Дата расчёта — {summary['as_of']}")
    table = doc.add_table(rows=1, cols=6)
    table.style = "Table Grid"
    for cell, label in zip(table.rows[0].cells, ("Автомобиль", "Шт.", "Цена за шт.", "Скидка", "НДС", "Итог"), strict=True):
        cell.text = label
    for line in summary["lines"]:
        values = (f"{line['sku']}\n{line['product']}", str(line["quantity"]), rub(line["unit_price"]),
                  rub(line["discount_amount"]), rub(line["tax"]), rub(line["total"]))
        for cell, text in zip(table.add_row().cells, values, strict=True):
            cell.text = text
    doc.add_paragraph(f"Товарный итог — {rub(summary['goods_total'])}")
    delivery = summary["delivery"]
    if summary["destination"]:
        doc.add_paragraph(f"Направление — {summary['destination']}")
    if delivery["amount"] is None:
        doc.add_paragraph(f"Доставка — {delivery['reason']}.")
    else:
        doc.add_paragraph(f"Доставка отдельно — {rub(delivery['amount'])}")
    doc.save(path)


def run_auto(request, output_dir, base_dir):
    ordered = Counter()
    for line in request.lines:
        ordered[line.sku] += line.quantity
    profile_path = (base_dir / request.profile_xlsx).resolve()
    profile = load_auto_profile(profile_path, request.as_of, set(ordered))
    rows = []
    for sku, quantity in ordered.items():
        if quantity > profile.available[sku]:
            raise ValueError(f"{sku}: заказано {quantity} шт., доступно {profile.available[sku]} шт. на дату расчёта")
        result = calculate_offer(sku, quantity, profile.catalog, profile.prices, profile.rules, quantity_unit="pcs")
        if isinstance(result, str):
            raise TypeError(result)
        rows.append({"sku": sku, **{key: value for key, value in result.items() if key != "delivery"}})
    delivery = profile_delivery(profile.rules["delivery_tariffs"], request.destination, request.as_of.isoformat(), sum(ordered.values()))
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"run-{uuid4().hex}"
    summary = {
        "ok": True, "gate_status": "INTERNAL_DRAFT", "client_offer": False, "profile_version": profile.version,
        "profile_file": profile_path.name, "seller": profile.seller, "buyer": request.buyer, "as_of": request.as_of.isoformat(),
        "destination": request.destination, "quantity_pcs": sum(ordered.values()), "lines": rows,
        "goods_total": sum((row["total"] for row in rows), Decimal("0.00")), "delivery": delivery,
        "document_path": str(target / "offer.docx"), "summary_path": str(target / "offer.json"),
    }
    # Publish both files together after verification in a private staging directory.
    with TemporaryDirectory(prefix=".auto-", dir=output_dir) as temporary:
        staging = Path(temporary) / "bundle"
        staging.mkdir()
        word = staging / "offer.docx"
        report = staging / "offer.json"
        render_auto(summary, word)
        apply_seller(word, profile.seller)
        serialized = json.dumps(summary, default=str, ensure_ascii=False, indent=2)
        report.write_text(serialized, encoding="utf-8")
        Document(word)
        if json.loads(report.read_text(encoding="utf-8")) != json.loads(serialized):
            raise ValueError("Не удалось сверить сохранённую JSON-сводку")
        staging.rename(target)
    return summary
