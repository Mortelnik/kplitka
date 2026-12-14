"""Local JSON entry point: existing profile loaders -> run_flow -> real P2.

Structured input is supplied after clarification, not extracted by a real LLM.
No commercial attestation or input trust is manufactured by this boundary.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
import sys
import tempfile
from copy import deepcopy
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from enum import Enum
from functools import partial
from itertools import product
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile

from docx import Document
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kp_plugin.docgen.gate import draft_budget_overrun, generate_readable_internal_draft
from kp_plugin.docgen.profile_offer import render_profile_offer
from kp_plugin.docgen.seller import apply_seller
from kp_plugin.docgen.summary import delivery_questions, profile_summary
from kp_plugin.engine.calculation import calculate_offer
from kp_plugin.engine.catalog_units import decimal_value, pricing_quantity, unit_code
from kp_plugin.engine.pricing import (
    CalculationBlocked,
    calculate,
    check_stock,
    dated_price,
)
from kp_plugin.llm.needs import NeedsExtractor
from kp_plugin.llm.p2_adapter import P2Settings
from kp_plugin.llm.p4_catalog import load_p4_catalog
from kp_plugin.orchestrator import Answer, run_flow
from kp_plugin.profile.counterparties import confirmed_first_deal
from kp_plugin.profile.loader import load_catalog, load_prices, load_rules
from kp_plugin.profile.pilot_xlsx import read_pilot_sheets, table_records
from kp_plugin.profile.pricing_rules import workbook_rules
from kp_plugin.profile.seller import read_seller
from kp_plugin.profile.validator import validate_profile


class AnswerInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    field_name: str
    position: int | None = None
    value: object


class ProductionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    profile_dir: Path
    seller_xlsx: Path | None = None
    counterparty_id: str | None = Field(default=None, min_length=1)
    raw_text: str = Field(min_length=1)
    needs: dict
    as_of: date
    max_stock_age_days: int | None = Field(default=None, ge=0)
    settings: P2Settings = Field(default_factory=P2Settings)
    answers: tuple[AnswerInput, ...] = ()


@dataclass
class StructuredNeedsClient:
    """Manual structured input, still checked against raw_text by NeedsExtractor."""

    payload: dict

    def extract_needs(self, raw_text: str) -> dict:
        return deepcopy(self.payload)


def _hash(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _json_default(value):
    if isinstance(value, (Decimal, Path, date)):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, BaseModel):
        return value.model_dump()
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")


def summarize_questions(flow):
    questions = {}
    for question in flow.remaining_questions:
        prefix = f"/needs/positions/{question.position}" if question.position is not None else "/needs"
        path = f"{prefix}/{question.field_name}"
        questions[path] = {"field_path": path, "question_ru": question.question,
                           "reason": "missing_data", "blocking": True}
    for problem in flow.assessment.problems:
        prefix = (f"/needs/positions/{problem.request_position}"
                  if problem.request_position is not None else "/needs")
        missing = problem.request.missing_data
        for index, question in enumerate(problem.response.questions):
            field_path = prefix
            if index < len(missing):
                datum = missing[index]
                field_path = datum.field_path
                if problem.request_position is not None:
                    item_path = f"items[{problem.request_position - 1}]."
                    if field_path.startswith(item_path):
                        field_path = f"{prefix}/{field_path.removeprefix(item_path)}"
                if datum.label.startswith("Уточните поля позиции "):
                    # The bridge also emits a missing datum for each named field.
                    continue
                if datum.label.startswith(("Уточните ", "Укажите ")):
                    question = datum.label
                if datum.label.startswith("Уточните подтверждённое название или product_id"):
                    field_path = f"{prefix}/product_name"
                elif datum.label.startswith("Уточните product_id для позиции"):
                    field_path = f"{prefix}/product_identity"
            elif problem.request.cost and index < len(problem.request.cost.unknown_components):
                component = problem.request.cost.unknown_components[index]
                if component in {"delivery", "delivery_not_in_p2_total"}:
                    # The final delivery summary supplies this question when still unresolved.
                    continue
                field_path = f"/calculation/unknown_components/{component}"
            elif index < len(problem.request.conflicts):
                field_path = problem.request.conflicts[index].field_path
            questions.setdefault(field_path, {"field_path": field_path, "question_ru": question,
                                               "reason": problem.response.reason.value, "blocking": True})
    return [{"id": f"question-{index}", **question} for index, question in enumerate(questions.values(), 1)]


def profile_expiry(folder, rules, as_of):
    days = rules.get("offer_validity_days")
    workbook = folder / "profile.xlsx"
    if days is None and workbook.is_file():
        sheet = "Правила и поставка"
        try:
            rows, _ = read_pilot_sheets(workbook.read_bytes(), (sheet,))
        except ValueError as error:
            if str(error) != f"Не найден лист «{sheet}»":
                raise
        else:
            if any({"Условие", "Значение"} <= set(cells.values()) for _, cells in rows[sheet]):
                entries = [row for _, row in table_records(rows[sheet], "Условие")
                           if row["Условие"] == "Срок действия КП"]
                if len(entries) == 1:
                    validity = workbook_rules({"Срок действия КП": {"value": entries[0]["Значение"]}})
                    days = validity.get("offer_validity_days")
    return (as_of + timedelta(days=days)).isoformat() if type(days) is int and days > 0 else None


def summarize_needs(summary, flow, folder):
    sources = []
    changes = []
    for position in flow.selection.positions:
        for candidate in position.candidates:
            changes.extend(change.model_dump() for change in candidate.requirement_changes)
        if not position.candidates and position.exclusion_reasons:
            changes.append({"field_path": f"/needs/positions/{position.request_position}", "status": "unmet",
                            "reasons": list(position.exclusion_reasons)})
    sku = None
    if flow.calculation.successful_calculation:
        invocation = flow.calculation.invocation
        sku = invocation.product_id
        output = summary["calculation"]
        if output["discount_amount"] > 0:
            ref = output.get("discount_source")
            for index, rule in enumerate(invocation.rules["discounts"]["rules"]):
                if output.get("discount_rule", "").rsplit(" (", 1)[0] == rule["id"]:
                    ref = rule.get("source_ref") or f"rules.json#/discounts/rules/{index}"
                    break
            if ref:
                sources.append({"kind": "discount", "product_id": sku, "source_ref": ref})
        if summary["delivery"]["status"] == "confirmed":
            sources.extend({"kind": "tariff", "source_ref": ref.source_id, "locator": ref.locator}
                           for ref in invocation.settings.delivery_sources)
        with (folder / "price.csv").open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            for row in reader:
                if (row.get("product_id") or "").strip() == sku:
                    sources.append({"kind": "price", "product_id": sku,
                                    "source_ref": f"price.csv, строка {reader.line_num}"})
                    break
    if counterparty := summary.get("counterparty"):
        sources.append({"kind": "counterparty", "source_ref": counterparty["source_ref"]})
    for binding in flow.assessment.bindings:
        product = next((p for p in flow.assessment.profile.products if p.product_id == binding.product_id), None)
        if product is not None:
            sources.extend({"kind": "catalog", "product_id": binding.product_id,
                            "source_ref": ref.source_id, "locator": ref.locator}
                           for ref in product.sources)
            sources.extend({"kind": "stock", "product_id": binding.product_id, "source_ref": ref.locator}
                           for ref in product.stock_sources)
    summary["remaining_questions"].extend(delivery_questions(summary["delivery"]))
    goods = summary["calculation"]["total"] if sku else None
    shipping = summary["delivery"]["input_amount"] if summary["delivery"]["status"] == "confirmed" else None
    payable = Decimal(str(goods)) + Decimal(str(shipping)) if goods is not None and shipping is not None else None
    summary.update(goods_total=goods, known_total=goods if payable is None else payable, payable_total=payable)
    profile_summary(summary, folder, extra_sources=sources, changes=changes, skus=(sku,) if sku else (),
                    assumptions=("Потребности переданы в структурированном виде.",))


def render_needs_offer(flow, summary, request, folder, rules):
    settings = flow.calculation.invocation.settings if flow.calculation.invocation else request.settings
    view = {**summary, "as_of": request.as_of.isoformat(), "currency": settings.currency,
            "destination": flow.needs.delivery_address, "deliver_by": flow.needs.desired_deadline,
            "expires_on": profile_expiry(folder, rules, request.as_of)}
    if flow.calculation.successful_calculation:
        output = summary["calculation"]
        invocation = flow.calculation.invocation
        price = invocation.prices[invocation.product_id]
        price_unit = unit_code(price.get("unit") or invocation.catalog[invocation.product_id]["unit"])
        view.update(goods_vat=output["tax"],
                    lines=[{"sku": invocation.product_id, "product_name": output["product"],
                            "quantity": output.get("quantity", invocation.quantity_tons),
                            "quantity_unit": output.get("unit", "t"),
                            "unit_price": price.get("unit_price") or price.get("unit_price_rub_per_t"), "unit": price_unit,
                            "discount_amount": output["discount_amount"], "vat": output["tax"], "gross": output["total"]}])
    if summary["delivery"]["status"] == "confirmed":
        view["delivery"] = {**summary["delivery"], "amount": summary["delivery"]["input_amount"]}
    render_profile_offer(view, flow.document, folder, task=request.raw_text)


def run_production(request: ProductionInput, output_dir: Path, *, base_dir: Path, structured_questions: bool = False) -> dict:
    """Run the full flow, retaining profile validation failures as diagnostics.

    Paths in the request resolve against its JSON file, never the process cwd.
    Source confirmations must be explicitly supplied by an authorized caller;
    hashes identify artifacts and do not authenticate their business contents.
    """
    order_date = request.as_of.isoformat()
    if request.settings.as_of is not None and request.settings.as_of != order_date:
        raise ValueError("calculation_date_mismatch")
    folder = (base_dir / request.profile_dir).resolve()
    seller_path = (base_dir / request.seller_xlsx).resolve() if request.seller_xlsx else folder / "profile.xlsx"
    seller = read_seller(seller_path) if request.seller_xlsx or seller_path.is_file() else {}
    catalog_path, price_path = folder / "catalog.csv", folder / "price.csv"
    rules_path = folder / "rules.json"
    catalog = load_catalog(catalog_path)
    prices = load_prices(price_path)
    rules = load_rules(rules_path)
    errors = validate_profile(catalog, prices, rules)
    profile = load_p4_catalog(catalog_path, folder / "warehouse_stock.csv", as_of=request.as_of,
                              max_stock_age_days=request.max_stock_age_days)
    # Bind the actual executed source artifact, not a caller-supplied label.
    from kp_plugin.engine import calculation

    counterparty = None
    tenure = request.settings.client_tenure_years
    if request.counterparty_id is not None:
        if tenure != 0:
            raise ValueError("Стаж задаётся либо по таблице контрагентов, либо во входных настройках")
        first_deal, source = confirmed_first_deal(folder / "counterparties.csv", request.counterparty_id, request.as_of)
        years = request.as_of.year - first_deal.year
        years -= (request.as_of.month, request.as_of.day) < (first_deal.month, first_deal.day)
        tenure = Decimal(years)
        counterparty = {"id": request.counterparty_id, "first_deal_on": first_deal, "source_ref": source}

    settings = request.settings.model_copy(update={
        "client_tenure_years": tenure,
        "profile_id": request.settings.profile_id or folder.name,
        "profile_version": _hash(catalog_path),
        "price_snapshot_id": _hash(price_path),
        "p2_implementation": _hash(Path(calculation.__file__)),
        "currency": request.settings.currency or rules.get("pricing", {}).get("currency"),
        "as_of": order_date,
        # Failed mandatory validation must not reach P2, even with source claims.
        "input_sources": () if errors else request.settings.input_sources,
    })
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    # mkdtemp reserves a unique directory atomically. Keep staging on the same
    # filesystem as the destination; close every file before renaming on Windows.
    staging = Path(tempfile.mkdtemp(prefix=".pending-", dir=output_dir))
    unpublished = staging
    try:
        published = output_dir / ("run-" + staging.name.removeprefix(".pending-"))
        flow = run_flow(
            request.raw_text, extractor=NeedsExtractor(StructuredNeedsClient(request.needs)),
            profile=profile, settings=settings, catalog=catalog, prices=prices, rules=rules,
            calculate_offer=calculate_offer, output_path=staging / "offer.docx",
            answers=tuple(Answer(a.field_name, a.position, a.value) for a in request.answers),
            confirmed_sources=settings.input_sources, as_of=request.as_of,
            render_internal=partial(generate_readable_internal_draft, as_of=request.as_of, raw_text=request.raw_text),
        )
        summary_path = flow.document.with_suffix(".json")
        diagnostic_value = (lambda value: value) if structured_questions else str
        summary = {
            "ok": True,
            "document_path": str(published / flow.document.name),
            "summary_path": str(published / summary_path.name),
            "document_kind": "internal_diagnostic",
            "client_offer": False,
            "gate_status": flow.decision.status.value,
            "blockers": list(flow.decision.blockers),
            "warnings": list(flow.decision.warnings),
            "profile_errors": errors,
            "selection_statuses": [p.status.value for p in flow.selection.positions],
            "successful_calculation": flow.calculation.successful_calculation,
            "trusted_inputs": flow.calculation.trusted_inputs,
            "complete_delivery_cost": flow.calculation.complete_delivery_cost,
            "delivery": {
                "input_amount": settings.delivery_cost,
                "currency": settings.currency,
                "status": (
                    "confirmed" if flow.calculation.complete_delivery_cost
                    else "requires_confirmation" if settings.delivery_cost is not None
                    else "unknown"
                ),
                "included_in_goods_total": False,
            },
            "calculation": flow.calculation.raw_output,
            "calculation_diagnostics": list(flow.calculation.diagnostics),
            "remaining_questions": (summarize_questions(flow) if structured_questions
                                    else [asdict(q) for q in flow.remaining_questions]),
            "p2_implementation": settings.p2_implementation,
            "extraction_mode": "manual_structured_input",
            "diagnostics": {
                "raw_request": flow.raw_text,
                "initial_questions": [asdict(question) for question in flow.initial_questions],
                "clarification_updates": [diagnostic_value(update) for update in flow.updates],
                "extracted_needs": diagnostic_value(flow.extracted),
                "selection_assessment": diagnostic_value(flow.assessment),
                "calculation_trace": diagnostic_value(flow.calculation),
            },
        }
        if seller:
            summary["seller"] = seller
        if counterparty:
            summary["counterparty"] = counterparty
        if (overrun := draft_budget_overrun(flow.decision, flow.raw_text)) is not None:
            summary["budget_overrun"] = overrun
        if structured_questions:
            summarize_needs(summary, flow, folder)
            render_needs_offer(flow, summary, request, folder, rules)
        else:
            apply_seller(flow.document, seller)
        # No attestation is supplied: successful publication is not gate approval.
        with summary_path.open("x", encoding="utf-8") as stream:
            json.dump(summary, stream, ensure_ascii=False, indent=2, default=_json_default, allow_nan=False)
        try:
            Document(flow.document)  # Reopen the completed DOCX before publication.
            expected = json.loads(json.dumps(summary, default=_json_default, allow_nan=False))
            if json.loads(summary_path.read_text(encoding="utf-8")) != expected:
                raise ValueError("Written JSON summary failed verification")
        except Exception as error:
            # DOCX parsers have multiple exception types; none may publish a pair.
            raise ValueError(f"Result verification failed: {error}") from error
        if published.exists():
            raise FileExistsError(f"Result directory already exists: {published}")
        staging.rename(published)
        unpublished = None  # Never clean a staging name after relinquishing it.
        return summary
    finally:
        if unpublished is not None:
            # Verify the absolute deletion target before recursive cleanup on Windows.
            if unpublished.resolve().parent != output_dir or not unpublished.name.startswith(".pending-"):
                raise ValueError("Refusing cleanup outside the current output directory")
            shutil.rmtree(unpublished)


def _replacement_skus(profile, line, requested_line):
    catalog = profile["catalog"]
    category = requested_line.category or catalog.get(line.sku, {}).get("category")
    return sorted(sku for sku, product in catalog.items()
                  if sku != line.sku and product["status"] == "active"
                  and (not category or product.get("category") == category))


def _reduced_quantity(line, product, share, *, minimum):
    lower = decimal_value(product.get("min_qty") or 0, "минимальная партия")
    if lower > 0:
        lower = pricing_quantity(lower, product["unit"], line.unit)
    scaled = line.quantity * share
    if line.unit == "pcs":
        lower = max(Decimal(1), lower.to_integral_value(rounding=ROUND_CEILING))
        scaled = scaled.to_integral_value(rounding=ROUND_DOWN)
    else:
        # Keep a readable quantity, including when a small budget buys less than one kg.
        step = Decimal(1).scaleb(scaled.adjusted() - 2)
        scaled = scaled.quantize(step, rounding=ROUND_DOWN)
        lower = lower or step
    quantity = lower if minimum else max(lower, scaled)
    return replace(line, quantity=min(quantity, line.quantity))


def _budget_orders(profile, order, request, calculation):
    share = request.budget_limit / calculation.known_total
    for minimum in (False, True):
        reduced = tuple(_reduced_quantity(line, profile["catalog"][line.sku], share, minimum=minimum)
                        for line in order.lines)
        for i, line in enumerate(reduced):
            if line != order.lines[i]:
                yield replace(order, lines=order.lines[:i] + (line,) + order.lines[i + 1:])
        yield replace(order, lines=reduced)
    for i, line in enumerate(order.lines):
        for sku in _replacement_skus(profile, line, request.lines[i]):
            replacement = replace(line, sku=sku)
            yield replace(order, lines=order.lines[:i] + (replacement,) + order.lines[i + 1:])
            try:
                smaller = _reduced_quantity(replacement, profile["catalog"][sku], share, minimum=True)
            except (TypeError, ValueError):
                continue
            yield replace(order, lines=order.lines[:i] + (smaller,) + order.lines[i + 1:])


def _order_changes(original, candidate, request):
    changes = []

    def record(path, before, after):
        if before != after:
            changes.append({"field_path": path, "before": before, "after": after})

    record("/requested_discount_percent", original.requested_discount_percent, candidate.requested_discount_percent)
    for i, (before, after) in enumerate(zip(original.lines, candidate.lines, strict=True)):
        record(f"/lines/{i}/sku", before.sku, after.sku)
        if before.quantity == after.quantity:
            continue
        field = "quantity_tons" if getattr(request.lines[i], "quantity_tons", None) is not None else "quantity"
        cast = int if before.unit == "pcs" else str
        record(f"/lines/{i}/{field}", cast(before.quantity), cast(after.quantity))
    return changes


def _cheaper_substitutions(original, proposal, calculation, priced):
    """Compare gross prices per requested unit even when the proposed lot size changes."""
    old_rows = {row["sku"]: row for row in calculation.lines}
    new_rows = {row["sku"]: row for row in priced.lines}
    for before, after in zip(original.lines, proposal.lines, strict=True):
        if before.sku == after.sku:
            continue
        old, new = old_rows[before.sku], new_rows[after.sku]
        old_qty = pricing_quantity(old["quantity"], old["quantity_unit"], before.unit)
        new_qty = pricing_quantity(new["quantity"], new["quantity_unit"], before.unit)
        if new["gross"] * old_qty >= old["gross"] * new_qty:
            return False
    return True


def _available_skus(profile, order, i, request):
    line = order.lines[i]
    for sku in _replacement_skus(profile, line, request.lines[i]):
        item = profile["catalog"][sku]
        try:
            dated_price(profile["prices"], item, sku, order.as_of)
            quantity = pricing_quantity(line.quantity, line.unit, item["unit"])
            check_stock(profile, order, {sku: quantity})
        except ValueError:
            continue
        yield sku


def _proposal_orders(profile, order, request, error, calculation, price_order):
    if error.code == "DISCOUNT_EXCEEDED":
        try:
            automatic = price_order(profile, replace(order, requested_discount_percent=None))
        except CalculationBlocked:
            return
        limit = min(row["available_discount_percent"] for row in automatic.lines)
        yield replace(order, requested_discount_percent=limit)
    elif error.code == "PRODUCT_NOT_FOUND":
        missing = [i for i, line in enumerate(order.lines)
                   if profile["catalog"].get(line.sku, {}).get("status") != "active"]
        choices = [_available_skus(profile, order, i, request) for i in missing]
        for skus in product(*choices):
            lines = list(order.lines)
            for i, sku in zip(missing, skus, strict=True):
                lines[i] = replace(lines[i], sku=sku)
            yield replace(order, lines=tuple(lines))
    else:
        yield from _budget_orders(profile, order, request, calculation)


def _priced_proposals(profile, order, request, block, calculation, price_order):
    proposals = _proposal_orders(profile, order, request, block, calculation, price_order)
    best_order, best_price = order, calculation
    while True:
        start = best_order
        found = False
        seen = set()
        for proposal in proposals:
            if proposal == start:
                continue
            if calculation is not None:
                if proposal.lines in seen:
                    continue
                seen.add(proposal.lines)
            try:
                priced = price_order(profile, proposal)
            except CalculationBlocked:
                continue
            if calculation is not None and not _cheaper_substitutions(order, proposal, calculation, priced):
                continue
            if request.budget_limit is None or priced.known_total <= request.budget_limit:
                found = True
                yield proposal, priced
            elif calculation is not None and priced.known_total < best_price.known_total:
                best_order, best_price = proposal, priced
        if found or best_order == start or len(order.lines) == 1:
            return
        # A multi-line budget can require several edits before any whole order fits.
        proposals = _budget_orders(profile, best_order, request, best_price)


def calculate_profile_order(profile, order, request, *, price_order=calculate):
    """Return a calculation or an unpublished refusal with independently priced options."""
    calculation = None
    budget = request.budget_limit
    try:
        calculation = price_order(profile, order)
    except CalculationBlocked as error:
        if error.code not in {"PRODUCT_NOT_FOUND", "DISCOUNT_EXCEEDED"}:
            raise
        block = error
    else:
        # Pricing defines known_total as payable when confirmed, otherwise goods alone.
        if budget is None or calculation.known_total <= budget:
            return calculation
        block = CalculationBlocked("BUDGET_EXCEEDED", "/budget_limit", "Стоимость заказа превышает бюджет.")

    result = input_error_result(block, profile_mode=True)
    result.update(alternatives=[], request_changes=[], budget_limit=budget)
    if calculation is not None:
        result.update(known_total=calculation.known_total, payable_total=calculation.payable_total,
                      goods_total=calculation.goods_total, delivery=calculation.delivery)
        result["remaining_questions"].extend(delivery_questions(calculation.delivery))
    for proposal, priced in _priced_proposals(profile, order, request, block, calculation, price_order):
        changes = _order_changes(order, proposal, request)
        result["alternatives"].append({"lines": list(priced.lines), "goods_total": priced.goods_total,
                                       "goods_vat": priced.goods_vat, "known_total": priced.known_total,
                                       "payable_total": priced.payable_total, "delivery": priced.delivery,
                                       "remaining_questions": delivery_questions(priced.delivery),
                                       "request_changes": changes})
        if len(result["alternatives"]) == 3:
            break
    if result["alternatives"]:
        # The top-level changes describe the first option, never a mix of mutually exclusive choices.
        result["request_changes"] = result["alternatives"][0]["request_changes"]
        result["remaining_questions"][0]["question_ru"] = "Какой из рассчитанных вариантов вы согласуете?"
    else:
        result["error"] += " Среди проверенных изменений заказа нет варианта с подтверждёнными ценой и остатком в заданных пределах."
    return result


def run_company_profile(profile_dir: Path, source: str, output_dir: Path):
    """Route supported request formats using the caller-selected profile directory."""
    if not profile_dir.is_dir():
        raise ValueError("Укажите папку профиля в --profile.")
    payload = json.loads(source, parse_float=str)
    if not isinstance(payload, dict):
        raise TypeError("Запрос должен быть объектом JSON.")
    profile_dir = profile_dir.resolve()
    payload.pop("profile_dir", None)
    payload.pop("profile_xlsx", None)
    if "needs" in payload:
        payload["profile_dir"] = str(profile_dir)
        request = ProductionInput.model_validate_json(json.dumps(payload))
        return run_production(request, output_dir, base_dir=profile_dir, structured_questions=True)
    if "deliver_by" in payload or "stock_confirmation" in payload:
        from kp_plugin.seafood_production import SeafoodInput, run_seafood

        payload["profile_dir"] = str(profile_dir)
        return run_seafood(SeafoodInput.model_validate_json(json.dumps(payload)), output_dir, profile_dir)

    from kp_plugin.auto_production import AutoInput, run_auto

    workbook = profile_dir / "profile.xlsx"
    if not workbook.is_file():
        raise ValueError("Для этого формата запроса требуется profile.xlsx.")
    payload["profile_xlsx"] = str(workbook)
    return run_auto(AutoInput.model_validate_json(json.dumps(payload)), output_dir, profile_dir)


def input_error_result(error, *, profile_mode=False, seafood_order=False):
    message = (f"Missing required input field: {error.args[0]}"
               if isinstance(error, KeyError) else str(error))
    if profile_mode and isinstance(error, ValidationError):
        fields = ["/".join(map(str, item["loc"])) for item in error.errors()]
        message = "Проверьте поля запроса: " + ", ".join(field or "JSON" for field in fields)
    result = {"ok": False, "error_type": type(error).__name__, "error": message}
    if (profile_mode or seafood_order) and hasattr(error, "code") and hasattr(error, "path"):
        result.update(code=error.code, field_path=error.path)
    if profile_mode or seafood_order:
        if isinstance(error, ValidationError):
            errors = []
            for item in error.errors():
                path = "/" + "/".join(map(str, item["loc"]))
                question = "Проверьте значение поля."
                if item["type"] == "seafood_quantity_missing":
                    question = item["msg"]
                errors.append((path, "INVALID_INPUT", question))
        else:
            errors = [(result.get("field_path", "/"), result.get("code", "INPUT_ERROR"), message)]
        result["remaining_questions"] = [
            {"id": f"blocking-{index}", "field_path": field, "reason": reason, "question_ru": question,
             "blocking": True} for index, (field, reason, question) in enumerate(errors, 1)
        ]
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--profile", type=Path, help="Папка профиля компании")
    mode.add_argument("--protocol-v2", action="store_true", help="Run a prepared order bundle")
    mode.add_argument("--auto-xlsx", action="store_true", help="Calculate an order from an automotive pilot workbook")
    mode.add_argument("--seafood-order", action="store_true", help="Calculate a seafood order from a company profile")
    args = parser.parse_args(argv)
    if args.auto_xlsx or args.seafood_order:
        print("Этот флаг устарел. Для заявки из профиля используйте --profile.", file=sys.stderr)
    try:
        source = args.input.read_text(encoding="utf-8-sig")
        base = args.input.resolve().parent
        if args.profile is not None:
            result = run_company_profile(args.profile, source, args.output_dir)
        elif args.protocol_v2:
            from kp_plugin.order_production import run_order_bundle

            result = run_order_bundle(json.loads(source), args.output_dir, base)
        elif args.seafood_order:
            from kp_plugin.seafood_production import SeafoodInput, run_seafood

            result = run_seafood(SeafoodInput.model_validate_json(source), args.output_dir, base)
        elif args.auto_xlsx:
            from kp_plugin.auto_production import AutoInput, run_auto

            result = run_auto(AutoInput.model_validate_json(source), args.output_dir, base)
        else:
            request = ProductionInput.model_validate_json(source)
            result = run_production(request, args.output_dir, base_dir=base)
    except (OSError, ValueError, TypeError, ArithmeticError, KeyError, AttributeError, IndexError, csv.Error, BadZipFile, ET.ParseError) as error:
        result = input_error_result(error, profile_mode=args.profile is not None, seafood_order=args.seafood_order)
        code = 2
    else:
        code = 2 if result.get("ok") is False else 0
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=_json_default, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
