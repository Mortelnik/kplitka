"""Shared Word layout for all profile-based internal offers."""

import re
from decimal import Decimal
from functools import partial
from urllib.parse import urlsplit
from zipfile import BadZipFile

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.opc.exceptions import PackageNotFoundError
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Pt

from kp_plugin.docgen.corporate import apply_corporate_style, russian_date
from kp_plugin.docgen.summary import profile_cases

SECTIONS = ("Задача клиента", "Предлагаемое решение", "Состав", "Обоснование выбора", "Расчёт", "Известные условия")
UNITS = {"pcs": "шт.", "t": "т", "kg": "кг"}
WIDTHS = (51, 18, 30, 22, 21, 28)
BODY_MARKER = "{{ offer_body }}"


def money_text(value, *, currency="RUB", compact=False):
    number = f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",")
    if compact:
        number = number.removesuffix(",00")
    return f"{number} {'₽' if currency == 'RUB' else currency}"


def product_table(document, rows, amount_text):
    table = document.add_table(rows=1, cols=len(WIDTHS))
    table.style = "Table Grid"
    table.autofit = False
    section = document.sections[-1]
    available_width = section.page_width - section.left_margin - section.right_margin
    widths = [Emu(available_width * part // sum(WIDTHS)) for part in WIDTHS]
    for column, width in zip(table.columns, widths, strict=True):
        column.width = width
    header = table.rows[0]
    header._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    for cell, label in zip(header.cells, ("Наименование", "Кол-во", "Цена за ед.", "Скидка", "НДС", "Итог"), strict=True):
        cell.paragraphs[0].add_run(label).bold = True
    for line in rows:
        row = table.add_row()
        row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
        cells = row.cells
        cells[0].text = f"{line['product_name']}\n{line['sku']}"
        cells[1].text = f"{str(line['quantity']).replace('.', ',')} {UNITS[line['quantity_unit']]}"
        for index, key in enumerate(("unit_price", "discount_amount", "vat", "gross"), 2):
            cell = cells[index]
            cell._tc.get_or_add_tcPr().append(OxmlElement("w:noWrap"))
            amount = line.get(key)
            cell.text = amount_text(amount).replace(" ", "\u00a0") if amount is not None else "Уточняется"
            if index == 2 and amount is not None:
                cell.paragraphs[0].add_run(f"\nза {UNITS[line['unit']]}")
    for row in table.rows:
        for index, (cell, width) in enumerate(zip(row.cells, widths, strict=True)):
            cell.width = width
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.space_before = Pt(3)
                paragraph.paragraph_format.space_after = Pt(3)
                if index:
                    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                for run in paragraph.runs:
                    run.font.size = Pt(9)


def hyperlink(paragraph, text, url):
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), paragraph.part.relate_to(url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True))
    run = OxmlElement("w:r")
    props = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "163A59")
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    props.extend((color, underline))
    value = OxmlElement("w:t")
    value.text = text
    run.extend((props, value))
    link.append(run)
    paragraph._p.append(link)


def add_cases(document, cases):
    for case in cases:
        title = case["title"]
        match = re.fullmatch(r"\[([^\]]+)\]\((https?://\S+)\)", title)
        paragraph = document.add_paragraph("Кейс профиля — ")
        if match and urlsplit(match[2]).hostname:
            hyperlink(paragraph, match[1], match[2])
        else:
            paragraph.add_run(title)
        paragraph.add_run(f" ({case['source_ref']}).")


def add_delivery(document, summary, amount_text):
    delivery = summary["delivery"]
    amount = delivery.get("amount")
    status = delivery["status"]
    if status == "confirmed":
        document.add_paragraph(f"Доставка отдельно — {amount_text(delivery.get('gross', amount))}")
    elif delivery.get("input_amount") is not None:
        document.add_paragraph(f"Ориентир доставки — {amount_text(delivery['input_amount'])}. Тариф требует подтверждения.")
    elif amount is not None:
        document.add_paragraph(f"Ориентир доставки — {amount_text(amount)}. Стоимость требует подтверждения.")
    else:
        document.add_paragraph(f"Доставка — {(delivery.get('reason') or 'стоимость требует согласования').rstrip('.')}.")

    tariff = delivery.get("tariff")
    if tariff and amount is not None:
        units = delivery["billing_units"]
        factor = f"{units} контейнера" if tariff["basis"] == "per_full_container" else "1 заявка"
        document.add_paragraph(f"Доставка — {factor} × {amount_text(tariff['amount'], compact=True)} = {amount_text(amount, compact=True)}")
        if delivery.get("vat") is not None:
            document.add_paragraph(f"НДС по доставке — {amount_text(delivery['vat'])}")
    if amount is not None and status != "confirmed" and delivery.get("reason"):
        document.add_paragraph(delivery["reason"].rstrip(".") + ".")
    if (pickup := summary.get("pickup_tons")) and Decimal(pickup) > 0:
        document.add_paragraph(f"Согласованный самовывоз остатка — {str(pickup).replace('.', ',')} т.")


def add_offer_body(document, summary, profile_dir, task):
    rows = summary.get("lines", ())
    seller = summary.get("seller", {})
    amount_text = partial(money_text, currency=summary.get("currency") or "RUB")
    document.add_heading("Внутренний черновик КП", 0)
    document.add_paragraph("INTERNAL_DRAFT. Не для клиента.")
    document.add_paragraph(seller.get("company") or "Реквизиты не заполнены")
    for field, label in (("phone", "Телефон"), ("email", "Эл. почта")):
        if seller.get(field):
            document.add_paragraph(f"{label} — {seller[field]}")
    if summary.get("buyer"):
        document.add_paragraph(f"Покупатель — {summary['buyer']}")
    for detail in summary.get("buyer_details", ()):
        if detail.strip():
            document.add_paragraph(detail)
    document.add_paragraph(f"Дата расчёта — {russian_date(summary['as_of'])}")

    document.add_heading(SECTIONS[0], 1)
    if task:
        document.add_paragraph(task)
    elif rows:
        document.add_paragraph("Поставка запрошенных позиций в указанных количествах.")
    if summary.get("destination"):
        document.add_paragraph(f"Направление — {summary['destination']}")
    if deadline := summary.get("deliver_by"):
        try:
            deadline = russian_date(deadline)
        except ValueError:
            pass
        document.add_paragraph(f"Запрошенный срок поставки — {deadline}")

    document.add_heading(SECTIONS[1], 1)
    document.add_paragraph("Поставка по спецификации ниже." if rows else "Решение формируется после уточнения заявки.")
    document.add_heading(SECTIONS[2], 1)
    if rows:
        product_table(document, rows, amount_text)
    else:
        document.add_paragraph("Состав поставки уточняется.")

    document.add_heading(SECTIONS[3], 1)
    if rows:
        document.add_paragraph("Позиции сопоставлены с каталогом профиля. Стоимость взята из действующего прайса.")
        cases = summary.get("case_refs")
        add_cases(document, cases if cases is not None else profile_cases(profile_dir, {row["sku"] for row in rows}))
    else:
        document.add_paragraph("Для обоснования нужны подтверждённые позиции и цены.")

    document.add_heading(SECTIONS[4], 1)
    if summary.get("goods_total") is None:
        document.add_paragraph("Стоимость пока не рассчитана.")
    else:
        for label, key in (("Товарный итог", "goods_total"), ("НДС по товарам", "goods_vat"),
                           ("Итог по известным компонентам", "known_total")):
            paragraph = document.add_paragraph(f"{label} — {amount_text(summary[key])}")
            paragraph.paragraph_format.keep_with_next = True
        payable = summary.get("payable_total")
        document.add_paragraph(f"К оплате — {amount_text(payable)}" if payable is not None else "Сумма к оплате требует согласования.")
    if budget := summary.get("budget_overrun"):
        document.add_paragraph(f"Бюджет заявки — {amount_text(budget['limit'])}. Превышение без доставки — {amount_text(budget['excess'])}.")

    document.add_heading(SECTIONS[5], 1)
    add_delivery(document, summary, amount_text)
    expires = summary.get("expires_on")
    document.add_paragraph(f"КП действует до {russian_date(expires)}" if expires else "Срок действия КП требует согласования.")
    for question in summary.get("remaining_questions", ()):
        if question.get("field_path") != "/delivery" and question.get("question_ru"):
            document.add_paragraph(question["question_ru"])
    if person := seller.get("signer"):
        signature = ", ".join(filter(None, (seller.get("title"), person)))
        document.add_paragraph(f"Подпись ____________________  {signature}")


def render_profile_offer(summary, target, profile_dir, *, task=None):
    """Use a profile DOCX for branding and put native Word content at its body marker."""
    template = profile_dir / "template_kp.docx"
    if template.is_file():
        try:
            document = Document(template)
        except (BadZipFile, KeyError, PackageNotFoundError, ValueError) as error:
            raise ValueError("Шаблон профиля template_kp.docx не удалось открыть.") from error
        markers = [paragraph for paragraph in document.paragraphs if paragraph.text.strip() == BODY_MARKER]
        if len(markers) > 1:
            raise ValueError(f"В template_kp.docx допустима одна метка {BODY_MARKER}")
    else:
        document = Document()
        apply_corporate_style(document)
        markers = []
    original = list(document._body._body)
    add_offer_body(document, summary, profile_dir, task)
    if markers:
        marker = markers[0]._p
        for element in list(document._body._body):
            if element not in original:
                marker.addprevious(element)
        marker.getparent().remove(marker)
    document.save(target)
