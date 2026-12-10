from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

from docx import Document
from test_p3_personalization_cases import with_cases
from test_production_v2 import (
    refresh_snapshot,
    run_synthetic_document,
    synthetic_document_bundle,
)

from kp_plugin.docgen.protocol_v2 import _render_document, build_document_data_envelope
from kp_plugin.llm.protocol_v2 import EDUCATIONAL_MARKING
from kp_plugin.production_v2 import document_v2


def test_render_uses_template_labels_and_unmodified_values(tmp_path: Path) -> None:
    bundle = synthetic_document_bundle(tmp_path)
    profile = bundle["profile"]
    template = tmp_path / profile["data"]["template"]["resource_path"]
    doc = Document(template)
    doc.add_paragraph("СИНТЕТИЧЕСКИЙ ШАБЛОН")
    doc.save(template)
    data = build_document_data_envelope(
        profile, bundle["needs"], bundle["selection"], bundle["calculation_request"],
        bundle["calculation_result"], meta=bundle["needs"]["meta"],
    )
    target = tmp_path / "example.docx"
    _render_document(data["data"], template, target)
    result = Document(target)
    paragraphs = "\n".join(p.text for p in result.paragraphs)
    cells = "\n".join(c.text for t in result.tables for row in t.rows for c in row.cells)
    body = bundle["calculation_result"]["data"]["result"]
    assert "СИНТЕТИЧЕСКИЙ ШАБЛОН" in paragraphs and EDUCATIONAL_MARKING in paragraphs
    assert "Итог по известным компонентам" in paragraphs and "требует согласования" in paragraphs
    assert "goods_gross" not in paragraphs and "VAT=" not in paragraphs
    for value in body["totals"].values():
        assert value in paragraphs
    for line in body["lines"]:
        for field in ("unit_price", "discount_amount", "gross_after_discount", "included_vat", "net_after_discount"):
            assert line[field] in cells
        assert f"скидка {line['discount_rate_percent']}%" in paragraphs
        assert f"НДС {line['vat_rate_percent']}%" in paragraphs
    assert data["data"]["calculation"] == body and data["data"]["client_offer"] is False


def test_public_rebuild_preserves_previous_and_rejects_stale_result(tmp_path: Path) -> None:
    first_bundle = synthetic_document_bundle(tmp_path)
    first = run_synthetic_document(first_bundle, tmp_path)
    assert first.document_result["data"]["status"] == "generated"
    output = tmp_path / "output"
    first_files = {a["kind"]: output / a["relative_path"] for a in first.document_result["data"]["artifacts"]}
    old_hashes = {kind: hashlib.sha256(path.read_bytes()).hexdigest() for kind, path in first_files.items()}

    second_bundle = deepcopy(first_bundle)
    second_bundle["profile"]["data"]["seller"]["name"] = "Другой синтетический продавец"
    with_cases(second_bundle, [])
    body = second_bundle["calculation_result"]["data"]["result"]
    body["calculation_id"] = "synthetic-rebuild-2"
    body["lines"][0]["unit_price"] = "123456.78"
    body["lines"][0]["gross_after_discount"] = "345678.90"
    body["totals"]["known_total_gross"] = "987654.32"
    refresh_snapshot(second_bundle["calculation_result"])
    second = run_synthetic_document(second_bundle, tmp_path)
    assert second.document_result["data"]["status"] == "generated"
    second_files = {a["kind"]: output / a["relative_path"] for a in second.document_result["data"]["artifacts"]}
    assert first_files["docx"].parent != second_files["docx"].parent
    assert {kind: hashlib.sha256(path.read_bytes()).hexdigest() for kind, path in first_files.items()} == old_hashes
    assert json.loads(second_files["summary_json"].read_text(encoding="utf-8"))["data"]["calculation"] == body
    doc = Document(second_files["docx"])
    paragraphs = "\n".join(p.text for p in doc.paragraphs)
    cells = "\n".join(c.text for table in doc.tables for row in table.rows for c in row.cells)
    assert body["totals"]["known_total_gross"] in paragraphs
    assert body["lines"][0]["unit_price"] in cells and body["lines"][0]["gross_after_discount"] in cells
    assert EDUCATIONAL_MARKING in paragraphs
    assert second.summary["data"]["client_offer"] is False

    stale = document_v2(second_bundle["profile"], second_bundle["needs"], second_bundle["selection"],
                        second_bundle["calculation_request"], first_bundle["calculation_result"],
                        output_root=output, resource_root=tmp_path, meta=second_bundle["needs"]["meta"])
    assert stale["kind"] == "component_error"
    assert any(issue["code"] == "STALE_SNAPSHOT" for issue in stale["data"]["issues"])
    assert {kind: hashlib.sha256(path.read_bytes()).hexdigest() for kind, path in first_files.items()} == old_hashes
    assert len(list(output.glob("run-*"))) == 2
