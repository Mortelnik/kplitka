import json
from pathlib import Path
from unittest.mock import patch

from docx import Document
from test_auto_xlsx import build_book
from test_production_wiring import payload  # noqa: F401
from test_seafood_order import order_files  # noqa: F401

from kp_plugin.production import run_company_profile
from scripts.run_eval import compare_totals, main


def test_price_update_preserves_both_bundles(tmp_path):
    workbook = tmp_path / "profile.xlsx"
    request = json.dumps({
        "as_of": "2026-12-11", "buyer": "Учебный покупатель",
        "destination": "Москва", "lines": [{"sku": "A", "quantity": 3}],
    })
    build_book(workbook, 15000)
    first = run_company_profile(tmp_path, request, tmp_path / "output")
    # Change only the independently specified unit price in the synthetic workbook.
    from zipfile import ZipFile

    with ZipFile(workbook) as source:
        entries = {name: source.read(name) for name in source.namelist()}
    entries["xl/worksheets/s2.xml"] = entries["xl/worksheets/s2.xml"].replace(b">1500000<", b">1600000<")
    with ZipFile(workbook, "w") as target:
        for name, content in entries.items():
            target.writestr(name, content)
    second = run_company_profile(tmp_path, request, tmp_path / "output")
    assert first["profile_version"] != second["profile_version"]
    assert first["summary_path"] != second["summary_path"]
    for result, amount, formatted in ((first, "4500000.00", "4 500 000,00"), (second, "4800000.00", "4 800 000,00")):
        stored = json.loads(Path(result["summary_path"]).read_text(encoding="utf-8"))
        assert stored["goods_total"] == amount
        assert stored["delivery"]["amount"] == "15000.00"
        assert stored["gate_status"] == "INTERNAL_DRAFT"
        assert any(formatted in paragraph.text for paragraph in Document(result["document_path"]).paragraphs)


def test_seafood_profile_multiple_lines(order_files, tmp_path):  # noqa: F811
    profile, request, logistics, tariff = order_files
    tariff["vat_basis"] = "not_applicable"
    rules = {"pricing": {"currency": "RUB"}, "discounts": {"rules": []}, "seafood_logistics": logistics}
    (profile / "rules.json").write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    bundle = run_company_profile(profile, json.dumps(request), tmp_path / "quotes")
    report = json.loads(Path(bundle["summary_path"]).read_text(encoding="utf-8"))
    assert len(report["lines"]) == 10
    assert report["goods_total"] == "6193750.00"
    assert report["payable_total"] == "7993750.00"


def test_money_comparison_preserves_unknown_and_validates_references():
    assert compare_totals({"goods_total": "12.345", "payable_total": None},
                          {"goods_total": "12.35", "payable_total": None}) == []
    assert compare_totals({"goods_total": "12.35", "payable_total": None},
                          {"goods_total": "12.34", "payable_total": "0.00"}) == ["goods_total", "payable_total"]


def test_clarification_on_supported_complete_request_is_not_success(tmp_path, monkeypatch):
    folder = tmp_path / "profiles" / "fictional" / "requests"
    folder.mkdir(parents=True)
    (folder / "dev.jsonl").write_text(json.dumps({
        "id": "complete", "expected_outcome": "clarify", "supported_complete": True,
        "request": {}, "required_clarifications": ["/delivery"],
    }), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["run_eval", "--profiles", "profiles", "--set", "dev"])
    with patch("scripts.run_eval.run_company_profile", return_value={
        "ok": False, "remaining_questions": [{"field_path": "/delivery"}],
    }):
        assert main() == 1
    report_path, = Path("out/eval").glob("*/report.json")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["cases"][0]["passed"]
    assert (report["passed_complete"], report["complete"]) == (0, 1)

def test_profile_diagnostics_are_structured(payload, tmp_path):  # noqa: F811
    profile = Path(payload["profile_dir"])
    stock = profile / "warehouse_stock.csv"
    header = stock.read_text(encoding="utf-8").splitlines()[0]
    stock.write_text(header + "\n", encoding="utf-8")
    result = run_company_profile(profile, json.dumps(payload), tmp_path / "output")
    serialized = Path(result["summary_path"]).read_text(encoding="utf-8")
    summary = json.loads(serialized)
    assert "Problem(" not in serialized and "repr(" not in serialized
    assert isinstance(summary["diagnostics"]["selection_assessment"], dict)
    assert summary["remaining_questions"]
    assert all(set(question) == {"id", "field_path", "question_ru", "reason", "blocking"}
               for question in summary["remaining_questions"])
