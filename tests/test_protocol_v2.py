from __future__ import annotations

import json
import re
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest
from docx import Document
from jsonschema import Draft202012Validator

from kp_plugin.docgen.protocol_v2 import (
    _publish_staging_directory,
    _render_document,
    build_document_data_envelope,
    publish_document_result,
)
from kp_plugin.docgen.summary import build_summary_envelope
from kp_plugin.llm.needs import FakeLLMClient, NeedsExtractor
from kp_plugin.llm.p4_catalog import P4Catalog
from kp_plugin.llm.protocol_v2 import (
    ProtocolV2Error,
    build_needs_envelope,
    customer_needs_from_envelope,
    make_envelope,
    new_meta,
    protocol_schema,
    select_products_v2,
    snapshot_ref,
    validate_envelope,
)
from kp_plugin.llm.selection import CatalogProduct, SelectionSource

ROOT = Path(__file__).resolve().parents[1]
RAW_TEXT_REF = {"source_id": "request-1", "version": "1", "locator": "messages/1"}


def extracted(text: str, payload: dict) -> object:
    return NeedsExtractor(FakeLLMClient(payload)).extract(text)


def needs_envelope(text: str, payload: dict) -> dict:
    return build_needs_envelope(
        extracted(text, payload),
        raw_text=text,
        raw_text_ref=RAW_TEXT_REF,
        meta=new_meta("request-1", 1),
    )


def test_packaged_schema_is_identical_to_contract_and_valid_draft_2020_12() -> None:
    contract = (ROOT / "docs/tasks/r1-integration-contract/INTEGRATION_CONTRACT.md").read_text(encoding="utf-8")
    section = contract.split("<!-- R1.2_PROTOCOL_START -->", 1)[1]
    embedded = json.loads(re.findall(r"```json\n(.*?)\n```", section, re.DOTALL)[0])
    assert protocol_schema() == embedded
    Draft202012Validator.check_schema(protocol_schema())


def test_envelope_rejects_unknown_fields_and_unsupported_version() -> None:
    text = "Нужна горбуша 500 кг."
    payload = {"items": [{"product_name": "горбуша", "quantity": "500", "unit": "кг"}]}
    envelope = needs_envelope(text, payload)

    extra = json.loads(json.dumps(envelope))
    extra["unexpected"] = True
    with pytest.raises(ProtocolV2Error) as invalid:
        validate_envelope(extra)
    assert invalid.value.code == "INVALID_SCHEMA"

    old_version = json.loads(json.dumps(envelope))
    old_version["meta"]["protocol_version"] = "1.0.0"
    with pytest.raises(ProtocolV2Error) as unsupported:
        validate_envelope(old_version)
    assert unsupported.value.code == "UNSUPPORTED_VERSION"


def test_needs_adapter_converts_verified_kg_once_and_preserves_exact_spans() -> None:
    text = "Нужна горбуша 500 кг."
    envelope = needs_envelope(
        text,
        {"items": [{"product_name": "горбуша", "quantity": "500", "unit": "кг"}]},
    )
    item = envelope["data"]["items"][0]

    assert item["raw_quantity"]["value"] == "500"
    assert item["raw_unit"]["value"] == "кг"
    assert item["quantity_tons"]["value"] == "0.5"
    for fact_name in ("product_query", "raw_quantity", "raw_unit", "quantity_tons"):
        for evidence in item[fact_name]["evidence"]:
            start, end = evidence["span"]["start"], evidence["span"]["end"]
            assert text[start:end] == evidence["quote"]

    restored = customer_needs_from_envelope(envelope)
    assert restored.items[0].quantity == 0.5
    assert restored.items[0].unit == "т"


def test_unconfirmed_hallucinated_product_does_not_become_a_known_fact() -> None:
    text = "Горбуша 2 кг."
    envelope = needs_envelope(
        text,
        {"items": [{"product_name": "Тунец", "quantity": "2", "unit": "кг"}]},
    )
    item = envelope["data"]["items"][0]

    assert item["product_query"] == {"state": "unknown", "value": None, "evidence": []}
    assert item["raw_quantity"]["state"] == "unknown"
    assert item["raw_unit"]["state"] == "unknown"
    assert item["quantity_tons"]["state"] == "unknown"


def test_unsupported_unit_does_not_produce_quantity_tons() -> None:
    text = "Горбуша 2 центнера."
    envelope = needs_envelope(
        text,
        {"items": [{"product_name": "горбуша", "quantity": "2", "unit": "центнера"}]},
    )
    item = envelope["data"]["items"][0]
    assert item["raw_quantity"]["state"] == "unknown"
    assert item["quantity_tons"]["state"] == "unknown"


def test_selection_adapter_reuses_exact_matcher_and_keeps_snapshot_refs() -> None:
    text = "Нужны 500 кг горбуши сезона 2025."
    meta = new_meta("request-1", 1)
    needs = build_needs_envelope(
        extracted(text, {"items": [{"product_name": "горбуша", "quantity": "500", "unit": "кг", "season": 2025}]}),
        raw_text=text,
        raw_text_ref=RAW_TEXT_REF,
        meta=meta,
    )
    source_ref = {"source_id": "catalog-P1", "version": "catalog-v1", "locator": "catalog.csv:line=2"}
    profile = make_envelope(
        "profile",
        {
            "business_contract_version": "kalitka.education.business/2026-12-07",
            "data_kind": "fictional_educational",
            "dataset_approval_ref": None,
            "seller": {"name": "Тест", "description": "Структурный тест", "contacts": []},
            "catalog": [{"product_id": "P1", "name": "Горбуша", "season": 2025,
                         "category": "seafood", "unit": "t", "status": "active",
                         "source_refs": [source_ref]}],
            "prices": [{"price_id": "price-P1", "product_id": "P1", "unit_price": "100.00",
                        "unit": "t", "currency": "RUB", "vat_basis": "included",
                        "vat_rate_percent": "22", "valid_from": "2026-01-01",
                        "valid_to": "2026-12-31", "source_refs": [source_ref]}],
            "stocks": [],
            "rules_ref": source_ref,
            "cases": [],
            "template": None,
        },
        meta,
    )
    selection_source = SelectionSource(**source_ref)
    product = CatalogProduct(
        product_id="P1", name="Горбуша", status="active", sources=(selection_source,),
        unit="т", stock_quantity=Decimal(5), stock_sources=(selection_source,),
        constraints_check="passed", constraint_sources=(selection_source,),
    )

    selection = select_products_v2(needs, profile, P4Catalog((product,), (), ()), meta=meta)

    item = selection["data"]["items"][0]
    assert item["state"] == "selected"
    assert item["selected_product_id"] == "P1"
    assert item["quantity_tons"] == "0.5"
    assert selection["data"]["needs_ref"] == needs["data"]["snapshot"]
    assert selection["data"]["profile_ref"] == profile["data"]["snapshot"]

    no_season_text = "Нужны 500 кг горбуши."
    no_season_needs = build_needs_envelope(
        extracted(no_season_text, {"items": [{"product_name": "горбуша", "quantity": "500", "unit": "кг"}]}),
        raw_text=no_season_text,
        raw_text_ref=RAW_TEXT_REF,
        meta=meta,
    )
    unresolved = select_products_v2(no_season_needs, profile, P4Catalog((product,), (), ()), meta=meta)
    assert unresolved["data"]["items"][0]["state"] == "needs_clarification"
    assert any(question["reason_code"] == "UNCONFIRMED_FACT" for question in unresolved["data"]["questions"])


def _contract_examples() -> dict[str, dict]:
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
        except ProtocolV2Error:
            continue
        examples[example["kind"]] = example
    return examples


def _refresh_snapshot(envelope: dict) -> None:
    data = envelope["data"]
    unsigned = {key: value for key, value in data.items() if key != "snapshot"}
    data["snapshot"] = snapshot_ref(envelope["kind"], unsigned)


def _ready_structural_bundle() -> dict[str, dict]:
    examples = deepcopy(_contract_examples())
    needs = examples["needs"]
    document = examples["document_data"]
    task = document["data"]["client_task"]
    raw_text = needs["data"]["raw_text"]
    task_start = len(raw_text) + 1
    needs["data"]["raw_text"] = raw_text + " " + task
    needs["data"]["task"] = {
        "state": "known",
        "value": task,
        "evidence": [{
            "source_ref": needs["data"]["raw_text_ref"],
            "origin": "request",
            "quote": task,
            "span": {"start": task_start, "end": task_start + len(task)},
        }],
    }
    _refresh_snapshot(needs)

    selection = examples["selection"]
    selection["data"]["needs_ref"] = needs["data"]["snapshot"]
    _refresh_snapshot(selection)

    request = examples["calculation_request"]
    request["data"]["needs_ref"] = needs["data"]["snapshot"]
    request["data"]["selection_ref"] = selection["data"]["snapshot"]
    _refresh_snapshot(request)

    result = examples["calculation_result"]
    result["data"]["request_ref"] = request["data"]["snapshot"]
    if result["data"]["result"] is not None:
        result["data"]["result"]["needs_ref"] = needs["data"]["snapshot"]
        result["data"]["result"]["selection_ref"] = selection["data"]["snapshot"]
    _refresh_snapshot(result)
    return examples


def test_document_data_and_summary_copy_p2_calculation_without_recalculation() -> None:
    bundle = _ready_structural_bundle()
    meta = bundle["needs"]["meta"]
    document_data = build_document_data_envelope(
        bundle["profile"], bundle["needs"], bundle["selection"],
        bundle["calculation_request"], bundle["calculation_result"], meta=meta,
    )
    summary = build_summary_envelope(document_data, meta=meta)

    p2_body = bundle["calculation_result"]["data"]["result"]
    assert document_data["data"]["calculation"] == p2_body
    assert summary["data"]["calculation"] == p2_body
    assert document_data["data"]["client_offer"] is False
    assert document_data["data"]["marking"] == summary["data"]["marking"]


def test_document_data_rejects_calculation_request_selection_mismatch() -> None:
    bundle = _ready_structural_bundle()
    meta = bundle["needs"]["meta"]
    request = bundle["calculation_request"]
    request["data"]["lines"][0]["quantity_tons"] = "74"
    _refresh_snapshot(request)
    result = bundle["calculation_result"]
    result["data"]["request_ref"] = request["data"]["snapshot"]
    _refresh_snapshot(result)

    with pytest.raises(ProtocolV2Error) as error:
        build_document_data_envelope(
            bundle["profile"], bundle["needs"], bundle["selection"], request, result, meta=meta,
        )
    assert error.value.code == "RESULT_INCONSISTENT"


def test_unapproved_or_missing_p4_resources_block_document_without_files(tmp_path: Path) -> None:
    bundle = _ready_structural_bundle()
    meta = bundle["needs"]["meta"]
    document_data = build_document_data_envelope(
        bundle["profile"], bundle["needs"], bundle["selection"],
        bundle["calculation_request"], bundle["calculation_result"], meta=meta,
    )
    summary = build_summary_envelope(document_data, meta=meta)
    output = tmp_path / "results"

    result = publish_document_result(
        bundle["profile"], document_data, summary, bundle["calculation_result"],
        output_root=output, resource_root=tmp_path, meta=meta,
    )

    assert result["data"]["status"] == "blocked"
    assert result["data"]["artifacts"] == []
    assert not output.exists()


def test_renderer_formats_only_supplied_document_and_p2_values(tmp_path: Path) -> None:
    bundle = _ready_structural_bundle()
    document_data = build_document_data_envelope(
        bundle["profile"], bundle["needs"], bundle["selection"],
        bundle["calculation_request"], bundle["calculation_result"], meta=bundle["needs"]["meta"],
    )
    template = tmp_path / "structural-template.docx"
    Document().save(template)
    target = tmp_path / "rendered.docx"

    _render_document(document_data["data"], template, target)

    rendered = Document(target)
    paragraphs = "\n".join(paragraph.text for paragraph in rendered.paragraphs)
    cell_text = "\n".join(cell.text for table in rendered.tables for row in table.rows for cell in row.cells)
    body = bundle["calculation_result"]["data"]["result"]
    assert document_data["data"]["marking"] in paragraphs
    assert body["expires_on"] in paragraphs
    assert body["totals"]["known_total_gross"] in paragraphs
    assert body["lines"][0]["gross_after_discount"] in cell_text
    assert body["lines"][0]["included_vat"] in cell_text


def test_atomic_directory_publish_moves_complete_staging_folder(tmp_path: Path) -> None:
    staging = tmp_path / ".pending-run"
    staging.mkdir()
    (staging / "offer.docx").write_bytes(b"docx")
    (staging / "summary.json").write_text("{}", encoding="utf-8")
    target = tmp_path / "run-1"

    published = _publish_staging_directory(staging, target)

    assert published == target
    assert not staging.exists()
    assert {path.name for path in target.iterdir()} == {"offer.docx", "summary.json"}


def test_failed_atomic_directory_publish_removes_only_current_staging(tmp_path: Path) -> None:
    staging = tmp_path / ".pending-run"
    staging.mkdir()
    (staging / "partial").write_text("temporary", encoding="utf-8")
    target = tmp_path / "run-1"
    target.mkdir()
    (target / "previous").write_text("preserve", encoding="utf-8")

    with pytest.raises(FileExistsError):
        _publish_staging_directory(staging, target)

    assert not staging.exists()
    assert (target / "previous").read_text(encoding="utf-8") == "preserve"