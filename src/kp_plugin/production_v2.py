"""Callable P3 protocol 2.0.0 API; no CLI, transport or P2 execution."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from kp_plugin.docgen.protocol_v2 import (
    build_document_data_envelope,
    publish_document_result,
)
from kp_plugin.docgen.summary import build_summary_envelope
from kp_plugin.llm.clarify import Clarification, apply_clarification_answer
from kp_plugin.llm.needs import LLMClientProtocol, NeedsExtractor
from kp_plugin.llm.p4_catalog import P4Catalog
from kp_plugin.llm.protocol_v2 import (
    ProtocolV2Error,
    _answer_source,
    _issue,
    _question_id,
    build_needs_envelope,
    component_error_envelope,
    protocol_schema,
    select_products_v2,
    snapshot_ref,
    validate_envelope,
)


@dataclass(frozen=True)
class ProtocolV2DocumentRun:
    document_data: dict[str, Any]
    summary: dict[str, Any]
    document_result: dict[str, Any]


def extract_needs_v2(raw_text: str, *, raw_text_ref: dict[str, str], meta: dict[str, Any],
                     client: LLMClientProtocol, answers: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    """Use legacy Needs/clarification policy and retain answer provenance/conflicts."""
    try:
        legacy_needs = NeedsExtractor(client).extract(raw_text)
        item_fields = {
            "product_name": "product_query",
            "quantity": "raw_quantity",
            "unit": "raw_unit",
            "constraints": "constraints",
        }
        top_fields = {
            "delivery_address": "delivery_address",
            "desired_deadline": "desired_deadline",
            "budget_limit": "budget_rub",
            "industry": "industry",
            "task": "task",
            "scale": "scale",
        }
        targets = {}
        if not legacy_needs.items:
            targets[_question_id(None, "product_query")] = ("product_name", None, "product_query")
        for position in range(1, len(legacy_needs.items) + 1):
            item_id = f"item-{position:04d}"
            for internal, wire in item_fields.items():
                targets[_question_id(item_id, wire)] = (internal, position, wire)
        for internal, wire in top_fields.items():
            targets[_question_id(None, wire)] = (internal, None, wire)

        answer_validator = Draft202012Validator(
            protocol_schema()["$defs"]["Answer"], format_checker=FormatChecker()
        )
        accepted_answers = []
        answer_links = {}
        conflicts = {}
        top_answers = {}
        for answer in answers:
            if list(answer_validator.iter_errors(answer)):
                raise ProtocolV2Error("INVALID_SCHEMA", "/data/answers", "Answer does not conform to protocol 2.0.0")
            target = targets.get(answer["question_id"])
            if target is None:
                raise ProtocolV2Error(
                    "STALE_SNAPSHOT", "/data/answers/question_id", "Answer refers to an unknown question",
                    stage="needs", status="blocked",
                )
            field_name, position, wire_field = target
            accepted_answers.append(deepcopy(answer))
            if field_name in top_fields:
                top_answers[(field_name, wire_field)] = answer
                continue

            update = apply_clarification_answer(
                legacy_needs,
                Clarification(field_name=field_name, position=position),
                {"value": answer["raw_text"]},
            )
            if update.status == "updated":
                legacy_needs = update.needs
                resolved_position = position if position is not None else (1 if legacy_needs.items else None)
                answer_links[(resolved_position, wire_field)] = answer
            elif update.status == "conflict":
                conflicts.setdefault((position, field_name), []).append(answer)
            elif update.status == "invalid":
                raise ProtocolV2Error("INVALID_SCHEMA", "/data/answers/raw_text", update.message, stage="needs")

        result = build_needs_envelope(
            legacy_needs,
            raw_text=raw_text,
            raw_text_ref=raw_text_ref,
            meta=meta,
            answers=tuple(accepted_answers),
            answer_links=answer_links,
            conflicts=conflicts,
        )
        for (internal_field, wire_field), answer in top_answers.items():
            answer_text = answer["raw_text"].strip()
            evidence = {
                "source_ref": _answer_source(answer),
                "origin": "answer",
                "quote": answer["raw_text"],
                "span": {"start": 0, "end": len(answer["raw_text"])},
            }
            current = result["data"][wire_field]
            if current["state"] == "known" and current["value"] != answer_text:
                result["data"][wire_field] = {
                    "state": "conflict", "value": None, "evidence": [*current["evidence"], evidence],
                }
                result["data"]["questions"].append({
                    "question_id": answer["question_id"],
                    "field_path": f"/data/{wire_field}",
                    "item_id": None,
                    "text": f"Уточните противоречивое значение поля {wire_field}.",
                    "reason_code": "CONFLICTING_FACT",
                })
                result["data"]["issues"].append(_issue(
                    "CONFLICTING_FACT", f"Получены противоречивые значения поля {wire_field}.",
                    path=f"/data/{wire_field}", question=f"Уточните противоречивое значение поля {wire_field}.",
                    source_refs=[_answer_source(answer)],
                ))
            elif internal_field == "budget_limit":
                try:
                    amount = Decimal(answer_text)
                    if not amount.is_finite() or amount < 0:
                        raise ValueError
                    value = format(amount.quantize(Decimal("0.01")), ".2f")
                except (ArithmeticError, ValueError) as exc:
                    raise ProtocolV2Error("INVALID_SCHEMA", "/data/answers/raw_text", "Budget answer is not a finite nonnegative amount") from exc
                result["data"][wire_field] = {"state": "known", "value": value, "evidence": [evidence]}
            else:
                result["data"][wire_field] = {"state": "known", "value": answer_text, "evidence": [evidence]}
            unsigned = {key: value for key, value in result["data"].items() if key != "snapshot"}
            result["data"]["snapshot"] = snapshot_ref("needs", unsigned)
        return validate_envelope(result, expected_kind="needs")
    except ProtocolV2Error as error:
        request_id = meta.get("request_id") if isinstance(meta, dict) else None
        revision = meta.get("input_revision") if isinstance(meta, dict) else None
        if not isinstance(request_id, str) or type(revision) is not int or revision < 1:
            raise
        return error.as_envelope(request_id=request_id, input_revision=revision, message_id=meta.get("message_id"))
    except (TypeError, ValueError, ArithmeticError) as error:
        return ProtocolV2Error("INVALID_SCHEMA", "", str(error), stage="needs").as_envelope(
            request_id=str(meta.get("request_id", "unknown-request")),
            input_revision=meta.get("input_revision", 1),
            message_id=meta.get("message_id"),
        )


def select_needs_v2(needs_envelope: dict[str, Any], profile_envelope: dict[str, Any],
                    p4_catalog: P4Catalog, *, meta: dict[str, Any],
                    product_ids: dict[int, str] | None = None) -> dict[str, Any]:
    """Reuse the existing exact P3 selector over a P4Catalog supplied by its owner."""
    return select_products_v2(
        needs_envelope,
        profile_envelope,
        p4_catalog,
        meta=meta,
        product_ids=product_ids,
    )


def document_v2(
    profile_envelope: dict[str, Any],
    needs_envelope: dict[str, Any],
    selection_envelope: dict[str, Any],
    calculation_request_envelope: dict[str, Any],
    calculation_result_envelope: dict[str, Any],
    *,
    output_root: str | Path,
    resource_root: str | Path,
    meta: dict[str, Any],
    case_ids: tuple[str, ...] = (),
    seller: dict[str, str] | None = None,
) -> ProtocolV2DocumentRun | dict[str, Any]:
    """Compose document objects from current snapshots and an opaque ready P2 body.

    P2 is never called here. Protocol errors are returned as a component_error
    envelope; absent P4 approval yields a blocked DocumentResult with no files.
    """
    try:
        profile = validate_envelope(profile_envelope, expected_kind="profile")
        if seller and seller.get("company") and seller["company"] != profile["data"]["seller"]["name"]:
            raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/seller/name",
                                  "Название продавца в Excel отличается от снимка Profile", stage="document")
        document_data = build_document_data_envelope(
            profile,
            needs_envelope,
            selection_envelope,
            calculation_request_envelope,
            calculation_result_envelope,
            meta=meta,
            case_ids=case_ids,
        )
        unresolved = list(calculation_result_envelope["data"]["issues"])
        if profile["data"]["dataset_approval_ref"] is None:
            from kp_plugin.llm.protocol_v2 import _issue

            unresolved.append(_issue(
                "DATASET_NOT_APPROVED",
                "P4 dataset approval reference is absent; publication is blocked.",
                path="/data/dataset_approval_ref",
                subject_ref=profile["data"]["snapshot"],
            ))
        summary = build_summary_envelope(
            document_data,
            meta=meta,
            unresolved=tuple(unresolved),
        )
        result = publish_document_result(
            profile,
            document_data,
            summary,
            calculation_result_envelope,
            output_root=output_root,
            resource_root=resource_root,
            meta=meta,
            seller=seller,
        )
        return ProtocolV2DocumentRun(document_data, summary, result)
    except ProtocolV2Error as error:
        request_id = meta.get("request_id") if isinstance(meta, dict) else None
        revision = meta.get("input_revision") if isinstance(meta, dict) else None
        if not isinstance(request_id, str) or type(revision) is not int or revision < 1:
            raise
        input_ref = None
        if isinstance(needs_envelope, dict):
            data = needs_envelope.get("data")
            if isinstance(data, dict):
                snapshot = data.get("snapshot")
                if isinstance(snapshot, dict):
                    input_ref = snapshot
        return component_error_envelope(
            error.stage,
            error.code,
            error.path,
            str(error),
            request_id=request_id,
            input_revision=revision,
            input_ref=input_ref,
        )