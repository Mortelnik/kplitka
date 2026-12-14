"""Verify the shared profile Word artifact against the published JSON."""

import json
import re
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

import pytest
from docx import Document
from test_auto_xlsx import NS, REL, build_book
from test_production_wiring import payload  # noqa: F401
from test_seafood_order import order_files  # noqa: F401

from kp_plugin.production import run_company_profile

HEADINGS = ["Задача клиента", "Предлагаемое решение", "Состав", "Обоснование выбора", "Расчёт", "Известные условия"]


def money(value):
    return f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def read_offer(result):
    summary = json.loads(Path(result["summary_path"]).read_text(encoding="utf-8"))
    document = Document(result["document_path"])
    assert [paragraph.text for paragraph in document.paragraphs if paragraph.style.name == "Heading 1"] == HEADINGS
    assert "INTERNAL_DRAFT. Не для клиента." in {paragraph.text for paragraph in document.paragraphs}
    return document, summary


def verify_amounts(document, summary):
    paragraphs = {paragraph.text for paragraph in document.paragraphs}
    for label, key in (("Товарный итог", "goods_total"), ("НДС по товарам", "goods_vat"),
                       ("Итог по известным компонентам", "known_total"), ("К оплате", "payable_total")):
        if summary[key] is not None:
            assert f"{label} — {money(summary[key])}" in paragraphs
    if summary["delivery"]["status"] == "confirmed":
        delivery = summary["delivery"]
        assert f"Доставка отдельно — {money(delivery.get('gross', delivery['amount']))}" in paragraphs
    if summary["payable_total"] is None:
        assert "Сумма к оплате требует согласования." in paragraphs
        assert not any(line.startswith("К оплате —") for line in paragraphs)
    table, = document.tables
    for row, line in zip(table.rows[1:], summary["lines"], strict=True):
        assert row.cells[0].text == f"{line['product_name']}\n{line['sku']}"
        for index, key in enumerate(("unit_price", "discount_amount", "vat", "gross"), 2):
            cell = row.cells[index]
            assert cell._tc.xpath("./w:tcPr/w:noWrap")
            assert cell.text.splitlines()[0] == money(line[key]).replace(" ", "\u00a0")


def write_seller_sheet(path):
    with ZipFile(path) as book:
        files = {name: book.read(name) for name in book.namelist()}
    files["xl/workbook.xml"] = files["xl/workbook.xml"].replace(
        b"</sheets>", '<sheet name="Реквизиты КП" sheetId="5" r:id="rId5"/></sheets>'.encode())
    files["xl/_rels/workbook.xml.rels"] = files["xl/_rels/workbook.xml.rels"].replace(
        b"</Relationships>",
        f'<Relationship Id="rId5" Type="{REL}/worksheet" Target="worksheets/s5.xml"/></Relationships>'.encode())
    files["xl/worksheets/s5.xml"] = (
        f'<worksheet xmlns="{NS}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Поле</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Значение</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>Название компании</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>Учебная компания</t></is></c></row>'
        '</sheetData></worksheet>').encode()
    with ZipFile(path, "w") as book:
        for name, value in files.items():
            book.writestr(name, value)


def auto_offer(tmp_path):
    workbook = tmp_path / "profile.xlsx"
    build_book(workbook, 15000)
    write_seller_sheet(workbook)
    request = {"as_of": "2026-12-11", "buyer": "Учебный покупатель",
               "destination": "Москва", "lines": [{"sku": "A", "quantity": 3}]}
    return run_company_profile(tmp_path, json.dumps(request), tmp_path / "output")


def test_auto_profile_template_and_case_link(tmp_path):
    template = Document()
    template.add_paragraph("Шапка учебного шаблона")
    template.add_paragraph("{{ offer_body }}")
    template.add_paragraph("Подвал учебного шаблона")
    source = tmp_path / "template_kp.docx"
    template.save(source)
    (tmp_path / "cases.md").write_text(
        "## [Учебный кейс](https://example.com/case)\nSKU: A\n\n## Чужой кейс\nSKU: B\n", encoding="utf-8")
    before = source.read_bytes()
    document, summary = read_offer(auto_offer(tmp_path))
    verify_amounts(document, summary)
    paragraphs = [paragraph.text for paragraph in document.paragraphs]
    assert paragraphs[0] == "Шапка учебного шаблона"
    assert paragraphs[-1] == "Подвал учебного шаблона"
    assert "Учебная компания" in paragraphs
    assert "Реквизиты не заполнены" not in paragraphs
    assert "{{ offer_body }}" not in paragraphs
    assert any("Учебный кейс" in paragraph and "cases.md, строка 1" in paragraph for paragraph in paragraphs)
    assert not any("Чужой кейс" in paragraph for paragraph in paragraphs)
    assert "https://example.com/case" in {rel.target_ref for rel in document.part.rels.values() if rel.is_external}
    assert source.read_bytes() == before


def test_invalid_profile_template_stops_publication(tmp_path):
    (tmp_path / "template_kp.docx").write_bytes(b"Invalid Word package")
    with pytest.raises(ValueError, match=r"template_kp\.docx не удалось открыть"):
        auto_offer(tmp_path)
    assert not list((tmp_path / "output").iterdir())


def seafood_offer(fixture, tmp_path):
    profile, request, logistics, _ = fixture
    logistics["tariffs"] = []
    rules = {"pricing": {"currency": "RUB"}, "discounts": {"rules": []},
             "seafood_logistics": logistics, "offer_validity_days": 7}
    (profile / "rules.json").write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    return run_company_profile(profile, json.dumps(request), tmp_path / "output")


def test_seafood_amounts_without_delivery(order_files, tmp_path):  # noqa: F811
    document, summary = read_offer(seafood_offer(order_files, tmp_path))
    verify_amounts(document, summary)
    paragraphs = {paragraph.text for paragraph in document.paragraphs}
    assert "Реквизиты не заполнены" in paragraphs
    assert "КП действует до 20 декабря 2026 г." in paragraphs
    assert summary["delivery"]["amount"] is summary["payable_total"] is None


def test_structured_seafood_uses_same_sections_and_preserves_quote(payload, tmp_path):  # noqa: F811
    profile = Path(payload["profile_dir"])
    document, summary = read_offer(run_company_profile(profile, json.dumps(payload), tmp_path / "output"))
    assert f"Товарный итог — {money(summary['calculation']['total'])}" in {p.text for p in document.paragraphs}
    assert document.tables[0].rows[1].cells[-1].text.replace("\u00a0", " ") == money(summary["calculation"]["total"])
    assert "Сумма к оплате требует согласования." in {p.text for p in document.paragraphs}


@pytest.mark.parametrize("kind", ["automobiles", "seafood"])
def test_docx_pdf_amounts_if_converter_is_available(kind, order_files, tmp_path):  # noqa: F811
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    pdftotext = shutil.which("pdftotext")
    if soffice is None or pdftotext is None:
        pytest.skip("Проверка PDF требует LibreOffice и pdftotext")
    result = auto_offer(tmp_path) if kind == "automobiles" else seafood_offer(order_files, tmp_path)
    _, summary = read_offer(result)
    pdf_dir = tmp_path / "pdf"
    pdf_dir.mkdir()
    user_installation = (tmp_path / "libreoffice").as_uri()
    subprocess.run([soffice, f"-env:UserInstallation={user_installation}", "--headless", "--convert-to", "pdf",
                    "--outdir", str(pdf_dir), result["document_path"]],
                   capture_output=True, encoding="utf-8", check=True, timeout=60)
    pdf = pdf_dir / "offer.pdf"
    assert pdf.is_file() and pdf.stat().st_size
    content = subprocess.run([pdftotext, "-layout", "-enc", "UTF-8", str(pdf), "-"],
                             capture_output=True, encoding="utf-8", check=True, timeout=30).stdout
    content = re.sub(r"[^\S\r\n]+", " ", content)
    assert all(heading in content for heading in HEADINGS)
    amounts = [summary["goods_total"], summary["goods_vat"], summary["known_total"],
               summary["payable_total"], summary["delivery"]["amount"]]
    amounts.extend(line[key] for line in summary["lines"] for key in ("unit_price", "discount_amount", "vat", "gross"))
    for value in amounts:
        if value is not None:
            assert money(value) in content
