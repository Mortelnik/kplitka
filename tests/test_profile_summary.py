"""Regression tests for the profile evidence manifest and blocked CLI requests."""

import json
from pathlib import Path

from test_seafood_order import order_files  # noqa: F401

from kp_plugin.production import main, run_company_profile


def test_seafood_summary_links_used_facts(order_files, tmp_path):  # noqa: F811
    profile, request, logistics, tariff = order_files
    tariff["vat_basis"] = "not_applicable"
    policy = {
        "pricing": {"currency": "RUB"},
        "discounts": {"mode": "best_one", "rules": [{
            "id": "training", "type": "unconditional", "percent": 1, "conditions": {},
            "source_ref": "Учебное правило",
        }]},
        "seafood_logistics": logistics,
    }
    (profile / "rules.json").write_text(json.dumps(policy), encoding="utf-8")
    (profile / "cases.md").write_text("# Вымышлено\n\n## Учебный кейс\nSKU: SKU-0\n", encoding="utf-8")
    request["destination"] = "Направление без тарифа"
    result = run_company_profile(profile, json.dumps(request), tmp_path / "draft")
    assert result["payable_total"] is None
    assert result["unknown_conditions"] == ["/delivery"]
    assert result["request_changes"][0]["status"] == "unconfirmed"
    assert result["case_refs"][0]["source_ref"] == "cases.md, строка 3"
    refs = {item["source_ref"] for item in result["sources"]}
    assert "price.csv, строка 2: price" in refs
    assert "warehouse_stock.csv, строка 2: confirmed stock" in refs
    assert "Учебное правило" in refs
    assert Path(result["summary_path"]).is_file()


def test_profile_input_block_has_structured_questions(tmp_path, capsys):
    source = tmp_path / "request.json"
    source.write_text(json.dumps({"needs": {}}), encoding="utf-8")
    assert main(["--input", str(source), "--profile", str(tmp_path), "--output-dir", str(tmp_path / "draft")]) == 2
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"]
    assert "/as_of" in {question["field_path"] for question in result["remaining_questions"]}
    assert all(question["blocking"] for question in result["remaining_questions"])
    assert "errors.pydantic.dev" not in json.dumps(result)
