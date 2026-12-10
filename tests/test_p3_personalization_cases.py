from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest
from docx import Document
from test_production_v2 import (
    ready_bundle,
    refresh_snapshot,
    run_synthetic_document,
    synthetic_document_bundle,
)

from kp_plugin.docgen.protocol_v2 import build_document_data_envelope
from kp_plugin.llm.protocol_v2 import (
    EDUCATIONAL_MARKING,
    ProtocolV2Error,
    validate_envelope,
)


def with_cases(bundle: dict, cases: list[dict]) -> dict:
    profile = bundle["profile"]
    profile["data"]["cases"] = deepcopy(cases)
    refresh_snapshot(profile)
    selection = bundle["selection"]
    selection["data"]["profile_ref"] = profile["data"]["snapshot"]
    refresh_snapshot(selection)
    request = bundle["calculation_request"]
    request["data"]["profile_ref"] = profile["data"]["snapshot"]
    request["data"]["selection_ref"] = selection["data"]["snapshot"]
    refresh_snapshot(request)
    result = bundle["calculation_result"]
    result["data"]["request_ref"] = request["data"]["snapshot"]
    result["data"]["result"]["profile_ref"] = profile["data"]["snapshot"]
    result["data"]["result"]["selection_ref"] = selection["data"]["snapshot"]
    refresh_snapshot(result)
    return bundle


def example_case(task: str, case_id: str = "case-1", permission: str = "permitted") -> dict:
    return {"case_id": case_id, "title": "Учебный пример", "problem": task,
            "solution": "Учебное решение из профиля.", "use_permission": permission,
            "source_refs": [{"source_id": "case-test", "version": "1", "locator": "examples/1"}]}


def build(bundle: dict, *, case_ids: tuple[str, ...] = ()) -> dict:
    return build_document_data_envelope(
        bundle["profile"], bundle["needs"], bundle["selection"], bundle["calculation_request"],
        bundle["calculation_result"], meta=bundle["needs"]["meta"], case_ids=case_ids,
    )


def test_solution_uses_confirmed_task_and_catalog_facts_without_unknowns() -> None:
    bundle = ready_bundle()
    document = build(bundle)["data"]
    item = bundle["selection"]["data"]["items"][0]
    product = next(p for p in bundle["profile"]["data"]["catalog"]
                   if p["product_id"] == item["selected_product_id"])
    text = document["solution_text"]
    assert bundle["needs"]["data"]["task"]["value"] in text
    assert product["name"] in text and str(product["season"]) in text and item["quantity_tons"] in text
    assert bundle["needs"]["data"]["industry"]["state"] == "unknown"
    assert bundle["needs"]["data"]["delivery_address"]["state"] == "unknown"
    assert "отрасл" not in text.lower() and "адрес" not in text.lower()
    assert "доставка" not in text.lower() and "выгода" not in text.lower()
    assert document["calculation"] == bundle["calculation_result"]["data"]["result"]
    assert document["marking"] == EDUCATIONAL_MARKING and document["client_offer"] is False


def test_only_permitted_exact_task_cases_are_selected_deterministically() -> None:
    bundle = ready_bundle()
    task = bundle["needs"]["data"]["task"]["value"]
    cases = [example_case(task, "z"), example_case(task, "a"), example_case(task, "unknown", "unknown"),
             example_case(task + " другое", "unrelated")]
    with_cases(bundle, cases)
    first = build(bundle)
    assert first == build(bundle)
    assert first["data"]["case_ids"] == ["a", "z"]
    assert first["data"]["calculation"] == bundle["calculation_result"]["data"]["result"]
    with pytest.raises(ProtocolV2Error):
        build(bundle, case_ids=("unknown",))
    with pytest.raises(ProtocolV2Error):
        build(bundle, case_ids=("unrelated",))
    with_cases(bundle, list(reversed(cases)))
    assert build(bundle)["data"]["case_ids"] == ["a", "z"]


def test_absent_or_invalid_case_data_cannot_be_invented() -> None:
    bundle = ready_bundle()
    assert build(bundle)["data"]["case_ids"] == []
    task = bundle["needs"]["data"]["task"]["value"]
    for case in (example_case(task, permission="prohibited"),
                 {**example_case(task), "source_refs": []}):
        broken = with_cases(deepcopy(bundle), [case])
        with pytest.raises(ProtocolV2Error):
            validate_envelope(broken["profile"], expected_kind="profile")


def test_public_api_publishes_case_sources_and_unchanged_amounts(tmp_path: Path) -> None:
    bundle = synthetic_document_bundle(tmp_path)
    task = bundle["needs"]["data"]["task"]["value"]
    with_cases(bundle, [example_case(task), example_case(task, "no-permission", "unknown"),
                        example_case("Другая задача", "different")])
    run = run_synthetic_document(bundle, tmp_path)
    result = run.document_result["data"]
    assert result["status"] == "generated" and result["client_offer"] is False
    assert run.document_data["data"]["case_ids"] == ["case-1"]
    body = bundle["calculation_result"]["data"]["result"]
    assert run.document_data["data"]["calculation"] == run.summary["data"]["calculation"] == body
    assert run.summary["data"]["marking"] == EDUCATIONAL_MARKING
    assert run.summary["data"]["client_offer"] is False
    assert len(result["artifacts"]) == 2
    assert {a["kind"] for a in result["artifacts"]} == {"docx", "summary_json"}
    for artifact in result["artifacts"]:
        path = tmp_path / "output" / artifact["relative_path"]
        assert artifact["sha256"] == "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        if artifact["kind"] == "docx":
            doc = Document(path)
            text = "\n".join(p.text for p in doc.paragraphs)
            cells = "\n".join(c.text for t in doc.tables for row in t.rows for c in row.cells)
            assert all(value in text for value in (EDUCATIONAL_MARKING, "Учебный пример", task,
                                                    "Учебное решение из профиля.", "case-test", "examples/1"))
            assert "Другая задача" not in text
            for value in body["totals"].values():
                assert str(value) in text
            for line in body["lines"]:
                for key in ("unit_price", "gross_before_discount", "discount_amount", "gross_after_discount",
                            "included_vat", "net_after_discount"):
                    assert line[key] in cells
        else:
            assert json.loads(path.read_text(encoding="utf-8")) == run.summary
    assert not list((tmp_path / "output").glob(".pending-*"))
    second = run_synthetic_document(bundle, tmp_path)
    assert second.document_data == run.document_data and second.summary == run.summary
    docx_artifact = next(a for a in result["artifacts"] if a["kind"] == "docx")
    second_docx = next(a for a in second.document_result["data"]["artifacts"] if a["kind"] == "docx")
    first_doc = Document(tmp_path / "output" / docx_artifact["relative_path"])
    second_doc = Document(tmp_path / "output" / second_docx["relative_path"])
    assert [p.text for p in first_doc.paragraphs] == [p.text for p in second_doc.paragraphs]
    assert [[cell.text for row in table.rows for cell in row.cells] for table in first_doc.tables] == [
        [cell.text for row in table.rows for cell in row.cells] for table in second_doc.tables
    ]


def test_public_api_generates_without_cases(tmp_path: Path) -> None:
    bundle = synthetic_document_bundle(tmp_path)
    run = run_synthetic_document(bundle, tmp_path)
    assert run.document_result["data"]["status"] == "generated"
    assert run.document_data["data"]["case_ids"] == []
    docx = next(a for a in run.document_result["data"]["artifacts"] if a["kind"] == "docx")
    doc = Document(tmp_path / "output" / docx["relative_path"])
    assert "Примеры по задаче" not in "\n".join(p.text for p in doc.paragraphs)
