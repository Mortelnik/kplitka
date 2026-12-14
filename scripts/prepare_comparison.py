"""Prepare ten dev requests for a local, manually rated comparison."""

import argparse
import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

if __package__:
    from .run_eval import (
        CATEGORIES,
        evaluate_result,
        load_cases,
        run_case,
        totals_from_result,
    )
else:
    from run_eval import (
        CATEGORIES,
        evaluate_result,
        load_cases,
        run_case,
        totals_from_result,
    )

# Explicit public inputs only. Never traverse the requests directory for files to hash.
MATERIALS = (
    "profile.xlsx", "catalog.csv", "price.csv", "warehouse_stock.csv", "rules.json",
    "rules.md", "FORMATS.md", "counterparties.csv", "cases.md", "template_kp.docx",
    "request.json", "requests.csv", "requests/dev.jsonl",
)
RUBRIC = (
    "Исход и ограничения клиента", "Состав и обоснование выбора", "Суммы до копейки",
    "Источники", "Неизвестные условия", "Пригодность документа",
)


def select_cases(cases):
    if len(cases) < 10:
        raise ValueError("Нужно минимум десять dev-запросов.")
    remaining = sorted(cases, key=lambda pair: (pair[0].name, pair[1]["id"]))
    selected = []
    profile_counts = Counter()
    category_counts = Counter()
    pairs = set()

    def pick(candidates):
        pair = min(candidates, key=lambda pair: (
            profile_counts[pair[0].name], (pair[0], pair[1].get("category")) in pairs,
            category_counts[pair[1].get("category")],
            pair[0].name, pair[1]["id"],
        ))
        remaining.remove(pair)
        selected.append(pair)
        profile_counts[pair[0].name] += 1
        category_counts[pair[1].get("category")] += 1
        pairs.add((pair[0], pair[1].get("category")))

    for category in CATEGORIES:
        choices = [pair for pair in remaining if pair[1].get("category") == category]
        if choices:
            pick(choices)
        if category == "ordinary":
            # Keep at least one regular calculation from a second profile when available.
            second = [pair for pair in choices if pair in remaining and not profile_counts[pair[0].name]]
            if second:
                pick(second)
    while len(selected) < 10:
        pick(remaining)
    return selected


def hashes(profile):
    paths = {name: profile / name for name in MATERIALS}
    return {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()
            if path.resolve().is_relative_to(profile.resolve()) and not path.is_symlink() and path.is_file()}


def timed_run(profile, case, run_path):
    start = perf_counter()
    answer = run_case(profile, case, run_path)
    duration = perf_counter() - start
    return {"answer": answer, "seconds": duration, "evaluation": evaluate_result(case, answer)}


def verdict(run):
    """Compare business output while ignoring run paths, timings and document bytes."""
    answer = run["answer"]
    evaluation = run["evaluation"]
    return {
        "outcome": evaluation["actual_outcome"], "passed": evaluation["passed"],
        "gate_status": answer.get("gate_status"), "blocking_code": evaluation["blocking_code"],
        "error": evaluation["error"], "totals": totals_from_result(answer),
        "delivery": answer.get("delivery"), "lines": answer.get("lines"),
        "remaining_questions": answer.get("remaining_questions"),
        "alternatives": answer.get("alternatives"), "expires_on": answer.get("expires_on"),
        "sources": answer.get("sources"), "request_changes": answer.get("request_changes"),
    }


def stability_indices(selected):
    # Prefer a multi-line offer, an unknown cost and a substantive business block.
    def offer_priority(case):
        if case["expected_outcome"] != "offer":
            return 2
        return 0 if len(case["request"].get("lines", ())) > 1 else 1

    def blocking_priority(case):
        if case.get("category") in ("discount_exceeded", "missing_product") and (
            case["expected_outcome"] == "refuse_with_alternatives"
        ):
            return 0
        return 1 if case["expected_outcome"] == "refuse_with_alternatives" else 2

    priorities = (offer_priority, lambda case: "/delivery" not in case.get("required_clarifications", ()),
                  blocking_priority)
    remaining = list(range(len(selected)))
    for priority in priorities:
        index = min(remaining, key=lambda i: priority(selected[i][1]))
        remaining.remove(index)
        yield index


def reviewer_form():
    return {system: {criterion: {"grade": None, "evidence": None} for criterion in RUBRIC}
            for system in ("plugin", "model")}


def prepare(cases, run_root):
    selected = select_cases(cases)
    prompts = {}
    versions = {}
    for profile, case in selected:
        request = case.get("text") or case["request"].get("raw_text")
        if not isinstance(request, str) or not request.strip():
            raise ValueError(f"{profile.name}/{case['id']}: отсутствует исходный текст запроса.")
        prompts[profile, case["id"]] = request
        if profile not in versions:
            versions[profile] = hashes(profile)

    records, initial = [], []
    for index, (profile, case) in enumerate(selected, 1):
        run = timed_run(profile, case, run_root / f"case-{index}")
        initial.append(run)
        answer = run["answer"]
        records.append({
            "id": case["id"], "profile": profile.name, "category": case.get("category"),
            "text": prompts[profile, case["id"]], "plugin_request": case["request"], "sha256": versions[profile],
            "plugin_answer": answer, "plugin_seconds": run["seconds"], "plugin_evaluation": run["evaluation"],
            "plugin_error": answer.get("error"), "model_answer": None, "model_seconds": None, "model_error": None,
            "manual_edits": {"plugin": None, "model": None},
            "user_actions": {"plugin": None, "model": None},
            "reviewer_1": reviewer_form(), "reviewer_2": reviewer_form(),
        })

    repeated = []
    for index in stability_indices(selected):
        profile, case = selected[index]
        trials = [initial[index]]
        trials.extend(timed_run(profile, case, run_root / f"case-{index+1}-repeat-{trial}") for trial in (1, 2))
        signatures = [verdict(run) for run in trials]
        unchanged_materials = hashes(profile) == versions[profile]
        repeated.append({
            "id": case["id"], "profile": profile.name, "sha256_unchanged": unchanged_materials,
            "plugin_stable": unchanged_materials and all(s == signatures[0] for s in signatures[1:]),
            "plugin_trials": trials, "model_repeats": [None, None], "model_stable": None,
        })
    return {"profiles": {profile.name: version for profile, version in versions.items()}, "cases": records,
            "stability": {"runs_per_case": 3, "cases": repeated}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--plugin-version", required=True)
    parser.add_argument("--model-version", required=True)
    args = parser.parse_args()
    try:
        cases = load_cases(args.profiles, "dev")
        if args.output.exists():
            raise FileExistsError(args.output)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        data = prepare(cases, args.output.with_name(args.output.name + ".runs"))
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump({"plugin_version": args.plugin_version, "model_version": args.model_version,
                       "ran_at_utc": datetime.now(UTC).isoformat(), **data},
                      stream, ensure_ascii=False, indent=2, default=str)
    except (OSError, TypeError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
