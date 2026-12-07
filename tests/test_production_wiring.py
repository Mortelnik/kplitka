"""Real runtime execution, without commercial attestations or patched business rules."""

import csv
import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import pytest
from docx import Document

from kp_plugin import production
from kp_plugin.engine.calculation import calculate_offer
from kp_plugin.llm.p4_catalog import CATALOG_FIELDS, STOCK_FIELDS, load_p4_catalog

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "plugins/fish-kp/skills/generate-fish-kp/scripts/run_production.py"


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def payload(tmp_path):
    folder = tmp_path / "profile"
    folder.mkdir()
    # Explicit TEST ONLY inputs; no commercial attestation is issued for them.
    catalog = dict.fromkeys(sorted(CATALOG_FIELDS), "")
    catalog.update(product_id="P1", name="Учебный товар", unit="т", status="active",
                   source_ref="TEST ONLY catalog", is_fictional="да", container_capacity_tons="26")
    write_csv(folder / "catalog.csv", [catalog])
    stock = dict.fromkeys(sorted(STOCK_FIELDS), "")
    stock.update(line_id="S1", product_id="P1", batch="TEST", stock_tons="50",
                 status="active", source_ref="TEST ONLY stock", is_fictional="да", actual_date="2026-11-09")
    write_csv(folder / "warehouse_stock.csv", [stock])
    write_csv(folder / "price.csv", [{"product_id": "P1", "unit_price_rub_per_t": "100",
                                     "tax_rate": "0.1", "currency": "RUB", "source_ref": "TEST ONLY price",
                                     "valid_from": "2026-01-01", "valid_to": "2026-12-31"}])
    (folder / "rules.json").write_text(json.dumps({"pricing": {"currency": "RUB"},
                                                  "discounts": {"rules": []}}), encoding="utf-8")
    profile = load_p4_catalog(folder / "catalog.csv", folder / "warehouse_stock.csv",
                              as_of=production.date(2026, 11, 9))
    return {"profile_dir": str(folder), "raw_text": "Учебный товар 2.5 т",
            "needs": {"items": [{"product_name": "Учебный товар", "quantity": "2.5", "unit": "т"}]},
            "as_of": "2026-11-09", "settings": {"input_sources": [
                {**profile.products[0].sources[0].model_dump(), "confirmed": True}]}}


def run(payload, tmp_path):
    return production.run_production(production.ProductionInput.model_validate_json(json.dumps(payload)),
                                     tmp_path / "output", base_dir=tmp_path)


@pytest.mark.parametrize("settings_date", [None, "2026-11-09"])
def test_real_p2_executes_but_commercial_gate_stays_closed(payload, tmp_path, monkeypatch, settings_date):
    if settings_date is not None:
        payload["settings"]["as_of"] = settings_date
    assert production.calculate_offer is calculate_offer
    actual = production.run_flow
    calls = []

    def observed(*args, **kwargs):
        assert kwargs["calculate_offer"] is calculate_offer
        assert kwargs["settings"].as_of == payload["as_of"]
        flow = actual(*args, **kwargs)
        calls.append(flow)
        return flow

    monkeypatch.setattr(production, "run_flow", observed)
    before = deepcopy(payload)
    result = run(payload, tmp_path)
    assert len(calls) == 1 and calls[0].calculation.successful_calculation
    assert result["calculation"]["total"] == production.Decimal("275.00")
    assert result["gate_status"] == "INTERNAL_DRAFT"
    assert result["client_offer"] is False
    assert result["trusted_inputs"] is False and result["complete_delivery_cost"] is False
    assert result["blockers"] and not result["profile_errors"]
    assert "INTERNAL_DRAFT" in "\n".join(p.text for p in Document(result["document_path"]).paragraphs)
    assert payload == before
    saved = json.loads(Path(result["summary_path"]).read_text(encoding="utf-8"))
    assert saved["calculation"]["total"] == "275.00"
    assert saved["p2_implementation"].startswith("sha256:")


def test_conflicting_price_date_refuses_expired_price_before_execution(payload, tmp_path, monkeypatch):
    payload["settings"]["as_of"] = "2020-11-09"
    price_path = Path(payload["profile_dir"]) / "price.csv"
    with price_path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    rows[0].update(valid_from="2020-01-01", valid_to="2020-12-31")
    write_csv(price_path, rows)

    def forbidden(**kwargs):
        pytest.fail("A conflicting date must not execute P2")

    monkeypatch.setattr(production, "calculate_offer", forbidden)
    with pytest.raises(ValueError, match="calculation_date_mismatch"):
        run(payload, tmp_path)
    assert not (tmp_path / "output").exists()


def test_expired_price_refused_using_top_level_order_date(payload, tmp_path, monkeypatch):
    price_path = Path(payload["profile_dir"]) / "price.csv"
    with price_path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    rows[0].update(valid_from="2020-01-01", valid_to="2020-12-31")
    write_csv(price_path, rows)

    def forbidden(**kwargs):
        pytest.fail("An expired price must not execute P2")

    monkeypatch.setattr(production, "calculate_offer", forbidden)
    result = run(payload, tmp_path)
    assert result["calculation_diagnostics"] == ["price_not_valid_on_calculation_date"]
    assert result["calculation"] is None and not result["successful_calculation"]
    assert result["gate_status"] == "INTERNAL_DRAFT" and result["client_offer"] is False


@pytest.mark.parametrize("change", ["source", "quantity", "rules"])
def test_unconfirmed_or_invalid_inputs_refuse_p2(payload, tmp_path, monkeypatch, change):
    if change == "source":
        payload["settings"] = {}
    elif change == "quantity":
        payload["raw_text"] = "Учебный товар"
    else:
        folder = Path(payload["profile_dir"])
        (folder / "rules.json").write_text(json.dumps({"pricing": {"currency": "RUB"}, "discounts": {
            "rules": [{"id": "unknown", "type": "loyalty"}]}}), encoding="utf-8")

    def forbidden(**kwargs):
        pytest.fail("P2 must not execute with invalid or unconfirmed inputs")

    monkeypatch.setattr(production, "calculate_offer", forbidden)
    result = run(payload, tmp_path)
    assert result["calculation"] is None
    assert not result["successful_calculation"] and not result["client_offer"]
    assert result["gate_status"] == "INTERNAL_DRAFT"
    assert result["calculation_diagnostics"]
    if change == "rules":
        assert result["profile_errors"]


def invoke(source, output, cwd):
    return subprocess.run([sys.executable, str(SCRIPT), "--runtime-root", str(ROOT),
                           "--input", str(source), "--output-dir", str(output)], cwd=cwd,
                          env={**os.environ, "PYTHONUTF8": "1"},
                          capture_output=True, text=True, encoding="utf-8", check=False)


def test_skill_script_real_run_json_and_preserved_outputs(payload, tmp_path):
    payload["profile_dir"] = "profile"
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    first = invoke(source, tmp_path / "output", ROOT)
    assert first.returncode == 0, first.stderr
    payload = json.loads(first.stdout)
    assert payload["ok"] is True and payload["client_offer"] is False
    assert payload["calculation"]["total"] == "275.00"
    assert payload == json.loads(Path(payload["summary_path"]).read_text(encoding="utf-8"))
    assert Path(payload["document_path"]).is_absolute()
    before = Path(payload["document_path"]).read_bytes()
    second = invoke(source, tmp_path / "output", tmp_path)
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["document_path"] != payload["document_path"]
    assert Path(payload["document_path"]).read_bytes() == before


def test_fish_demo_validation_and_data_preserved(tmp_path):
    folder = ROOT / "profiles/examples/fish_demo"
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir() if p.is_file()}
    completed = invoke(ROOT / "docs/tasks/p3-production-wiring/fish-demo-input.json", tmp_path, tmp_path)
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["profile_errors"] and result["blockers"]
    assert result["calculation"] is None and result["successful_calculation"] is False
    assert result["document_kind"] == "internal_diagnostic"
    assert result["gate_status"] == "INTERNAL_DRAFT" and result["client_offer"] is False
    assert Path(result["document_path"]).is_file() and Path(result["summary_path"]).is_file()
    assert before == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir() if p.is_file()}


@pytest.mark.parametrize("text", ["{invalid", '{"unknown": true}'])
def test_skill_invalid_json_is_structured_failure(tmp_path, text):
    source = tmp_path / "bad.json"
    source.write_text(text, encoding="utf-8")
    result = invoke(source, tmp_path / "output", tmp_path)
    assert result.returncode == 2
    assert json.loads(result.stdout)["ok"] is False
    assert not (tmp_path / "output").exists()


def file_snapshot(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_committed_positive_demo_matches_existing_fixture_and_runs(payload, tmp_path):
    folder = ROOT / "docs/tasks/p3-production-wiring"
    source = folder / "positive-input.json"
    example = json.loads(source.read_text(encoding="utf-8"))
    existing_profile = Path(payload.pop("profile_dir"))
    committed_profile = folder / example.pop("profile_dir")
    # Exact data and explicit TEST ONLY source claims from the existing fixture.
    assert example == payload
    assert file_snapshot(committed_profile) == file_snapshot(existing_profile)
    before = file_snapshot(committed_profile)
    result = invoke(source, tmp_path / "output", tmp_path)
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["successful_calculation"] is True
    assert summary["calculation"]["total"] == "275.00"
    assert summary["gate_status"] == "INTERNAL_DRAFT" and summary["client_offer"] is False
    assert summary["trusted_inputs"] is False and summary["complete_delivery_cost"] is False
    assert summary["blockers"] and not summary["profile_errors"]
    assert Path(summary["document_path"]).is_file()
    assert summary == json.loads(Path(summary["summary_path"]).read_text(encoding="utf-8"))
    assert file_snapshot(committed_profile) == before


@pytest.mark.parametrize("filename,contents,error_type", [
    ("catalog.csv", "name\nУчебный товар\n", "KeyError"),
    ("price.csv", "unit_price_rub_per_t\n100\n", "ValueError"),
    ("warehouse_stock.csv", "product_id\nP1\n", "P4DataError"),
    ("rules.json", "[]", "AttributeError"),
])
def test_skill_invalid_profile_returns_json_without_touching_results(payload, tmp_path,
                                                                    filename, contents, error_type):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "output"
    valid = invoke(source, output, tmp_path)
    assert valid.returncode == 0, valid.stderr
    before = file_snapshot(output)
    (Path(payload["profile_dir"]) / filename).write_text(contents, encoding="utf-8")
    failed = invoke(source, output, tmp_path)
    assert failed.returncode == 2 and not failed.stderr
    error = json.loads(failed.stdout)
    assert error["ok"] is False and error["error_type"] == error_type
    assert error["error"]
    if error_type == "KeyError":
        assert "product_id" in error["error"]
    if filename == "price.csv":
        assert "product_id" in error["error"] and "строка 2" in error["error"]
    assert "document_path" not in error
    assert file_snapshot(output) == before


def test_skill_correct_clarification_answers_preserve_gate_and_results(payload, tmp_path):
    payload["raw_text"] = "Учебный товар"
    payload["needs"] = {"items": [{"product_name": "Учебный товар"}]}
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "output"
    pending = invoke(source, output, tmp_path)
    assert pending.returncode == 0, pending.stderr
    initial = json.loads(pending.stdout)
    assert initial["gate_status"] == "INTERNAL_DRAFT" and initial["client_offer"] is False
    assert not initial["successful_calculation"]
    assert {q["field_name"] for q in initial["remaining_questions"]} == {"quantity", "unit"}
    before = file_snapshot(output)
    payload["answers"] = [{"field_name": "quantity", "position": 1, "value": "2.5"},
                          {"field_name": "unit", "position": 1, "value": "т"}]
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    completed = invoke(source, output, tmp_path)
    assert completed.returncode == 0, completed.stderr
    summary = json.loads(completed.stdout)
    assert summary["remaining_questions"] == [] and summary["successful_calculation"] is True
    assert summary["calculation"]["total"] == "275.00"
    assert summary["gate_status"] == "INTERNAL_DRAFT" and summary["client_offer"] is False
    assert summary["blockers"] and summary["document_path"] != initial["document_path"]
    assert summary == json.loads(Path(summary["summary_path"]).read_text(encoding="utf-8"))
    assert "INTERNAL_DRAFT" in "\n".join(p.text for p in Document(summary["document_path"]).paragraphs)
    assert all(file_snapshot(output)[path] == data for path, data in before.items())


def test_skill_unknown_clarification_question_is_error_and_preserves_results(payload, tmp_path):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "output"
    valid = invoke(source, output, tmp_path)
    assert valid.returncode == 0, valid.stderr
    before = file_snapshot(output)
    payload["answers"] = [{"field_name": "unknown_question", "position": 1, "value": "2.5"}]
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    failed = invoke(source, output, tmp_path)
    assert failed.returncode == 2 and not failed.stderr
    error = json.loads(failed.stdout)
    assert error["ok"] is False and error["error_type"] == "ValueError"
    assert "pending clarification: unknown_question/1" in error["error"]
    assert "document_path" not in error and "calculation" not in error
    assert file_snapshot(output) == before


def assert_complete_runs(output, expected_count):
    assert not list(output.glob(".pending-*"))
    directories = list(output.glob("run-*"))
    assert len(directories) == expected_count
    for folder in directories:
        assert {p.name for p in folder.iterdir()} == {"offer.docx", "offer.json"}
        summary = json.loads((folder / "offer.json").read_text(encoding="utf-8"))
        assert Path(summary["document_path"]) == folder / "offer.docx"
        assert Path(summary["summary_path"]) == folder / "offer.json"
        assert Path(summary["document_path"]).is_absolute()
        assert summary["gate_status"] == "INTERNAL_DRAFT" and summary["client_offer"] is False
        assert "INTERNAL_DRAFT" in "\n".join(p.text for p in Document(folder / "offer.docx").paragraphs)


@pytest.mark.parametrize("failure", ["json_open", "json_write", "verify", "rename"])
def test_failed_publication_cleans_only_current_staging(payload, tmp_path, monkeypatch, capsys, failure):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "output"
    previous = invoke(source, output, tmp_path)
    assert previous.returncode == 0, previous.stderr
    # A pre-existing JSON without a DOCX must also remain untouched.
    (output / "offer.json").write_text('{"previous": true}', encoding="utf-8")
    before = file_snapshot(output)
    observed = []
    original_open, original_rename = Path.open, Path.rename

    def check_docx(staging):
        assert staging.parent == output and staging.name.startswith(".pending-")
        assert (staging / "offer.docx").is_file()
        observed.append(staging)

    def failing_open(path, *args, **kwargs):
        if path.name == "offer.json" and args and args[0] == "x":
            check_docx(path.parent)
            raise PermissionError("Simulated JSON open failure")
        return original_open(path, *args, **kwargs)

    def failing_write(value, stream, **kwargs):
        check_docx(Path(stream.name).parent)
        stream.write('{"incomplete":')
        raise OSError("Simulated JSON write failure")

    def failing_verify(path):
        check_docx(Path(path).parent)
        raise ValueError("Simulated verification failure")

    def failing_rename(path, target):
        if path.name.startswith(".pending-"):
            check_docx(path)
            assert (path / "offer.json").is_file()
            raise PermissionError("Simulated Windows rename failure")
        return original_rename(path, target)

    if failure == "json_open":
        monkeypatch.setattr(Path, "open", failing_open)
    elif failure == "json_write":
        monkeypatch.setattr(production.json, "dump", failing_write)
    elif failure == "verify":
        monkeypatch.setattr(production, "Document", failing_verify)
    else:
        monkeypatch.setattr(Path, "rename", failing_rename)
    code = production.main(["--input", str(source), "--output-dir", str(output)])
    response = json.loads(capsys.readouterr().out)
    assert code == 2 and response["ok"] is False
    assert response["error"] and "document_path" not in response
    assert observed and all(not path.exists() for path in observed)
    assert file_snapshot(output) == before
    assert_complete_runs(output, 1)


def test_sequential_publications_preserve_previous_results(payload, tmp_path):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "output"
    first = invoke(source, output, tmp_path)
    assert first.returncode == 0, first.stderr
    before = file_snapshot(output)
    second = invoke(source, output, tmp_path)
    assert second.returncode == 0, second.stderr
    assert json.loads(first.stdout)["document_path"] != json.loads(second.stdout)["document_path"]
    after = file_snapshot(output)
    assert all(after[path] == data for path, data in before.items())
    assert_complete_runs(output, 2)


def test_concurrent_skill_processes_publish_distinct_complete_results(payload, tmp_path):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "output"
    previous = invoke(source, output, tmp_path)
    assert previous.returncode == 0, previous.stderr
    before = file_snapshot(output)
    # Release both subprocess launches together, using separate Python processes.
    import threading

    barrier = threading.Barrier(2)

    def simultaneous_run():
        barrier.wait(timeout=30)
        return invoke(source, output, tmp_path)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: simultaneous_run(), range(2)))
    summaries = []
    for completed in results:
        assert completed.returncode == 0, completed.stderr
        summary = json.loads(completed.stdout)
        assert summary["successful_calculation"] is True and summary["calculation"]["total"] == "275.00"
        summaries.append(summary)
    assert summaries[0]["document_path"] != summaries[1]["document_path"]
    after = file_snapshot(output)
    assert all(after[path] == data for path, data in before.items())
    assert_complete_runs(output, 3)
