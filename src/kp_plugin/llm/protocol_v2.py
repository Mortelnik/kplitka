"""Strict P3 adapters for the locally specified 2.0.0 protocol."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from importlib.resources import files
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker

from kp_plugin.llm.clarify import (
    build_clarifications,
)
from kp_plugin.llm.needs import CustomerNeedItem, CustomerNeeds, EvidenceRef
from kp_plugin.llm.p4_catalog import P4Catalog
from kp_plugin.llm.selection import SelectionResult, SelectionStatus
from kp_plugin.llm.selection import select_products as select_legacy_products

PROTOCOL_VERSION = "2.0.0"
SCHEMA_RESOURCE = "protocol-2.0.0.schema.json"
EDUCATIONAL_MARKING = "УЧЕБНОЕ КП — ВЫМЫШЛЕННЫЕ ДАННЫЕ — НЕ ДЛЯ КЛИЕНТА"


class ProtocolV2Error(ValueError):
    def __init__(self, code: str, path: str, message: str, *, stage: str = "needs",
                 question: str | None = None, status: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.path = path
        self.stage = stage
        self.question = question
        self.status = status or ("needs_clarification" if question else "error")

    def as_envelope(self, *, request_id: str, input_revision: int,
                    message_id: str | None = None) -> dict[str, Any]:
        return component_error_envelope(
            self.stage,
            self.code,
            self.path,
            str(self),
            request_id=request_id,
            input_revision=input_revision,
            message_id=message_id,
            question=self.question,
            status=self.status,
        )


@lru_cache(maxsize=1)
def protocol_schema() -> dict[str, Any]:
    resource = files("kp_plugin").joinpath("schemas").joinpath(SCHEMA_RESOURCE)
    try:
        schema = json.loads(resource.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Protocol 2.0.0 schema resource is unavailable") from exc
    Draft202012Validator.check_schema(schema)
    return schema


def canonical_json_bytes(value: Any) -> bytes:
    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ProtocolV2Error("INVALID_SCHEMA", "", "Value is not canonical JSON") from exc
    return text.encode("utf-8")


def snapshot_ref(kind: str, data: dict[str, Any], *, version: str = PROTOCOL_VERSION) -> dict[str, str]:
    if "snapshot" in data:
        raise ValueError("snapshot_ref expects data without its snapshot field")
    digest = hashlib.sha256(canonical_json_bytes(data)).hexdigest()
    return {"id": f"{kind}-{digest[:20]}", "version": version, "sha256": f"sha256:{digest}"}


def snapshot_data(kind: str, data: dict[str, Any], *, version: str = PROTOCOL_VERSION) -> dict[str, Any]:
    body = deepcopy(data)
    body["snapshot"] = snapshot_ref(kind, body, version=version)
    return body


def new_meta(request_id: str, input_revision: int, *, message_id: str | None = None,
             created_at: str | None = None) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "message_id": message_id or str(uuid4()),
        "request_id": request_id,
        "input_revision": input_revision,
        "created_at": created_at or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


def _json_pointer(parts: Any) -> str:
    if not parts:
        return ""
    escaped = [str(part).replace("~", "~0").replace("/", "~1") for part in parts]
    return "/" + "/".join(escaped)


def _verify_data_snapshot(envelope: dict[str, Any]) -> None:
    data = envelope["data"]
    reference = data.get("snapshot")
    if reference is None:
        return
    unsigned = {key: value for key, value in data.items() if key != "snapshot"}
    digest = hashlib.sha256(canonical_json_bytes(unsigned)).hexdigest()
    if reference["sha256"] != f"sha256:{digest}":
        raise ProtocolV2Error(
            "RESULT_INCONSISTENT", "/data/snapshot/sha256", "Snapshot hash does not match data",
            stage=envelope["kind"] if envelope["kind"] in {"profile", "needs", "selection"} else "document",
        )


def validate_envelope(envelope: Any, *, expected_kind: str | None = None,
                      verify_snapshot: bool = True) -> dict[str, Any]:
    if (isinstance(envelope, dict) and isinstance(envelope.get("meta"), dict)
            and envelope["meta"].get("protocol_version") != PROTOCOL_VERSION):
        raise ProtocolV2Error(
            "UNSUPPORTED_VERSION", "/meta/protocol_version", "Unsupported protocol version"
        )
    validator = Draft202012Validator(protocol_schema(), format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(envelope), key=lambda error: tuple(map(str, error.absolute_path)))
    if errors:
        error = errors[0]
        path = _json_pointer(error.absolute_path)
        code = "UNSUPPORTED_VERSION" if path == "/meta/protocol_version" else "INVALID_SCHEMA"
        raise ProtocolV2Error(code, path, "Envelope does not conform to protocol 2.0.0")
    if expected_kind is not None and envelope["kind"] != expected_kind:
        raise ProtocolV2Error("INVALID_SCHEMA", "/kind", "Unexpected envelope kind")
    result = deepcopy(envelope)
    if verify_snapshot:
        _verify_data_snapshot(result)
    return result


def make_envelope(kind: str, data: dict[str, Any], meta: dict[str, Any], *,
                  include_snapshot: bool = True) -> dict[str, Any]:
    body = snapshot_data(kind, data) if include_snapshot else deepcopy(data)
    return validate_envelope({"kind": kind, "meta": deepcopy(meta), "data": body}, expected_kind=kind)


def _issue(code: str, message: str, *, path: str = "", subject_ref: dict[str, Any] | None = None,
           question: str | None = None, source_refs: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {
        "code": code,
        "subject_ref": deepcopy(subject_ref),
        "path": path,
        "message": message,
        "question": question,
        "source_refs": deepcopy(source_refs or []),
    }


def component_error_envelope(stage: str, code: str, path: str, message: str, *, request_id: str,
                             input_revision: int, input_ref: dict[str, str] | None = None,
                             question: str | None = None, status: str = "error", retryable: bool = False,
                             message_id: str | None = None) -> dict[str, Any]:
    issue = _issue(code, message, path=path, subject_ref=input_ref, question=question)
    return make_envelope(
        "component_error",
        {"stage": stage, "input_ref": input_ref, "status": status, "issues": [issue], "retryable": retryable},
        new_meta(request_id, input_revision, message_id=message_id),
        include_snapshot=False,
    )


def _quantity_text(value: Any) -> str:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount <= 0:
        raise ProtocolV2Error("UNCONFIRMED_FACT", "", "Quantity is not a positive finite Decimal")
    return format(amount, "f")


def _answer_source(answer: dict[str, Any]) -> dict[str, str]:
    return {
        "source_id": answer["answer_id"],
        "version": answer["source_version"],
        "locator": f"answers/{answer['answer_id']}",
    }


def _verified_evidence(reference: EvidenceRef | None, raw_text: str, raw_ref: dict[str, str],
                       answer: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if reference is None or not reference.verified or not reference.quote:
        return None
    if reference.char_range is not None:
        start, end = reference.char_range
        if 0 <= start < end <= len(raw_text) and raw_text[start:end] == reference.quote:
            return {
                "source_ref": deepcopy(raw_ref),
                "origin": "request",
                "quote": reference.quote,
                "span": {"start": start, "end": end},
            }
    if answer is not None:
        answer_text = answer["raw_text"]
        start = answer_text.find(reference.quote)
        if start >= 0:
            return {
                "source_ref": _answer_source(answer),
                "origin": "answer",
                "quote": reference.quote,
                "span": {"start": start, "end": start + len(reference.quote)},
            }
    return None


def _fact(value: Any, evidence: list[dict[str, Any]], *, value_kind: str) -> dict[str, Any]:
    if value is None or not evidence:
        return {"state": "unknown", "value": None, "evidence": []}
    if value_kind == "quantity":
        normalized = _quantity_text(value)
    elif value_kind == "money":
        amount = Decimal(str(value))
        cents = amount.quantize(Decimal("0.01"))
        if not amount.is_finite() or amount != cents or amount < 0:
            return {"state": "unknown", "value": None, "evidence": []}
        normalized = format(cents, ".2f")
    else:
        normalized = value
    return {"state": "known", "value": normalized, "evidence": evidence}


def _question_id(item_id: str | None, field_name: str) -> str:
    return f"q-{item_id or 'request'}-{field_name}"


def _literal_text_fact(value: Any, raw_text: str, source_ref: dict[str, str]) -> dict[str, Any]:
    if not isinstance(value, str) or not value.strip():
        return {"state": "unknown", "value": None, "evidence": []}
    match = re.search(re.escape(value.strip()), raw_text, re.IGNORECASE)
    if match is None:
        return {"state": "unknown", "value": None, "evidence": []}
    evidence = {
        "source_ref": deepcopy(source_ref),
        "origin": "request",
        "quote": raw_text[match.start():match.end()],
        "span": {"start": match.start(), "end": match.end()},
    }
    return {"state": "known", "value": value.strip(), "evidence": [evidence]}


def _season_fact(item: CustomerNeedItem, raw_text: str, raw_ref: dict[str, str]) -> dict[str, Any]:
    raw_season = item.model_payload.get("season")
    if type(raw_season) is not int or raw_season < 1:
        return {"state": "unknown", "value": None, "evidence": []}
    match = re.search(rf"\b(?:сезон(?:а|е)?|season)\s+({raw_season})\b", raw_text, re.IGNORECASE)
    if match is None:
        return {"state": "unknown", "value": None, "evidence": []}
    start, end = match.span(1)
    return {
        "state": "known",
        "value": raw_season,
        "evidence": [{
            "source_ref": deepcopy(raw_ref),
            "origin": "request",
            "quote": raw_text[start:end],
            "span": {"start": start, "end": end},
        }],
    }


_NEED_PATHS = {
    "product_name": "product_query",
    "quantity": "raw_quantity",
    "unit": "raw_unit",
    "delivery_address": "delivery_address",
    "desired_deadline": "desired_deadline",
    "budget_limit": "budget_rub",
    "constraints": "constraints",
}


_WIRE_TO_INTERNAL_FIELDS = {
    "product_query": "product_name",
    "raw_quantity": "quantity",
    "raw_unit": "unit",
    "delivery_address": "delivery_address",
    "desired_deadline": "desired_deadline",
    "budget_rub": "budget_limit",
}


def build_needs_envelope(needs: CustomerNeeds, *, raw_text: str, raw_text_ref: dict[str, str],
                         meta: dict[str, Any], answers: tuple[dict[str, Any], ...] = (),
                         answer_links: dict[tuple[int | None, str], dict[str, Any]] | None = None,
                         conflicts: dict[tuple[int | None, str], list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """Adapt extracted/clarified legacy needs without promoting unverified guesses."""
    if not isinstance(raw_text, str) or not raw_text:
        raise ProtocolV2Error("INVALID_SCHEMA", "/data/raw_text", "Raw request text is required")
    source_validator = Draft202012Validator(protocol_schema()["$defs"]["SourceRef"])
    if list(source_validator.iter_errors(raw_text_ref)):
        raise ProtocolV2Error("INVALID_SCHEMA", "/data/raw_text_ref", "Raw text source reference is invalid")
    answers_by_question = {answer["question_id"]: answer for answer in answers}
    answer_links = answer_links or {}
    conflicts = conflicts or {}
    global_constraints = needs.model_payload.get("constraints")
    if isinstance(global_constraints, str):
        global_constraints = [global_constraints]
    if not isinstance(global_constraints, (list, tuple)):
        global_constraints = []

    def evidence_for(reference: EvidenceRef | None, item_id: str | None, field_name: str,
                     position: int | None = None) -> list[dict[str, Any]]:
        answer = answer_links.get((position, field_name)) or answers_by_question.get(_question_id(item_id, field_name))
        evidence = _verified_evidence(reference, raw_text, raw_text_ref, answer)
        return [evidence] if evidence is not None else []

    def answer_evidence(answer: dict[str, Any]) -> dict[str, Any]:
        answer_text = answer["raw_text"]
        return {
            "source_ref": _answer_source(answer),
            "origin": "answer",
            "quote": answer_text,
            "span": {"start": 0, "end": len(answer_text)},
        }

    def conflict_fact(existing: dict[str, Any], conflicting_answers: list[dict[str, Any]]) -> dict[str, Any]:
        evidence = [*existing.get("evidence", []), *(answer_evidence(answer) for answer in conflicting_answers)]
        return {"state": "conflict", "value": None, "evidence": evidence}

    items = []
    item_ids: dict[int, str] = {}
    for index, item in enumerate(needs.items, 1):
        item_id = f"item-{index:04d}"
        item_ids[index] = item_id
        unknown = set(item.unknown_fields)
        product_ref = item.evidence.get("product_name")
        quantity_ref = item.evidence.get("quantity")
        unit_ref = item.evidence.get("unit")
        product_evidence = [] if "product_name" in unknown else evidence_for(product_ref, item_id, "product_query", index)
        quantity_evidence = [] if "quantity" in unknown else evidence_for(quantity_ref, item_id, "raw_quantity", index)
        unit_evidence = [] if "unit" in unknown else evidence_for(unit_ref, item_id, "raw_unit", index)
        product_fact = _fact(item.product_name, product_evidence, value_kind="text")
        raw_quantity = _fact(item.quantity, quantity_evidence, value_kind="quantity")
        raw_unit = _fact(item.unit, unit_evidence, value_kind="text")
        if (index, "product_name") in conflicts:
            product_fact = conflict_fact(product_fact, conflicts[(index, "product_name")])
        if (index, "quantity") in conflicts:
            raw_quantity = conflict_fact(raw_quantity, conflicts[(index, "quantity")])
        if (index, "unit") in conflicts:
            raw_unit = conflict_fact(raw_unit, conflicts[(index, "unit")])

        tons_fact = {"state": "unknown", "value": None, "evidence": []}
        if raw_quantity["state"] == "known" and raw_unit["state"] == "known":
            unit_key = raw_unit["value"].strip().casefold()
            if unit_key in {"кг", "kg", "килограмм", "килограмма", "килограммов"}:
                tons = Decimal(raw_quantity["value"]) / Decimal(1000)
            elif unit_key in {"т", "t", "тонна", "тонны", "тонн"}:
                tons = Decimal(raw_quantity["value"])
            else:
                tons = None
            if tons is not None and tons > 0:
                tons_fact = _fact(tons, [*quantity_evidence, *unit_evidence], value_kind="quantity")
        if (index, "quantity") in conflicts or (index, "unit") in conflicts:
            related_evidence = [*quantity_evidence, *unit_evidence]
            related_answers = conflicts.get((index, "quantity"), []) + conflicts.get((index, "unit"), [])
            tons_fact = conflict_fact({"evidence": related_evidence}, related_answers)

        constraints = []
        original_constraints = item.model_payload.get("constraints", item.constraints or [])
        if isinstance(original_constraints, str):
            original_constraints = [original_constraints]
        if not isinstance(original_constraints, (list, tuple)):
            original_constraints = []
        for constraint in original_constraints:
            value = str(constraint).strip()
            if not value:
                continue
            evidence_ref = item.evidence.get(f"constraint:{value}")
            evidence = evidence_for(evidence_ref, item_id, "constraints", index)
            fact = _fact(value, evidence, value_kind="text")
            if (index, "constraints") in conflicts:
                fact = conflict_fact(fact, conflicts[(index, "constraints")])
            constraints.append(fact)
        if "constraints" in unknown and not any(fact["state"] != "known" for fact in constraints):
            constraints.append({"state": "unknown", "value": None, "evidence": []})
        for constraint in global_constraints:
            value = str(constraint).strip()
            if not value or any(fact["state"] == "known" and fact["value"] == value for fact in constraints):
                continue
            reference = needs.evidence.get(f"constraint:{value}")
            evidence = _verified_evidence(reference, raw_text, raw_text_ref)
            constraints.append(_fact(value, [evidence] if evidence is not None else [], value_kind="text"))

        items.append({
            "item_id": item_id,
            "product_query": product_fact,
            "season": _season_fact(item, raw_text, raw_text_ref),
            "raw_quantity": raw_quantity,
            "raw_unit": raw_unit,
            "quantity_tons": tons_fact,
            "constraints": constraints,
        })

    conflict_questions: list[dict[str, Any]] = []
    conflict_field_to_wire = {
        "product_name": "product_query", "quantity": "raw_quantity", "unit": "raw_unit",
        "constraints": "constraints", "delivery_address": "delivery_address",
        "desired_deadline": "desired_deadline", "budget_limit": "budget_rub",
    }
    for position, internal_field in conflicts:
        wire_field = conflict_field_to_wire[internal_field]
        item_id = item_ids.get(position) if position is not None else None
        field_path = (f"/data/items/{position - 1}/{wire_field}" if position is not None
                      else f"/data/{wire_field}")
        conflict_questions.append({
            "question_id": _question_id(item_id, wire_field),
            "field_path": field_path,
            "item_id": item_id,
            "text": f"Уточните противоречивое значение поля {wire_field}.",
            "reason_code": "CONFLICTING_FACT",
        })

    def top_fact(internal_name: str, wire_name: str, value: Any, value_kind: str = "text") -> dict[str, Any]:
        if wire_name in needs.unknown_fields or value is None:
            return {"state": "unknown", "value": None, "evidence": []}
        ref = needs.evidence.get(internal_name)
        evidence = _verified_evidence(ref, raw_text, raw_text_ref)
        if wire_name == "budget_rub":
            evidence = None
            if ref is not None and ref.verified and ref.char_range is not None:
                start, end = ref.char_range
                suffix = re.match(r"\s*(руб(?:\.|ля|лей|лям|лями)?|₽)", raw_text[end:], re.IGNORECASE)
                if 0 <= start < end <= len(raw_text) and raw_text[start:end] == ref.quote and suffix:
                    evidence_end = end + suffix.end()
                    evidence = {
                        "source_ref": deepcopy(raw_text_ref),
                        "origin": "request",
                        "quote": raw_text[start:evidence_end],
                        "span": {"start": start, "end": evidence_end},
                    }
        return _fact(value, [evidence] if evidence is not None else [], value_kind=value_kind)

    global_payload = needs.model_payload
    global_fields = {
        "industry": _literal_text_fact(global_payload.get("industry"), raw_text, raw_text_ref),
        "task": _literal_text_fact(global_payload.get("task"), raw_text, raw_text_ref),
        "scale": _literal_text_fact(global_payload.get("scale"), raw_text, raw_text_ref),
        "budget_rub": top_fact("budget_limit", "budget_rub", needs.budget_limit, "money"),
        "delivery_address": top_fact("delivery_address", "delivery_address", needs.delivery_address),
        "desired_deadline": top_fact("desired_deadline", "desired_deadline", needs.desired_deadline),
    }

    questions = []
    for clarification in build_clarifications(needs):
        position = clarification.position
        item_id = item_ids.get(position) if position is not None else None
        wire_field = _NEED_PATHS[clarification.field_name]
        if position is None:
            field_path = f"/data/{wire_field}"
        elif clarification.field_name == "constraints":
            field_path = f"/data/items/{position - 1}/constraints"
        else:
            field_path = f"/data/items/{position - 1}/{wire_field}"
        questions.append({
            "question_id": _question_id(item_id, wire_field),
            "field_path": field_path,
            "item_id": item_id,
            "text": clarification.question,
            "reason_code": "UNCONFIRMED_FACT",
        })
    questions.extend(conflict_questions)

    issues = []
    for (position, internal_field), conflicting_answers in conflicts.items():
        wire_field = _NEED_PATHS[internal_field]
        item_index = position - 1 if position is not None else None
        path = (f"/data/items/{item_index}/{wire_field}" if item_index is not None else f"/data/{wire_field}")
        issues.append(_issue(
            "CONFLICTING_FACT",
            f"Получены противоречивые значения поля {wire_field}.",
            path=path,
            question=f"Уточните противоречивое значение поля {wire_field}.",
            source_refs=[_answer_source(answer) for answer in conflicting_answers],
        ))
    if not items and global_constraints:
        issues.extend(
            _issue("UNCONFIRMED_FACT", "Глобальное условие невозможно связать с конкретной позицией.",
                   path="", question="Уточните товары, к которым относится условие.", source_refs=[raw_text_ref])
            for constraint in global_constraints if str(constraint).strip()
        )
    data = {
        "raw_text": raw_text,
        "raw_text_ref": deepcopy(raw_text_ref),
        "answers": [deepcopy(answer) for answer in answers],
        **global_fields,
        "items": items,
        "questions": questions,
        "issues": issues,
    }
    return make_envelope("needs", data, meta)


def customer_needs_from_envelope(envelope: dict[str, Any]) -> CustomerNeeds:
    """Create a detached selection input using only known wire facts."""
    checked = validate_envelope(envelope, expected_kind="needs")
    items = []
    for wire_item in checked["data"]["items"]:
        item_unknown = []
        query = wire_item["product_query"]
        tons = wire_item["quantity_tons"]
        raw_unit = wire_item["raw_unit"]
        product_name = query["value"] if query["state"] == "known" else None
        quantity = Decimal(tons["value"]) if tons["state"] == "known" else None
        unit = "т" if quantity is not None else None
        for internal_name, fact in (("product_name", query), ("quantity", tons), ("unit", raw_unit)):
            if fact["state"] != "known":
                item_unknown.append(internal_name)
        evidence = {}
        for internal_name, fact in (("product_name", query), ("quantity", tons), ("unit", raw_unit)):
            if fact["state"] == "known" and fact["evidence"]:
                first = fact["evidence"][0]
                span = first["span"]
                evidence[internal_name] = EvidenceRef(
                    field_name=internal_name,
                    quote=first["quote"],
                    char_range=(span["start"], span["end"]) if span is not None else None,
                    verified=True,
                )
        constraints = [fact["value"] for fact in wire_item["constraints"] if fact["state"] == "known"]
        items.append(CustomerNeedItem(
            product_name=product_name,
            quantity=quantity,
            unit=unit,
            constraints=constraints,
            evidence=evidence,
            unknown_fields=item_unknown,
        ))
    data = checked["data"]
    needs = CustomerNeeds(
        items=items,
        delivery_address=data["delivery_address"]["value"] if data["delivery_address"]["state"] == "known" else None,
        desired_deadline=data["desired_deadline"]["value"] if data["desired_deadline"]["state"] == "known" else None,
        budget_limit=Decimal(data["budget_rub"]["value"]) if data["budget_rub"]["state"] == "known" else None,
        unknown_fields=[
            name for name in ("delivery_address", "desired_deadline", "budget_limit")
            if data[{"budget_limit": "budget_rub"}.get(name, name)]["state"] != "known"
        ],
    )
    return needs.validate_partial()


def _internal_question(item_id: str, field_path: str, text: str, code: str) -> dict[str, Any]:
    return {
        "question_id": f"q-{item_id}-selection",
        "field_path": field_path,
        "item_id": item_id,
        "text": text,
        "reason_code": code,
    }


def _require_same_request(*envelopes: dict[str, Any]) -> None:
    contexts = set()
    for envelope in envelopes:
        meta = envelope.get("meta")
        if (not isinstance(meta, dict) or not isinstance(meta.get("request_id"), str)
                or type(meta.get("input_revision")) is not int or meta["input_revision"] < 1):
            raise ProtocolV2Error("INVALID_SCHEMA", "/meta", "Request ID and positive input revision are required", stage="selection")
        contexts.add((meta["request_id"], meta["input_revision"]))
    if len(contexts) != 1:
        raise ProtocolV2Error("STALE_SNAPSHOT", "/meta", "Protocol envelopes have different request revisions", stage="selection")


def build_selection_envelope(needs_envelope: dict[str, Any], profile_envelope: dict[str, Any],
                             selection: SelectionResult, *, meta: dict[str, Any]) -> dict[str, Any]:
    """Adapt the existing deterministic selector result; never choose a candidate here."""
    needs = validate_envelope(needs_envelope, expected_kind="needs")
    profile = validate_envelope(profile_envelope, expected_kind="profile")
    _require_same_request(needs, profile, {"meta": meta})
    if len(selection.positions) != len(needs["data"]["items"]):
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/items", "Selection does not preserve every needs position", stage="selection")
    needs_ref = needs["data"]["snapshot"]
    profile_ref = profile["data"]["snapshot"]
    products = {product["product_id"]: product for product in profile["data"]["catalog"]}
    if len(products) != len(profile["data"]["catalog"]):
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/catalog", "Profile contains duplicate product IDs", stage="selection")
    selected_items = []
    questions = []
    for index, (position, need_item) in enumerate(zip(selection.positions, needs["data"]["items"], strict=True)):
        item_id = need_item["item_id"]
        if position.request_position != index + 1:
            raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/items/{index}", "Selection position order changed", stage="selection")
        quantity_fact = need_item["quantity_tons"]
        quantity_tons = quantity_fact["value"] if quantity_fact["state"] == "known" else None
        candidates = []
        for candidate in (*position.candidates, *position.excluded):
            sources = [source.model_dump() for source in candidate.sources]
            if not sources:
                raise ProtocolV2Error("UNCONFIRMED_FACT", f"/data/items/{index}/candidates", "Candidate has no source references", stage="selection")
            product = products.get(candidate.product_id)
            if product is None:
                raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/items/{index}/candidates", "Selection references a product outside the Profile", stage="selection")
            allowed_sources = {json.dumps(source, sort_keys=True) for source in product["source_refs"]}
            if any(json.dumps(source, sort_keys=True) not in allowed_sources for source in sources):
                raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/items/{index}/candidates", "Candidate source references do not belong to the Profile product", stage="selection")
            state = ("failed" if candidate.exclusion_reasons else
                     "unknown" if candidate.unknown_data or "catalog.constraints" in candidate.unknown_data else "passed")
            candidates.append({
                "product_id": candidate.product_id,
                "source_refs": sources,
                "rationale": "Сопоставление передано существующим селектором без автоматического изменения требований.",
                "constraint_state": state,
            })
        issues = []
        for field_name in ("product_query", "season", "raw_quantity", "raw_unit", "quantity_tons"):
            fact = need_item[field_name]
            if fact["state"] == "conflict":
                issues.append(_issue(
                    "CONFLICTING_FACT",
                    f"Противоречивые данные для поля {field_name}.",
                    path=f"/data/items/{index}/{field_name}",
                    subject_ref=needs_ref,
                ))
        for reason in position.exclusion_reasons:
            code = "PRODUCT_NOT_FOUND" if reason == "not_in_catalog" else "POLICY_UNRESOLVED"
            issues.append(_issue(code, "Позиция не может быть выбрана автоматически.",
                                 path=f"/data/items/{index}", subject_ref=needs_ref))
        for value in position.unknown_data:
            issues.append(_issue("UNCONFIRMED_FACT", f"Не подтверждено поле: {value}.",
                                 path=f"/data/items/{index}", subject_ref=needs_ref))
        if position.status == SelectionStatus.REJECTED:
            state = "rejected"
            selected_product_id = None
            quantity_value = None
        elif (position.status == SelectionStatus.CONFIRMED and len(position.candidates) == 1
              and quantity_tons is not None):
            product = products.get(position.candidates[0].product_id)
            season = need_item["season"]
            if season["state"] != "known":
                state = "needs_clarification"
                selected_product_id = None
                quantity_value = quantity_tons
                issue = _issue(
                    "UNCONFIRMED_FACT", "Сезон позиции не подтверждён.",
                    path=f"/data/items/{index}/season", subject_ref=needs_ref,
                    question="Уточните сезон товара.",
                )
                issues.append(issue)
                questions.append(_internal_question(
                    item_id, f"/data/items/{index}/season", issue["question"], "UNCONFIRMED_FACT"
                ))
            elif (product is None or product["season"] != season["value"]):
                state = "needs_clarification"
                selected_product_id = None
                quantity_value = quantity_tons
                issue = _issue("POLICY_UNRESOLVED", "Season requirement does not match the candidate Profile entry.",
                               path=f"/data/items/{index}/season", subject_ref=needs_ref,
                               question="Уточните сезон товара.")
                issues.append(issue)
                questions.append(_internal_question(
                    item_id, f"/data/items/{index}/season", issue["question"], "POLICY_UNRESOLVED"
                ))
            else:
                state = "selected"
                selected_product_id = position.candidates[0].product_id
                quantity_value = quantity_tons
        else:
            state = "needs_clarification"
            selected_product_id = None
            quantity_value = None
        selected_items.append({
            "item_id": item_id,
            "state": state,
            "selected_product_id": selected_product_id,
            "candidates": candidates,
            "quantity_tons": quantity_value,
            "issues": issues,
        })
        for text in position.questions:
            reason_code = (
                "CONFLICTING_FACT" if any(issue["code"] == "CONFLICTING_FACT" for issue in issues)
                else "AMBIGUOUS_PRODUCT" if len(position.candidates) > 1
                else "UNCONFIRMED_FACT"
            )
            questions.append(_internal_question(
                item_id, f"/data/items/{index}", text,
                reason_code,
            ))
    data = {
        "profile_ref": profile_ref,
        "needs_ref": needs_ref,
        "items": selected_items,
        "questions": questions,
        "issues": deepcopy(needs["data"]["issues"]),
    }
    return make_envelope("selection", data, meta)


def select_products_v2(needs_envelope: dict[str, Any], profile_envelope: dict[str, Any],
                       catalog: P4Catalog, *, meta: dict[str, Any],
                       product_ids: dict[int, str] | None = None) -> dict[str, Any]:
    """Use the existing exact matcher over a detached Needs and P4Catalog snapshot."""
    needs = validate_envelope(needs_envelope, expected_kind="needs")
    profile = validate_envelope(profile_envelope, expected_kind="profile")
    _require_same_request(needs, profile, {"meta": meta})
    profile_ids = {product["product_id"] for product in profile["data"]["catalog"]}
    catalog_ids = {product.product_id for product in catalog.products}
    if profile_ids != catalog_ids:
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/catalog", "P4Catalog and Profile identities differ", stage="selection")
    profile_products = {product["product_id"]: product for product in profile["data"]["catalog"]}
    for product in catalog.products:
        declared = profile_products[product.product_id]
        actual_sources = {json.dumps(source.model_dump(), sort_keys=True) for source in product.sources}
        declared_sources = {json.dumps(source, sort_keys=True) for source in declared["source_refs"]}
        unit_matches = (product.unit, declared["unit"]) in {("т", "t"), ("кг", "kg")}
        if (product.name != declared["name"] or not unit_matches
                or product.status != declared["status"] or actual_sources != declared_sources):
            raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/catalog", "P4Catalog values differ from Profile snapshot", stage="selection")
    internal_needs = customer_needs_from_envelope(needs)
    # P4 stock_quantity is already expressed in tons; catalog limits use the catalog unit.
    products_by_mass = tuple(
        product.model_copy(update={
            "unit": "т",
            "min_quantity": product.min_quantity / 1000 if product.min_quantity is not None else None,
            "max_quantity": product.max_quantity / 1000 if product.max_quantity is not None else None,
        }) if product.unit == "кг" else product
        for product in catalog.products
    )
    result = select_legacy_products(internal_needs, products_by_mass, product_ids=product_ids)
    return build_selection_envelope(needs, profile, result, meta=meta)