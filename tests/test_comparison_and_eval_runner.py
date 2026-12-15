import csv
import json
from hashlib import sha256

import pytest
from docx import Document

from kp_plugin.production import run_company_profile
from kp_plugin.profile.pilot_xlsx import read_pilot_sheets, table_records
from kp_plugin.profile.seller import read_seller
from scripts import prepare_comparison, run_eval
from scripts.build_training_profiles import (
    AS_OF,
    EMAIL,
    PHONE,
    SELLERS,
    SKU_HEADER,
    build_profiles,
    sku,
    write_book,
    write_csv,
)


def test_eval_reports_actual_outcomes_by_profile_and_category(tmp_path, monkeypatch):
    examples = [
        {"id": "ok", "category": "ordinary", "expected_outcome": "offer",
         "request": {"with_quote": True}, "expected_totals": {"goods_total": "12.35"}},
        {"id": "failed", "category": "incomplete", "expected_outcome": "clarify",
         "request": {"with_quote": True}, "required_clarifications": ["/quantity"]},
    ]
    for profile, case in zip(SELLERS, examples, strict=True):
        requests = tmp_path / "profiles" / profile / "requests"
        requests.mkdir(parents=True)
        (requests / "dev.jsonl").write_text(json.dumps(case) + "\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["run_eval", "--profiles", "profiles", "--set", "dev"])
    monkeypatch.setattr(run_eval, "run_company_profile",
                        lambda *args: {"ok": True, "goods_total": "12.35"})
    assert run_eval.main() == 1
    path, = (tmp_path / "out/eval").glob("*/report.json")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert (report["passed_complete"], report["complete"], report["passed_all"], report["total"]) == (1, 1, 1, 2)
    assert report["meets_target"]
    assert report["profiles"]["automobiles"]["passed_all"] == 0
    assert set(report["categories"]) == set(run_eval.CATEGORIES)
    markdown = path.with_suffix(".md").read_text(encoding="utf-8")
    assert "| ordinary | 1/1 | 1/1 |" in markdown
    assert "| automobiles | 0/0 | 0/1 |" in markdown
    assert "automobiles/failed" in markdown and "/quantity" in markdown


@pytest.mark.parametrize("categorized", [True, False])
def test_comparison_covers_both_profiles_and_repeats_three_cases(tmp_path, monkeypatch, categorized):
    cases = []
    for name in SELLERS:
        profile = tmp_path / name
        profile.mkdir()
        (profile / "FORMATS.md").write_text("учебный профиль", encoding="utf-8")
        for index, category in enumerate(run_eval.CATEGORIES * 2):
            case = {"id": f"{index:02}", "request": {"quantity": 1}, "text": f" Запрос {index}\n",
                    "expected_outcome": "offer", "expected_totals": {"goods_total": "1.00"}}
            if categorized:
                case["category"] = category
            cases.append((profile, case))
    invocations = []

    def fake_run(profile, case, run_path):
        invocations.append((profile, case["id"], run_path))
        unstable = run_path.name == "case-1-repeat-2"
        return {"ok": True, "goods_total": "2.00" if unstable else "1.00",
                "summary_path": str(run_path / "offer.json")}

    monkeypatch.setattr(prepare_comparison, "run_case", fake_run)
    bundle = prepare_comparison.prepare(cases, tmp_path / "comparison")
    records = bundle["cases"]
    assert len(records) == 10 and len(invocations) == 16
    assert {record["profile"] for record in records} == set(SELLERS)
    if categorized:
        assert {record["category"] for record in records} == set(run_eval.CATEGORIES)
    first = records[0]
    assert first["text"] == " Запрос 0\n"
    assert first["sha256"]["FORMATS.md"] == sha256("учебный профиль".encode()).hexdigest()
    assert first["plugin_answer"]["goods_total"] == "1.00"
    assert first["plugin_seconds"] >= 0 and first["model_answer"] is None
    first["reviewer_1"]["plugin"][prepare_comparison.RUBRIC[0]]["grade"] = "да"
    assert first["reviewer_2"]["plugin"][prepare_comparison.RUBRIC[0]]["grade"] is None
    stability = bundle["stability"]["cases"]
    assert len(stability) == 3 and all(len(row["plugin_trials"]) == 3 for row in stability)
    assert [row["plugin_stable"] for row in stability] == [False, True, True]


def sample_supply(source):
    sea, auto = (source / name for name in SELLERS)
    sea.mkdir(parents=True)
    auto.mkdir()
    fish = [{"product_id": sku("seafood", n), "is_fictional": "да", "source_ref": "Учебная поставка"}
            for n in range(1, 31)]
    write_csv(sea / "catalog.csv", [
        {**row, "min_qty": "0.1", "name": f"Тестовый товар {index}", "category": "Учебная",
         "description": "Коробка 10 кг"} for index, row in enumerate(fish, 1)
    ])
    write_csv(sea / "price.csv", [{**row, "unit_price_rub_per_t": "10000", "tax_rate": "0.1",
                                  "currency": "RUB", "tax_included": "да"} for row in fish])
    write_csv(sea / "warehouse_stock.csv", [{**row, "line_id": row["product_id"], "status": "active",
                                            "stock_tons": "18", "batch": "Учебная партия"} for row in fish])
    autos = [sku("automobiles", n) for n in range(1, 31)]
    write_book(auto / "profile.xlsx", {
        "Каталог": [("Артикул / ID авто", "Марка", "Модель", "Ед. продажи"),
                    *((item, "Учебная", "Модель", "шт.") for item in autos)],
        "Прайс": [(SKU_HEADER, "Цена за единицу", "Ед. цены", "Валюта", "НДС в цене", "Ставка НДС"),
                  *((item, 1000000, "шт.", "RUB", "Не применяется", None) for item in autos)],
        "Остатки": [(SKU_HEADER, "Статус", "Всего, шт.", "Резерв, шт.", "Доступно, шт."),
                    *((item, "В наличии", 2, 1, 1) for item in autos)],
    })


def file_hashes(folder):
    return {path.relative_to(folder): sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*") if path.is_file()}


def test_build_profiles_from_synthetic_supply(tmp_path):
    source, target = tmp_path / "input", tmp_path / "output"
    sample_supply(source)
    originals = file_hashes(source)
    with pytest.raises(ValueError, match="раздельными"):
        build_profiles(source, source / "output")
    build_profiles(source, target)
    generated = file_hashes(target)
    build_profiles(source, target)
    assert file_hashes(target) == generated
    assert file_hashes(source) == originals

    for profile, company in SELLERS.items():
        folder = target / profile
        book = folder / "profile.xlsx"
        sheets, _ = read_pilot_sheets(book.read_bytes(), ("Правила и поставка", "Остатки"))
        rules = {row["Условие"]: row for _, row in table_records(sheets["Правила и поставка"], "Условие")}
        seller = read_seller(book)
        assert rules["Название продавца"]["Значение"] == seller["company"] == company
        assert seller["phone"] == PHONE and seller["email"] == EMAIL
        stocks = [row for _, row in table_records(sheets["Остатки"], SKU_HEADER)]
        assert len(stocks) == 30
        if profile == "seafood":
            assert {row["Пригодность"] for row in stocks} == {"Пригоден"}
        else:
            assert {row["Актуально на"] for row in stocks} == {AS_OF}
        document = Document(folder / "template_kp.docx")
        assert [p.text for p in document.paragraphs].count("{{ offer_body }}") == 1
        assert document.sections[0].header.paragraphs[0].text == company
        assert (folder / "counterparties.csv").is_file()
        sample_request = (folder / "request.json").read_text(encoding="utf-8")
        sample_result = run_company_profile(folder, sample_request, tmp_path / "install_check" / profile)
        assert sample_result["ok"] is True
    with (target / "seafood/warehouse_stock.csv").open(encoding="utf-8-sig", newline="") as stream:
        stocks = list(csv.DictReader(stream))
    assert stocks[0]["saleability"] == "saleable"
    assert (stocks[0]["on_hand_tons"], stocks[0]["reserved_other_tons"]) == ("19.0", "1.0")
    rules = json.loads((target / "seafood/rules.json").read_text(encoding="utf-8"))
    assert rules["discounts"]["small_wholesale_no_discounts"] is True
    cases = run_eval.load_cases(target, "dev")
    for name, count in (("seafood", 25), ("automobiles", 12)):
        profile_cases = [case for profile, case in cases if profile.name == name]
        assert len(profile_cases) == count
        assert {case["category"] for case in profile_cases} == set(run_eval.CATEGORIES)
    for case_id, expected_goods in (("sea-01", "240000.00"), ("auto-01", "980000.00"), ("auto-07", "980000.00")):
        profile, case = next(pair for pair in cases if pair[1]["id"] == case_id)
        assert case["expected_totals"]["goods_total"] == expected_goods
        result = run_eval.evaluate_case(profile, case, tmp_path / "runs" / case_id)
        assert result["passed"], result
        if case_id == "auto-07":
            assert result["actual_totals"]["payable_total"] is None
