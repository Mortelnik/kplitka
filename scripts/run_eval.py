"""Compare development quotes with explicit reference totals and expected outcomes."""

import argparse
import json
import sys
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from kp_plugin.engine.order_calculation import OrderBlocked
from kp_plugin.production import input_error_result, run_company_profile

CENT = Decimal("0.01")
OUTCOMES = {"offer", "clarify", "refuse_with_alternatives"}


def load_cases(profiles, set_name):
    cases = []
    for profile in sorted(profiles.iterdir()):
        source = profile / "requests" / f"{set_name}.jsonl"
        if not source.is_file():
            continue
        with source.open(encoding="utf-8-sig") as stream:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                case = json.loads(line)
                if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"].strip():
                    raise ValueError(f"{source.name}:{number}: требуется непустой id.")
                if case.get("expected_outcome") not in OUTCOMES:
                    raise ValueError(f"{source.name}:{number}: недопустимый expected_outcome.")
                if not isinstance(case.get("request"), dict):
                    raise TypeError(f"{source.name}:{number}: требуется структурированный request.")
                if "supported_complete" in case and type(case["supported_complete"]) is not bool:
                    raise ValueError(f"{source.name}:{number}: supported_complete должен быть булевым.")
                totals = case.get("expected_totals", {})
                if not isinstance(totals, dict):
                    raise TypeError(f"{source.name}:{number}: expected_totals должен быть объектом.")
                if case["expected_outcome"] == "offer" and totals.get("goods_total") is None:
                    raise ValueError(f"{source.name}:{number}: для КП требуется эталон goods_total.")
                for field, amount in totals.items():
                    if amount is not None and not valid_reference(amount):
                        raise ValueError(f"{source.name}:{number}: проверьте эталон {field}.")
                cases.append((profile, case))
    if not cases:
        raise ValueError(f"В профилях нет заполненного requests/{set_name}.jsonl.")
    identities = {(profile.name, case["id"]) for profile, case in cases}
    if len(identities) != len(cases):
        raise ValueError("Повторяется идентификатор запроса в одном профиле.")
    return cases


def totals_from_result(result):
    calculation = result.get("calculation")
    calculation = calculation if isinstance(calculation, dict) else {}
    delivery = result.get("delivery", {})
    return {
        "goods_total": result.get("goods_total", calculation.get("total")),
        "goods_vat": result.get("goods_vat", calculation.get("tax")),
        "delivery_gross": delivery.get("gross", delivery.get("amount")),
        "known_total": result.get("known_total"),
        "payable_total": result.get("payable_total"),
    }


def valid_reference(value):
    if not isinstance(value, str):
        return False
    try:
        amount = Decimal(value)
        return amount.is_finite() and amount == amount.quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return False


def matches_money(found, expected):
    if found is None or expected is None:
        return found is expected
    if isinstance(found, (bool, float)):
        return False
    try:
        amount = Decimal(found)
        return (valid_reference(expected) and amount.is_finite()
                and amount.quantize(CENT, rounding=ROUND_HALF_UP) == Decimal(expected))
    except (InvalidOperation, TypeError, ValueError):
        return False


def compare_totals(actual, expected):
    return [field for field, value in expected.items()
            if field not in actual or not matches_money(actual[field], value)]


def evaluate_case(profile, case, run_path):
    try:
        result = run_company_profile(profile, json.dumps(case["request"], ensure_ascii=False), run_path)
    except (ValidationError, OrderBlocked) as error:
        result = input_error_result(error, profile_mode=True)
    except (OSError, ValueError, TypeError, KeyError) as error:
        return {"actual_outcome": "error", "passed": False, "error_type": type(error).__name__}

    remaining_questions = result.get("remaining_questions", ())
    questions = {question["field_path"] for question in remaining_questions}
    goods = totals_from_result(result)
    if result.get("alternatives"):
        outcome = "refuse_with_alternatives"
    elif (any(question.get("blocking", True) for question in remaining_questions) or result.get("blockers") or result.get("shipping_status") == "requires_confirmation"
          or result.get("delivery", {}).get("status") in {"unknown", "requires_confirmation"}):
        outcome = "clarify"
    elif result.get("ok") and goods["goods_total"] is not None:
        outcome = "offer"
    else:
        outcome = "error"
    expected_totals = case.get("expected_totals", {})
    differences = compare_totals(goods, expected_totals)
    missing = sorted(set(case.get("required_clarifications", ())) - questions)
    calculated_products = {line.get("product_id", line.get("sku")) for line in result.get("lines", ())}
    if not calculated_products and isinstance(result.get("calculation"), dict):
        product_id = result["calculation"].get("product_id")
        if product_id:
            calculated_products = {product_id}
    expected_products = case.get("expected_product_ids")
    product_match = expected_products is None or set(expected_products) == calculated_products
    passed = (case["expected_outcome"] == outcome and not differences and not missing and product_match
              and (outcome != "offer" or bool(expected_totals)))
    return {"actual_outcome": outcome, "passed": passed, "total_differences": differences,
            "blocking_code": result.get("code"),
            "error_type": result.get("error_type"), "remaining_questions": list(remaining_questions),
            "missing_clarifications": missing, "product_match": product_match}


def main():
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=Path, required=True)
    parser.add_argument("--set", choices=("dev", "final"), required=True)
    args = parser.parse_args()
    try:
        cases = load_cases(args.profiles, args.set)
    except (OSError, TypeError, ValueError) as error:
        parser.error(str(error))
    output = Path("out/eval") / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    output.mkdir(parents=True)
    records = []
    for index, (profile, case) in enumerate(cases, 1):
        records.append({"id": case["id"], "profile": profile.name, "expected_outcome": case["expected_outcome"],
                        "supported_complete": (case["expected_outcome"] == "offer"
                                               or case.get("supported_complete", False)),
                        **evaluate_case(profile, case, output / f"case-{index}")})
    complete = [record for record in records if record["supported_complete"]]
    passed = sum(record["passed"] and record["actual_outcome"] == "offer" for record in complete)
    denominator = len(complete)
    meets_target = denominator > 0 and passed * 100 >= 80 * denominator
    summary = {"set": args.set, "passed_complete": passed, "complete": denominator,
               "meets_target": meets_target, "cases": records}
    report = output / "report.json"
    report.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "report.md").write_text(
        f"# Контрольный прогон {args.set}\n\nПолные запросы с корректным КП: {passed}/{denominator}.\n",
        encoding="utf-8",
    )
    print(report.resolve())
    return 0 if meets_target and all(record["passed"] for record in records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
