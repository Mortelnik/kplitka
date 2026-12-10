"""P3 protocol 2.0.0 service summary; it is not part of the customer document."""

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
