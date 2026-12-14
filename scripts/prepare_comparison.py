"""Prepare ten dev requests for a local, manually rated comparison."""

import argparse
import hashlib
import json
from pathlib import Path

from run_eval import load_cases

MATERIALS = (
    "profile.xlsx", "catalog.csv", "price.csv", "warehouse_stock.csv", "rules.json",
    "counterparties.csv", "cases.md", "template_kp.docx", "requests/dev.jsonl",
)
RUBRIC = (
    "Исход и ограничения клиента", "Состав и обоснование выбора", "Суммы до копейки",
    "Источники", "Неизвестные условия", "Пригодность документа",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--plugin-version", required=True)
    parser.add_argument("--model-version", required=True)
    args = parser.parse_args()
    try:
        cases = load_cases(args.profiles, "dev")
        if len(cases) < 10:
            parser.error("Нужно минимум десять dev-запросов.")
        records = []
        for profile, case in cases[:10]:
            request = case.get("text") or case["request"].get("raw_text")
            if not isinstance(request, str) or not request.strip():
                parser.error(f"{profile.name}/{case['id']}: отсутствует исходный текст запроса.")
            versions = {name: hashlib.sha256((profile / name).read_bytes()).hexdigest()
                        for name in MATERIALS if (profile / name).is_file()}
            records.append({
                "id": case["id"], "profile": profile.name, "text": request, "sha256": versions,
                "plugin_answer": None, "model_answer": None,
                "reviewer_1": dict.fromkeys(RUBRIC), "reviewer_2": dict.fromkeys(RUBRIC),
            })
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump({"plugin_version": args.plugin_version, "model_version": args.model_version,
                       "cases": records}, stream, ensure_ascii=False, indent=2)
    except (OSError, TypeError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
