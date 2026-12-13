"""Regression cases for automotive worksheet pricing and tariff changes."""

import json
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZipFile

from docx import Document

from kp_plugin.production import main

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def build_book(path, tariff):
    catalog = [["Артикул / ID авто", "Марка", "Модель", "Комплектация", "Ед. продажи"],
               ["A", "Учебная", "А", "База", "шт."]]
    price = [["Артикул / ID", "Цена за единицу", "Ед. цены", "Валюта", "Ставка НДС",
              "НДС в цене", "Действует с", "Действует по", "Источник"],
             ["A", 1500000, "шт.", "RUB", None, "Не применяется", "2026-12-01", "2026-12-31", "Тест"]]
    stock = [["Артикул / ID", "Площадка", "Статус", "Всего, шт.", "Резерв, шт.", "Доступно, шт.",
              "Актуально на", "Источник"],
             ["A", "Площадка", "В наличии", 4, 1, 3, "2026-12-11", "Тест"]]
    rules = [["Условие", "Значение", "Источник / кто подтвердил"],
             ["Направление доставки", "Москва", "Тест"],
             ["Тариф доставки, ₽", tariff, "Учебный тариф за заявку"],
             ["Тариф действует по", "2026-12-31", "Тест"],
             ["Условия и предел скидок", "Скидка в примере 0%", "Тест"]]
    sheets = {"Каталог": catalog, "Прайс": price, "Остатки": stock, "Правила и поставка": rules}
    names = []
    links = []
    with ZipFile(path, "w") as archive:
        for index, (name, rows) in enumerate(sheets.items(), 1):
            names.append(f'<sheet name="{name}" sheetId="{index}" r:id="rId{index}"/>')
            links.append(f'<Relationship Id="rId{index}" Type="{REL}/worksheet" Target="worksheets/s{index}.xml"/>')
            xml_rows = []
            for n, row in enumerate(rows, 1):
                cells = []
                for i, value in enumerate(row):
                    ref = f"{chr(65+i)}{n}"
                    if value is None:
                        continue
                    if type(value) is int:
                        cells.append(f'<c r="{ref}"><v>{value}</v></c>')
                    else:
                        cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(value)}</t></is></c>')
                xml_rows.append(f'<row r="{n}">{"".join(cells)}</row>')
            archive.writestr(f"xl/worksheets/s{index}.xml",
                             f'<worksheet xmlns="{NS}"><sheetData>{"".join(xml_rows)}</sheetData></worksheet>')
        archive.writestr("xl/workbook.xml",
                         f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets>{"".join(names)}</sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels", f'<Relationships>{"".join(links)}</Relationships>')


def run(tmp_path, capsys, tariff, quantity=3):
    build_book(tmp_path / "profile.xlsx", tariff)
    request = tmp_path / "request.json"
    request.write_text(json.dumps({
        "profile_xlsx": "profile.xlsx", "as_of": "2026-12-11", "buyer": "Учебный покупатель",
        "destination": "Москва", "lines": [{"sku": "A", "quantity": quantity}],
    }), encoding="utf-8")
    code = main(["--auto-xlsx", "--input", str(request), "--output-dir", str(tmp_path / "output")])
    return code, json.loads(capsys.readouterr().out)


def test_same_xlsx_path_rereads_changed_tariff_and_preserves_goods(tmp_path, capsys):
    before_code, before = run(tmp_path, capsys, 15000)
    after_code, after = run(tmp_path, capsys, 22000)
    assert before_code == after_code == 0
    assert before["profile_version"] != after["profile_version"]
    assert before["goods_total"] == after["goods_total"] == "4500000.00"
    assert before["delivery"]["amount"] == "15000.00"
    assert after["delivery"]["amount"] == "22000.00"
    for snapshot, delivery in ((before, "15 000,00"), (after, "22 000,00")):
        path = Path(snapshot["summary_path"])
        assert json.loads(path.read_text(encoding="utf-8")) == snapshot
        word = Document(snapshot["document_path"])
        paragraphs = [line.text for line in word.paragraphs]
        assert f"Доставка отдельно — {delivery} ₽" in paragraphs
        assert "Товарный итог — 4 500 000,00 ₽" in paragraphs


def test_blank_excel_tariff_and_stock_guard(tmp_path, capsys):
    code, result = run(tmp_path, capsys, None)
    assert code == 0
    assert result["delivery"]["status"] == "requires_confirmation"
    assert result["delivery"]["amount"] is None
    blocked_code, blocked = run(tmp_path, capsys, 15000, quantity=4)
    assert blocked_code == 2
    assert not blocked["ok"]
    assert "доступно 3 шт." in blocked["error"]
