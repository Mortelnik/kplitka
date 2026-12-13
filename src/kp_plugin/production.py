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
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from functools import partial
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile

from docx import Document
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kp_plugin.docgen.gate import draft_budget_overrun, generate_readable_internal_draft
from kp_plugin.docgen.seller import apply_seller
from kp_plugin.engine.calculation import calculate_offer
from kp_plugin.llm.needs import NeedsExtractor
from kp_plugin.llm.p2_adapter import P2Settings
from kp_plugin.llm.p4_catalog import load_p4_catalog
from kp_plugin.orchestrator import Answer, run_flow
from kp_plugin.profile.counterparties import confirmed_first_deal
from kp_plugin.profile.loader import load_catalog, load_prices, load_rules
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
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")


def summarize_questions(flow):
    questions = []
    for question in flow.remaining_questions:
        prefix = f"/needs/positions/{question.position}" if question.position is not None else "/needs"
        questions.append({**asdict(question), "field_path": f"{prefix}/{question.field_name}",
                          "question_ru": question.question, "reason": "missing_data", "blocking": True})
    for problem in flow.assessment.problems:
        prefix = (f"/needs/positions/{problem.request_position}"
                  if problem.request_position is not None else "/needs")
        missing_fields = [item.field_path for item in problem.request.missing_data]
        for index, question in enumerate(problem.response.questions):
            field_path = missing_fields[index] if index < len(missing_fields) else prefix
            questions.append({"field_path": field_path, "question_ru": question,
                              "reason": problem.response.reason.value, "blocking": True})
    return [{"id": f"question-{index}", **question} for index, question in enumerate(questions, 1)]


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
        apply_seller(flow.document, seller)
        summary_path = flow.document.with_suffix(".json")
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
                "clarification_updates": [str(update) for update in flow.updates],
                "extracted_needs": str(flow.extracted),
                "selection_assessment": str(flow.assessment),
                "calculation_trace": str(flow.calculation),
            },
        }
        if seller:
            summary["seller"] = seller
        if counterparty:
            summary["counterparty"] = counterparty
        if (overrun := draft_budget_overrun(flow.decision, flow.raw_text)) is not None:
            summary["budget_overrun"] = overrun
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


def run_company_profile(profile_dir: Path, source: str, output_dir: Path):
    """Route supported request formats using the caller-selected profile directory."""
    if not profile_dir.is_dir():
        raise ValueError("Укажите папку профиля в --profile.")
    payload = json.loads(source)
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
        message = (f"Missing required input field: {error.args[0]}"
                   if isinstance(error, KeyError) else str(error))
        if args.profile is not None and isinstance(error, ValidationError):
            fields = ["/".join(map(str, item["loc"])) for item in error.errors()]
            message = "Проверьте поля запроса: " + ", ".join(field or "JSON" for field in fields)
        result = {"ok": False, "error_type": type(error).__name__, "error": message}
        if (args.profile is not None or args.seafood_order) and hasattr(error, "code") and hasattr(error, "path"):
            result.update(code=error.code, field_path=error.path)
        code = 2
    else:
        code = 0
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=_json_default, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
