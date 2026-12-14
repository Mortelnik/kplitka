"""The evaluator and profile CLI must expose the same input clarifications."""

import json

import pytest

from kp_plugin.production import main
from scripts.run_eval import evaluate_case


@pytest.mark.parametrize("request_fields", [
    {"buyer": "Учебный покупатель", "lines": [{"sku": "A"}]},
    {"buyer": "Учебный покупатель", "deliver_by": "2026-12-15",
     "lines": [{"sku": "A", "quantity_tons": ["1", "2"]}]},
])
def test_evaluator_uses_cli_structured_questions(tmp_path, capsys, request_fields):
    (tmp_path / "profile.xlsx").touch()
    request = tmp_path / "request.json"
    request.write_text(json.dumps(request_fields), encoding="utf-8")
    assert main(["--input", str(request), "--profile", str(tmp_path), "--output-dir", str(tmp_path / "cli")]) == 2
    cli_result = json.loads(capsys.readouterr().out)
    expected_path = "/lines/0/quantity_tons" if "deliver_by" in request_fields else "/lines/0/quantity"
    assert expected_path in {question["field_path"] for question in cli_result["remaining_questions"]}

    case = {"request": request_fields, "expected_outcome": "clarify", "required_clarifications": [expected_path]}
    evaluated = evaluate_case(tmp_path, case, tmp_path / "eval")
    assert evaluated["actual_outcome"] == "clarify"
    assert evaluated["passed"]
    assert evaluated["remaining_questions"] == cli_result["remaining_questions"]

    case["required_clarifications"] = ["/different"]
    assert not evaluate_case(tmp_path, case, tmp_path / "eval")["passed"]


def test_evaluator_does_not_count_filesystem_error_as_clarification(tmp_path):
    case = {"request": {}, "expected_outcome": "clarify"}
    evaluated = evaluate_case(tmp_path / "missing", case, tmp_path / "eval")
    assert evaluated["actual_outcome"] == "error"
    assert not evaluated["passed"]
