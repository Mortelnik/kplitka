"""Service summaries for company profiles and protocol 2.0.0."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from kp_plugin.llm.protocol_v2 import (
	ProtocolV2Error,
	_issue,
	make_envelope,
	validate_envelope,
)


def delivery_questions(delivery):
    if delivery["status"] not in {"requires_confirmation", "unknown"}:
        return []
    return [{
        "id": "delivery-confirmation",
        "field_path": "/delivery",
        "question_ru": "Какие условия и стоимость доставки подтверждены?",
        "reason": delivery.get("reason") or "Стоимость доставки не подтверждена.",
        "blocking": True,
    }]


def profile_cases(profile_dir, skus):
    path = profile_dir / "cases.md"
    if not skus or not path.is_file():
        return []
    cases = []
    title = None
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if line.startswith(("## ", "### ")):
            title = (number, line.lstrip("# ").strip())
        elif title and line.startswith("SKU:"):
            linked_skus = {sku.strip() for sku in line.removeprefix("SKU:").split(",")}
            if matched := sorted(skus & linked_skus):
                locator, case_title = title
                cases.append({"title": case_title, "product_ids": matched, "source_ref": f"cases.md, строка {locator}"})
            title = None
    return cases


def profile_summary(summary, profile_dir, *, extra_sources=(), changes=(), assumptions=(), skus=()):
    """Expose the facts and unresolved conditions behind a profile draft."""
    sources = list(extra_sources)
    product_ids = set(skus)
    for row in summary.get("lines", ()):
        sku = row["sku"]
        product_ids.add(sku)
        refs = row.get("source_refs", ())
        if catalog_ref := row.get("product_source") or (refs[0] if refs else None):
            sources.append({"kind": "catalog", "product_id": sku, "source_ref": catalog_ref})
        # Pricing emits catalog, price, stock evidence, then the optional category VAT rule.
        for ref in refs[2 + len(row.get("stock_sources", ())):]:
            sources.append({"kind": "vat", "product_id": sku, "source_ref": ref})
        for kind, field in (("price", "price_source"), ("stock", "stock_sources")):
            refs = row.get(field, ())
            for ref in (refs,) if isinstance(refs, str) else refs:
                sources.append({"kind": kind, "product_id": sku, "source_ref": ref})
        for rule in row.get("eligible_discounts", ()):
            if row["discount_amount"] > 0 and rule["rate_percent"] > 0:
                sources.append({"kind": "discount", "product_id": sku, "source_ref": rule["source_ref"]})
    delivery = summary["delivery"]
    if ref := delivery.get("source_ref") or (delivery.get("tariff") or {}).get("source_ref"):
        sources.append({"kind": "tariff", "source_ref": ref})
    cases = profile_cases(profile_dir, product_ids)
    sources.extend({"kind": "case", "source_ref": case["source_ref"]} for case in cases)
    sources = list({json.dumps(item, ensure_ascii=False, sort_keys=True): item for item in sources}.values())
    if delivery["status"] != "confirmed":
        changes = [*changes, {"field_path": "/delivery", "status": "unconfirmed",
                              "reason": delivery.get("reason") or "Стоимость доставки не подтверждена."}]
    summary.update(sources=sources, case_refs=cases, assumptions=list(assumptions), request_changes=list(changes),
                   unknown_conditions=[question["field_path"] for question in summary["remaining_questions"]
                                       if question["blocking"]])


def build_summary_envelope(document_data_envelope: dict[str, Any], *, meta: dict[str, Any],
						   assumptions: tuple[str, ...] = (),
						   unresolved: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
	"""Copy the exact P2 body and provenance into a Summary envelope."""
	document = validate_envelope(document_data_envelope, expected_kind="document_data")
	if (document["meta"]["request_id"], document["meta"]["input_revision"]) != (
		meta.get("request_id"), meta.get("input_revision")
	):
		raise ProtocolV2Error("STALE_SNAPSHOT", "/meta", "DocumentData and Summary revisions differ", stage="document")

	data = document["data"]
	body = deepcopy(data["calculation"])
	source_refs: list[dict[str, str]] = []
	for rationale in data["rationale"]:
		source_refs.extend(rationale["source_refs"])
	for line in body["lines"]:
		source_refs.extend(line["source_refs"])
	for cost in body["costs"]:
		source_refs.extend(cost["source_refs"])
	source_refs = list({json.dumps(ref, sort_keys=True): ref for ref in source_refs}.values())
	if not source_refs:
		raise ProtocolV2Error("UNCONFIRMED_FACT", "/data/source_refs", "Summary requires at least one source", stage="document")

	issues = [deepcopy(issue) for issue in unresolved]
	for component in body["unknown_components"]:
		issues.append(_issue(
			"UNCONFIRMED_FACT",
			f"Стоимость компонента {component} не подтверждена.",
			path="/data/calculation/unknown_components",
			subject_ref=data["calculation_ref"],
			question="Требуется согласовать стоимость компонента.",
		))

	summary_data = {
		"document_data_ref": deepcopy(data["snapshot"]),
		"calculation_ref": deepcopy(data["calculation_ref"]),
		"calculation": body,
		"marking": data["marking"],
		"source_refs": source_refs,
		"assumptions": list(assumptions),
		"unresolved": issues,
		"review_state": "not_configured",
		"client_offer": False,
	}
	summary = make_envelope("summary", summary_data, meta)
	if summary["data"]["calculation"] != data["calculation"]:
		raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/calculation", "Summary changed the P2 calculation body", stage="document")
	return summary
