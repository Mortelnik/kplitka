from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path

import pytest
from docx import Document

import kp_plugin.docgen.protocol_v2 as document_module
from kp_plugin.llm.needs import FakeLLMClient
from kp_plugin.llm.protocol_v2 import EDUCATIONAL_MARKING, new_meta, validate_envelope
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


def synthetic_document_bundle(root: Path) -> dict[str, dict]:
    """Synthetic approval reference is a test fixture, never a P4 approval."""
    bundle = ready_bundle()
    profile = bundle["profile"]
    template = root / profile["data"]["template"]["resource_path"]
    template.parent.mkdir(parents=True, exist_ok=True)
    Document().save(template)
    profile["data"]["template"]["sha256"] = "sha256:" + hashlib.sha256(template.read_bytes()).hexdigest()
    profile["data"]["dataset_approval_ref"] = {
        "source_id": "synthetic-test-only", "version": "test", "locator": "not-p4-approval",
    }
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


def run_synthetic_document(bundle: dict[str, dict], root: Path):
    return document_v2(
        bundle["profile"], bundle["needs"], bundle["selection"],
        bundle["calculation_request"], bundle["calculation_result"],
        output_root=root / "output", resource_root=root, meta=bundle["needs"]["meta"],
    )


def test_public_document_api_generates_complete_synthetic_bundle(tmp_path: Path) -> None:
    bundle = synthetic_document_bundle(tmp_path)
    run = run_synthetic_document(bundle, tmp_path)
    result = run.document_result["data"]
    assert result["status"] == "generated"
    assert result["client_offer"] is False
    assert result["delivery_state"] == "not_verified"
    assert result["delivery_evidence_ref"] is None
    assert {a["kind"] for a in result["artifacts"]} == {"docx", "summary_json"}
    assert len(result["artifacts"]) == 2
    calculation = bundle["calculation_result"]["data"]["result"]
    assert run.document_data["data"]["calculation"] == run.summary["data"]["calculation"] == calculation
    assert run.document_data["data"]["marking"] == run.summary["data"]["marking"] == EDUCATIONAL_MARKING
    assert run.document_data["data"]["client_offer"] is run.summary["data"]["client_offer"] is False
    output = tmp_path / "output"
    assert len(list(output.iterdir())) == 1
    assert not list(output.glob(".pending-*"))
    for artifact in result["artifacts"]:
        path = output / artifact["relative_path"]
        assert artifact["sha256"] == "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        if artifact["kind"] == "docx":
            document = Document(path)
            assert EDUCATIONAL_MARKING in "\n".join(p.text for p in document.paragraphs)
        else:
            assert json.loads(path.read_text(encoding="utf-8")) == run.summary
    assert {p.name for p in next(output.iterdir()).iterdir()} == {"offer.docx", "summary.json"}


@pytest.mark.parametrize("failure_point", ["mkdir", "mkdtemp", "write", "publish", "cleanup", "publish_cleanup"])
def test_public_document_api_reports_filesystem_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str,
) -> None:
    bundle = synthetic_document_bundle(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    previous = output / "previous-run"
    previous.mkdir()
    (previous / "keep.txt").write_text("preserve", encoding="utf-8")

    def fail(*args, **kwargs):
        raise PermissionError(13, "synthetic denial")

    if failure_point == "mkdir":
        original_mkdir = Path.mkdir

        def fail_output_mkdir(path, *args, **kwargs):
            if path == output:
                fail()
            return original_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", fail_output_mkdir)
    elif failure_point == "mkdtemp":
        monkeypatch.setattr(document_module.tempfile, "mkdtemp", fail)
    elif failure_point in {"write", "cleanup"}:
        monkeypatch.setattr(document_module, "_render_document", fail)
        if failure_point == "cleanup":
            monkeypatch.setattr(document_module.shutil, "rmtree", fail)
    elif failure_point == "publish":
        monkeypatch.setattr(document_module, "_publish_staging_directory", fail)
    else:
        monkeypatch.setattr(Path, "rename", fail)
        monkeypatch.setattr(document_module.shutil, "rmtree", fail)

    run = run_synthetic_document(bundle, tmp_path)
    result = run.document_result
    validate_envelope(result, expected_kind="document_result")
    assert result["data"]["status"] == "failed"
    assert result["data"]["artifacts"] == []
    assert (previous / "keep.txt").read_text(encoding="utf-8") == "preserve"
    pending = list(output.glob(".pending-*"))
    if failure_point in {"cleanup", "publish_cleanup"}:
        assert len(pending) == 1
        assert any("cleanup failed" in issue["message"] and pending[0].name in issue["message"]
                   for issue in result["data"]["issues"])
    else:
        assert not pending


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
