from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path

from kp_plugin.llm.needs import FakeLLMClient
from kp_plugin.llm.protocol_v2 import new_meta, validate_envelope
from kp_plugin.production_v2 import document_v2, extract_needs_v2

ROOT = Path(__file__).resolve().parents[1]


def structural_examples() -> dict[str, dict]:
    contract = (ROOT / "docs/tasks/r1-integration-contract/INTEGRATION_CONTRACT.md").read_text(encoding="utf-8")
    section = contract.split("<!-- R1.2_PROTOCOL_START -->", 1)[1]
    blocks = re.findall(r"```json\n(.*?)\n```", section, re.DOTALL)[1:]
    examples = {}
    for block in blocks:
        example = json.loads(block)
        if example["kind"] in examples:
            continue
        try:
            validate_envelope(example)
        except ValueError:
            continue
        examples[example["kind"]] = example
    return examples


def refresh_snapshot(envelope: dict) -> None:
    from kp_plugin.llm.protocol_v2 import snapshot_ref

    unsigned = {key: value for key, value in envelope["data"].items() if key != "snapshot"}
    envelope["data"]["snapshot"] = snapshot_ref(envelope["kind"], unsigned)


def ready_bundle() -> dict[str, dict]:
    examples = deepcopy(structural_examples())
    needs = examples["needs"]
    text = needs["data"]["raw_text"]
    task = examples["document_data"]["data"]["client_task"]
    start = len(text) + 1
    needs["data"]["raw_text"] = text + " " + task
    needs["data"]["task"] = {
        "state": "known",
        "value": task,
        "evidence": [{
            "source_ref": needs["data"]["raw_text_ref"],
            "origin": "request",
            "quote": task,
            "span": {"start": start, "end": start + len(task)},
        }],
    }
    refresh_snapshot(needs)
    selection = examples["selection"]
    selection["data"]["needs_ref"] = needs["data"]["snapshot"]
    refresh_snapshot(selection)
    request = examples["calculation_request"]
    request["data"]["needs_ref"] = needs["data"]["snapshot"]
    request["data"]["selection_ref"] = selection["data"]["snapshot"]
    refresh_snapshot(request)
    result = examples["calculation_result"]
    result["data"]["request_ref"] = request["data"]["snapshot"]
    if result["data"]["result"] is not None:
        result["data"]["result"]["needs_ref"] = needs["data"]["snapshot"]
        result["data"]["result"]["selection_ref"] = selection["data"]["snapshot"]
    refresh_snapshot(result)
    return examples


def test_public_extract_needs_v2_keeps_unknown_fields_unknown() -> None:
    text = "Горбуша 2 кг."
    envelope = extract_needs_v2(
        text,
        raw_text_ref={"source_id": "request", "version": "1", "locator": "messages/1"},
        meta={
            "protocol_version": "2.0.0",
            "message_id": "needs-message",
            "request_id": "request-1",
            "input_revision": 1,
            "created_at": "2026-12-10T10:00:00+10:00",
        },
        client=FakeLLMClient({
            "items": [{"product_name": "Тунец", "quantity": "2", "unit": "кг"}],
        }),
    )

    item = envelope["data"]["items"][0]
    assert item["product_query"]["state"] == "unknown"
    assert item["raw_quantity"]["state"] == "unknown"
    assert item["raw_unit"]["state"] == "unknown"
    assert item["quantity_tons"]["state"] == "unknown"
    validate_envelope(envelope, expected_kind="needs")


def test_public_document_api_blocks_when_p4_approval_is_missing(tmp_path: Path) -> None:
    bundle = ready_bundle()
    meta = bundle["needs"]["meta"]
    output = tmp_path / "protocol-results"
    result = document_v2(
        bundle["profile"],
        bundle["needs"],
        bundle["selection"],
        bundle["calculation_request"],
        bundle["calculation_result"],
        output_root=output,
        resource_root=tmp_path,
        meta=meta,
    )

    assert result.document_result["data"]["status"] == "blocked"
    assert result.document_result["data"]["artifacts"] == []
    assert not output.exists()


def test_public_needs_api_applies_answers_and_preserves_answer_evidence() -> None:
    text = "Нужна горбуша."
    client = FakeLLMClient({"items": [{"product_name": "горбуша"}]})
    meta = new_meta("request-answers", 1, created_at="2026-12-10T10:00:00Z")
    answers = (
        {"answer_id": "a-quantity", "question_id": "q-item-0001-raw_quantity",
         "raw_text": "2", "responded_at": "2026-12-10T10:01:00Z", "source_version": "chat-1"},
        {"answer_id": "a-unit", "question_id": "q-item-0001-raw_unit",
         "raw_text": "кг", "responded_at": "2026-12-10T10:02:00Z", "source_version": "chat-2"},
    )

    needs = extract_needs_v2(
        text,
        raw_text_ref={"source_id": "request", "version": "1", "locator": "messages/1"},
        meta=meta,
        client=client,
        answers=answers,
    )

    item = needs["data"]["items"][0]
    assert item["raw_quantity"]["state"] == "known"
    assert item["raw_unit"]["state"] == "known"
    assert item["quantity_tons"]["value"] == "0.002"
    assert item["raw_quantity"]["evidence"][0]["origin"] == "answer"
    assert item["raw_unit"]["evidence"][0]["source_ref"]["source_id"] == "a-unit"
    assert needs["data"]["answers"] == list(answers)
    assert not needs["data"]["questions"]


def test_public_needs_api_keeps_contradictory_answer_as_conflict() -> None:
    text = "Нужна горбуша 2 кг."
    client = FakeLLMClient({"items": [{"product_name": "горбуша", "quantity": "2", "unit": "кг"}]})
    answer = {"answer_id": "a-conflict", "question_id": "q-item-0001-raw_quantity",
              "raw_text": "3", "responded_at": "2026-12-10T10:01:00Z", "source_version": "chat-2"}

    needs = extract_needs_v2(
        text,
        raw_text_ref={"source_id": "request", "version": "1", "locator": "messages/1"},
        meta=new_meta("request-conflict", 1, created_at="2026-12-10T10:00:00Z"),
        client=client,
        answers=(answer,),
    )

    quantity = needs["data"]["items"][0]["raw_quantity"]
    assert quantity["state"] == "conflict"
    assert quantity["value"] is None
    assert {evidence["quote"] for evidence in quantity["evidence"]} == {"2", "3"}
    assert any(question["reason_code"] == "CONFLICTING_FACT" for question in needs["data"]["questions"])