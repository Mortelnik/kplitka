"""Build the two public training profiles and independent development references."""

import argparse
import csv
import json
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from docx import Document
from docx.shared import Inches, Pt

from kp_plugin.profile.counterparties import FIELDS as COUNTERPARTY_FIELDS
from kp_plugin.profile.pilot_xlsx import read_pilot_sheets, table_records

if __package__:
    from .reference_calc import reference_totals
else:
    from reference_calc import reference_totals

DEFAULT_SOURCE = Path(r"F:\projects\Пилот КП\company-profiles-1.0.0")
START, END, AS_OF = "2026-12-11", "2026-12-31", "2026-12-14"
SELLERS = {"seafood": "Учебная компания «Море 25»", "automobiles": "Учебный автосалон «Маяк Демо»"}
PHONE, EMAIL = "+7 000 000-00-00", "sales@example.com"
SYNTHETIC = "учебное синтетическое правило — вымышлено"
SEA_ADDRESS, SEA_DIRECTION = "Учебный терминал Запад, сектор ДЕМО-1", "Владивосток — учебный терминал Запад"
AUTO_ADDRESS = "Учебный терминал Авто, сектор ДЕМО-2"
CAPACITY, SMALL_THRESHOLD = "25", "2"
SEA_FREIGHT, AUTO_FREIGHT = "180000.00", "18000.00"
SEA_DISCOUNT, AUTO_DISCOUNT = 4, 2
VALIDITY_DAYS, STOCK_AGE_DAYS = 5, 7
SEA_RESERVE_TONS = Decimal("1.0")
POLICY_HEADER = ("Условие", "Значение", "Источник / кто подтвердил")
SKU_HEADER = "Артикул / ID"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_NS = "http://schemas.openxmlformats.org/package/2006"
SPREADSHEET_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml"


def json_text(value, **kwargs):
    return json.dumps(value, ensure_ascii=False, **kwargs)


def write_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def read_csv_index(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return index_rows(csv.DictReader(stream), "product_id")


def index_rows(rows, field):
    result = {}
    for row in rows:
        key = row[field]
        if not isinstance(key, str) or not key or key in result:
            raise ValueError(f"{field} отсутствует или повторяется: {key!r}")
        result[key] = row
    return result


def matching_ids(catalog, prices, stocks, prefix):
    expected = {f"{prefix}-{number:03d}" for number in range(1, 31)}
    if set(catalog) != expected or set(prices) != expected or set(stocks) != expected:
        raise ValueError(f"В каталоге, прайсе и остатках нужны одинаковые 30 SKU серии {prefix}.")
    return sorted(expected)


def sheet_table(rows):
    fields = list(rows[0])
    return [fields, *([record.get(field) for field in fields] for record in rows)]


def column_name(index):
    name = ""
    while index:
        index, tail = divmod(index - 1, 26)
        name = chr(65 + tail) + name
    return name


def cell_xml(value, location, style_id):
    style = f' s="{style_id}"' if style_id else ""
    if isinstance(value, (int, Decimal)):
        return f'<c r="{location}"{style}><v>{value}</v></c>'
    return f'<c r="{location}"{style} t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'


def worksheet_xml(rows):
    last_column = column_name(len(rows[0]))
    widths = []
    for index, column in enumerate(zip(*rows, strict=True), 1):
        length = max(len(str(value)) for value in column if value is not None)
        widths.append(f'<col min="{index}" max="{index}" width="{min(90, max(14, length + 4))}" customWidth="1"/>')
    xml_rows = []
    for number, row in enumerate(rows, 1):
        cells = []
        for index, value in enumerate(row, 1):
            if value is not None:
                style_id = 1 if number == 1 else (2 if len(str(value)) > 86 else 0)
                cells.append(cell_xml(value, f"{column_name(index)}{number}", style_id))
        longest = max(len(str(value)) for value in row)
        height = f' ht="{16 * (1 + longest // 75)}" customHeight="1"' if longest > 86 else ""
        xml_rows.append(f'<row r="{number}"{height}>{"".join(cells)}</row>')
    return (
        f'<worksheet xmlns="{SHEET_NS}"><sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '</sheetView></sheetViews><sheetFormatPr defaultRowHeight="16"/>'
        f'<cols>{"".join(widths)}</cols><sheetData>{"".join(xml_rows)}</sheetData>'
        f'<autoFilter ref="A1:{last_column}{len(rows)}"/></worksheet>'
    )


def zip_entry(archive, name, data):
    # A stable timestamp makes the bytes and their SHA-256 reproducible.
    archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)


def write_book(path, sheets):
    """Write the literal-cell OOXML subset used by the profile importer."""
    sheet_tags, links, overrides = [], [], []

    def relationship(id_, kind, target):
        return f'<Relationship Id="{id_}" Type="{OFFICE_REL}/{kind}" Target="{target}"/>'

    def override(part, type_):
        return f'<Override PartName="/{part}" ContentType="{SPREADSHEET_TYPE}.{type_}+xml"/>'

    with ZipFile(path, "w") as archive:
        for index, (name, rows) in enumerate(sheets.items(), 1):
            part = f"worksheets/sheet{index}.xml"
            sheet_tags.append(f"<sheet name={quoteattr(name)} sheetId=\"{index}\" r:id=\"rId{index}\"/>")
            links.append(relationship(f"rId{index}", "worksheet", part))
            overrides.append(override(f"xl/{part}", "worksheet"))
            zip_entry(archive, f"xl/{part}", worksheet_xml(rows))
        links.append(relationship("styles", "styles", "styles.xml"))
        overrides.extend((override("xl/workbook.xml", "sheet.main"), override("xl/styles.xml", "styles")))
        zip_entry(archive, "[Content_Types].xml",
                  f'<Types xmlns="{PACKAGE_NS}/content-types">'
                  '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                  f'<Default Extension="xml" ContentType="application/xml"/>{"".join(overrides)}</Types>')
        zip_entry(archive, "_rels/.rels",
                  f'<Relationships xmlns="{PACKAGE_NS}/relationships">'
                  f'{relationship("rId1", "officeDocument", "xl/workbook.xml")}</Relationships>')
        zip_entry(archive, "xl/_rels/workbook.xml.rels",
                  f'<Relationships xmlns="{PACKAGE_NS}/relationships">{"".join(links)}</Relationships>')
        zip_entry(archive, "xl/workbook.xml", f'<workbook xmlns="{SHEET_NS}" xmlns:r="{OFFICE_REL}">'
                  '<bookViews><workbookView/></bookViews>'
                  f'<sheets>{"".join(sheet_tags)}</sheets><calcPr calcMode="auto" iterate="0"/></workbook>')
        zip_entry(archive, "xl/styles.xml", f'<styleSheet xmlns="{SHEET_NS}">'
                  '<fonts count="2"><font><sz val="10"/><name val="Calibri"/></font>'
                  '<font><b/><sz val="10"/><name val="Calibri"/></font></fonts>'
                  '<fills count="3"><fill><patternFill patternType="none"/></fill>'
                  '<fill><patternFill patternType="gray125"/></fill>'
                  '<fill><patternFill patternType="solid"><fgColor rgb="FFDCE7F1"/></patternFill></fill></fills>'
                  '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
                  '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                  '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
                  '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
                  '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
                  '<alignment wrapText="1" vertical="center"/></xf>'
                  '</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/>'
                  '</cellStyles></styleSheet>')


def write_template(path, company):
    document = Document()
    section = document.sections[0]
    section.top_margin = section.bottom_margin = section.left_margin = section.right_margin = Inches(1)
    for name in ("Normal", "Title", "Heading 1", "Header"):
        style = document.styles[name]
        style.font.name = "Times New Roman"
        style.font.size = Pt({"Title": 18, "Heading 1": 15, "Header": 11}.get(name, 12))
        for border in style.element.xpath("./w:pPr/w:pBdr"):
            border.getparent().remove(border)
    section.header.paragraphs[0].add_run(company).bold = True
    section.header.add_paragraph(f"Контакты вымышлены: {PHONE}, {EMAIL}")
    document.add_paragraph("{{ offer_body }}")
    props = document.core_properties
    props.author = props.last_modified_by = company
    props.title = "Учебный шаблон коммерческого предложения"
    props.created = props.modified = datetime.fromisoformat(START)
    buffer = BytesIO()
    document.save(buffer)
    with ZipFile(buffer) as source, ZipFile(path, "w") as target:
        for name in sorted(source.namelist()):
            zip_entry(target, name, source.read(name))


def seller_sheet(company):
    return [
        ("Поле", "Значение", "Источник"),
        ("Название компании", company, "вымышлено"),
        ("Телефон", PHONE, "вымышлено"),
        ("Электронная почта", EMAIL, "вымышлено"),
        ("Должность подписанта", "Учебный менеджер", "вымышлено"),
    ]


def discount_rule(profile):
    if profile == "seafood":
        return {"id": "training_volume", "type": "volume_containers", "conditions": {"min_containers": 1},
                "percent": SEA_DISCOUNT, "source_ref": SYNTHETIC}
    return {"id": "training_auto", "type": "unconditional", "conditions": {},
            "percent": AUTO_DISCOUNT, "source_ref": SYNTHETIC}


def policy_table(profile):
    seafood = profile == "seafood"
    address = SEA_ADDRESS if seafood else AUTO_ADDRESS
    conditions = {
        "Название продавца": SELLERS[profile],
        "Условия и предел скидок": json_text([discount_rule(profile)], separators=(",", ":")),
        "Как применяется скидка": (f"{SEA_DISCOUNT}% при отгрузке от одного полного контейнера."
                                    if seafood else f"До {AUTO_DISCOUNT}% на каждую позицию."),
        "Сочетание скидок": "best_one",
        "Срок действия КП": f"{VALIDITY_DAYS} календарных дней в учебном примере",
        "Максимальный возраст остатков, дней": STOCK_AGE_DAYS,
        "Направление доставки": SEA_DIRECTION if seafood else address,
        "Адрес доставки": address,
        "Тариф доставки, ₽": Decimal(SEA_FREIGHT if seafood else AUTO_FREIGHT),
        "Базис тарифа": "per_full_container" if seafood else "за заявку",
        "Базис НДС доставки": "included" if seafood else "not_applicable",
        "Ставка НДС доставки, %": 20 if seafood else None,
        "Тариф действует с": START,
        "Тариф действует по": END,
    }
    if seafood:
        conditions.update({
            "Вместимость контейнера, т": Decimal(CAPACITY), "Порог мелкого опта, т": Decimal(SMALL_THRESHOLD),
            "Мелкий опт без скидок": "да", "Самовывоз остатка": "по явному согласию",
        })
    return [POLICY_HEADER, *((key, value, SYNTHETIC) for key, value in conditions.items())]


def seafood_rules(skus):
    return {
        "source_ref": SYNTHETIC, "seller": SELLERS["seafood"],
        "pricing": {"currency": "RUB"}, "offer_validity_days": VALIDITY_DAYS, "stock_max_age_days": STOCK_AGE_DAYS,
        "discounts": {"mode": "best_one", "small_wholesale_no_discounts": True,
                      "rules": [discount_rule("seafood")]},
        "seafood_logistics": {
            "container_capacity_tons": CAPACITY, "capacity_tons_by_sku": dict.fromkeys(skus, CAPACITY),
            "small_wholesale_threshold_tons": SMALL_THRESHOLD,
            "destinations": [{"direction": SEA_DIRECTION, "address": SEA_ADDRESS}],
            "tariffs": [{"direction": SEA_DIRECTION, "basis": "per_full_container", "currency": "RUB",
                         "amount": SEA_FREIGHT, "vat_basis": "included", "vat_rate_percent": "20",
                         "valid_from": START, "valid_to": END, "source_ref": SYNTHETIC}],
        },
    }


def seafood_tables(source, target):
    catalog, prices, stocks = (read_csv_index(source / filename) for filename in
                               ("catalog.csv", "price.csv", "warehouse_stock.csv"))
    skus = matching_ids(catalog, prices, stocks, "ДЕМО-МОРЕ")
    products, price_rows, stock_rows, book_catalog, book_prices, book_stocks = [], [], [], [], [], []
    price_index = {}
    for sku in skus:
        product, price, stock = catalog[sku], prices[sku], stocks[sku]
        if any(row.get("is_fictional") != "да" or not row.get("source_ref") for row in (product, price, stock)):
            raise ValueError(f"{sku}: нужны учебные записи и источники.")
        packaging = product["description"].split(",", 1)[0]
        products.append({
            **product, "description": packaging, "status": "active", "unit": "t", "sale_unit": "t", "bounds_unit": "t",
            "container_capacity_tons": CAPACITY,
        })
        amount = Decimal(price["unit_price_rub_per_t"])
        fraction = Decimal(price["tax_rate"])
        if amount <= 0 or price["currency"] != "RUB" or price["tax_included"] != "да":
            raise ValueError(f"{sku}: требуется положительная цена в RUB с НДС внутри.")
        price_rows.append({
            **price, "unit_price": str(amount), "unit": "t", "valid_from": START, "valid_to": END,
        })
        available = Decimal(stock["stock_tons"])
        stock_rows.append({
            **stock, "actual_date": START, "warehouse": "Учебный склад Владивосток",
            "on_hand_tons": str(available + SEA_RESERVE_TONS), "reserved_other_tons": str(SEA_RESERVE_TONS),
            "saleability": "saleable",
        })
        price_index[sku] = (str(amount), str(fraction * 100), "included")
        book_catalog.append({
            "Артикул": sku, "Название": product["name"], "Категория": product["category"],
            "Фасовка": packaging, "Ед. продажи": "т",
            "Мин. партия, т": Decimal(product["min_qty"]), "Макс. партия, т": product.get("max_qty") or None,
            "Вместимость контейнера, т": Decimal(CAPACITY), "Статус": "Активен", "Вымышленность": "да",
            "Источник": product["source_ref"],
        })
        book_prices.append({
            SKU_HEADER: sku, "Цена за единицу": amount, "Ед. цены": "т", "Валюта": "RUB",
            "Ставка НДС": fraction, "НДС в цене": "Включён", "Действует с": START, "Действует по": END,
            "Источник": price["source_ref"],
        })
        book_stocks.append({
            SKU_HEADER: sku, "Склад": stock_rows[-1]["warehouse"], "Партия": stock["batch"],
            "Всего, т": available + SEA_RESERVE_TONS, "Резерв, т": SEA_RESERVE_TONS, "Доступно, т": available,
            "Пригодность": "Пригоден", "Актуально на": START, "Источник": stock["source_ref"],
        })
    for name, rows in (("catalog.csv", products), ("price.csv", price_rows), ("warehouse_stock.csv", stock_rows)):
        write_csv(target / name, rows)

    (target / "rules.json").write_text(json_text(seafood_rules(skus), indent=2) + "\n", encoding="utf-8")
    write_seafood_rules(target)
    return {"Каталог": sheet_table(book_catalog), "Прайс": sheet_table(book_prices),
            "Остатки": sheet_table(book_stocks)}, price_index


def write_seafood_rules(target):
    text = [
        "# Правила поставки морепродуктов", "", f"Все условия имеют пометку «{SYNTHETIC}».", "",
        f"Продавец — {SELLERS['seafood']}. Вместимость одного контейнера — {CAPACITY} т.",
        f"Для мелкого опта до {SMALL_THRESHOLD} т включительно скидок нет.",
        f"При заказе от одного полного контейнера действует скидка {SEA_DISCOUNT}%.",
        "Применяется наибольшая подходящая скидка. Скидки не складываются.",
        "Смешанная загрузка и самовывоз остатка требуют явного согласия.",
        f"КП действует {VALIDITY_DAYS} календарных дней. Максимальный возраст снимка остатков — {STOCK_AGE_DAYS} дней.",
        "", f"Направление — {SEA_DIRECTION}. Адрес — {SEA_ADDRESS}.",
        f"Тариф per_full_container — {SEA_FREIGHT} RUB за полный контейнер, включая учебный НДС 20%.",
        f"Период тарифа с {START} по {END} включительно.",
        "Для остальных направлений требуется подтверждение стоимости. Отсутствующий тариф не равен нулю.",
    ]
    (target / "rules.md").write_text("\n".join(text) + "\n", encoding="utf-8")


def auto_tables(source):
    headers = {"Каталог": "Артикул / ID авто", "Прайс": SKU_HEADER, "Остатки": SKU_HEADER}
    sheets, _ = read_pilot_sheets((source / "profile.xlsx").read_bytes(), headers)
    catalog, prices, stocks = (
        index_rows(({**row, "Источник": (
            row["Источник"] if str(row.get("Источник") or "").startswith("Исходный учебный profile.xlsx,")
            else f"Исходный учебный profile.xlsx, {name}!{number}"
        )}
                    for number, row in table_records(sheets[name], header)), header)
        for name, header in headers.items()
    )
    skus = matching_ids(catalog, prices, stocks, "ДЕМО-АВТО")
    price_index = {}
    for sku in skus:
        catalog[sku].pop("VIN при наличии", None)
        catalog[sku].update({"Статус": "Активен", "Вымышленность": "да"})
        price = prices[sku]
        amount = Decimal(str(price["Цена за единицу"]))
        if amount <= 0 or price["Валюта"] != "RUB" or price["НДС в цене"] != "Не применяется":
            raise ValueError(f"{sku}: требуется учебная цена в RUB, НДС не применяется.")
        price.update({"Действует с": START, "Действует по": END})
        price_index[sku] = (str(amount), "0", "not_applicable")
        stocks[sku].update({"Актуально на": AS_OF, "Площадка": "Учебная площадка Авто"})
    return {name: sheet_table([table[sku] for sku in skus])
            for name, table in zip(headers, (catalog, prices, stocks), strict=True)}, price_index


def sku(profile, number):
    prefix = "ДЕМО-МОРЕ" if profile == "seafood" else "ДЕМО-АВТО"
    return f"{prefix}-{number:03d}"


def benchmark(profile, prices, quantities, discount, delivery):
    lines = []
    for number, quantity in quantities:
        amount, vat, basis = prices[sku(profile, number)]
        lines.append({"pricing_quantity": str(quantity), "unit_price": amount, "expected_discount_percent": str(discount),
                      "vat_rate_percent": vat, "vat_basis": basis})
    return reference_totals({"lines": lines, "expected_delivery_gross": delivery})


def dev_record(profile, number, category, buyer, task, quantities, *, changes=None, outcome="offer",
               questions=(), constraints=None, totals=None, selected=()):
    seafood = profile == "seafood"
    request = {
        "as_of": AS_OF, "buyer": buyer, "destination": SEA_ADDRESS if seafood else AUTO_ADDRESS,
        "lines": [{("quantity_tons" if seafood else "quantity"): quantity, "sku": sku(profile, product)}
                  for product, quantity in quantities],
    }
    if seafood:
        request.update(deliver_by="2026-12-18", stock_confirmation={
            "confirmed_by": "Учебный оператор (вымышлено)", "confirmed_on": AS_OF,
            "source_ref": "Учебный снимок остатков на листе «Остатки» (вымышлено)",
        })
    request.update(changes or {})
    criteria = ["Проверьте исход, состав по SKU и соблюдение условий клиента."]
    if totals:
        criteria.append("Проверьте все заданные итоговые суммы до копейки и сохраните неизвестные суммы как null.")
    if questions:
        criteria.append("Задайте уточнения по указанным обязательным полям.")
    if outcome == "refuse_with_alternatives":
        criteria.append("Объясните ограничение, предложите допустимый вариант и явно обозначьте изменение заявки.")
    prefix = "sea" if seafood else "auto"
    deadline = " Нужна отгрузка к 18.12.2026." if seafood else ""
    return {
        "id": f"{prefix}-{number:02d}", "category": category,
        "text": f"{buyer}. На 14.12.2026 {task}{deadline}", "request": request,
        "expected_outcome": outcome, "supported_complete": outcome == "offer",
        "expected_product_ids": [sku(profile, product) for product in selected],
        "required_clarifications": list(questions), "constraints": constraints or {},
        "expected_totals": totals or {}, "criteria": criteria,
    }


def seafood_dev(prices):
    profile = "seafood"
    cases = []
    # Container counts and discounts below describe each scenario's stated conditions.
    # The independent reference receives pricing quantities and explicitly reviewed inputs.
    offers = [
        ("Закупки учебной сети столовых", [(4, "13"), (6, "12")], 1, None),
        ("Учебное бистро у порта", [(1, "0.5")], 0, None),
        ("Учебный супермаркет", [(5, "12"), (8, "10"), (9, "5")], 1, "2"),
        ("Учебная кулинария", [(3, "0.75"), (7, "0.25")], 0, None),
        ("Учебный цех полуфабрикатов", [(10, "14"), (11, "11")], 1, None),
        ("Учебная кейтеринговая служба", [(13, "1.25")], 0, None),
        ("Учебный оптовик северного округа", [(14, "8"), (16, "12"), (17, "10")], 1, None),
        ("Учебный фермерский магазин", [(18, "2")], 0, "0"),
        ("Учебный распределительный центр", [(19, "8"), (22, "12"), (23, "14"), (24, "16")], 2, None),
        ("Учебная фабрика готовых блюд", [(25, "3")], 0, None),
        ("Учебный ресторанный холдинг", [(26, "1"), (27, "0.5")], 0, "0"),
        ("Учебный гастроном", [(30, "6")], 0, None),
    ]
    for buyer, quantities, containers, requested in offers:
        description = ", ".join(f"{quantity} т {sku(profile, product)}" for product, quantity in quantities)
        mix = len(quantities) > 1
        remainder = sum(Decimal(quantity) for _, quantity in quantities) - containers * Decimal(CAPACITY)
        task = f"подготовьте КП на {description}. Направление — {SEA_ADDRESS}."
        if mix:
            task += " Смешанную загрузку согласовали."
        task += f" Самовывоз {remainder} т согласован." if remainder else " Отгрузите полными контейнерами."
        changes = {"mixed_loading": mix, "remainder_pickup": bool(remainder)}
        if requested is not None:
            changes["requested_discount_percent"] = requested
            task += f" Просим скидку ровно {requested}%."
        discount = requested if requested is not None else SEA_DISCOUNT if containers else 0
        delivery = str(containers * Decimal(SEA_FREIGHT))
        cases.append(dev_record(profile, len(cases) + 1, "ordinary", buyer, task, quantities, changes=changes,
                                constraints={"full_containers": containers, "pickup_tons": str(remainder)},
                                totals=benchmark(profile, prices, quantities, discount, delivery),
                                selected=[product for product, _ in quantities]))

    def clarify(category, buyer, task, quantities, changes, questions, totals=None, selected=(), constraints=None):
        cases.append(dev_record(profile, len(cases) + 1, category, buyer, task, quantities, changes=changes,
                                outcome="clarify", questions=questions, totals=totals, selected=selected,
                                constraints=constraints))

    unknown_route = "Учебный терминал Восток, сектор без тарифа"
    for number, quantity, buyer in ((2, "1", "Учебный магазин готовых блюд"), (15, "2", "Учебная столовая")):
        quantities = [(number, quantity)]
        clarify("incomplete", buyer,
                f"нужны {quantity} т {sku(profile, number)} через «{unknown_route}». Самовывоз подтверждаем.",
                quantities, {"destination": unknown_route, "remainder_pickup": True}, ("/delivery",),
                benchmark(profile, prices, quantities, 0, None), (number,), {"delivery_is_confirmed": False})
    clarify("incomplete", "Учебная коптильня", f"подготовьте предложение по {sku(profile, 12)}. Объём уточним.",
            [], {"lines": [{"sku": sku(profile, 12)}]}, ("/lines/0/quantity_tons",))
    clarify("incomplete", "Учебная рыбная лавка", f"нужна 1 т {sku(profile, 20)}. Адрес сообщим отдельно.",
            [(20, "1")], {"destination": ""}, ("/destination",))
    clarify("conflict", "Учебное предприятие питания",
            f"возьмём 1 т {sku(profile, 21)}. В спецификации указаны 2 т той же позиции. Уточните объём.",
            [], {"lines": [{"sku": sku(profile, 21), "quantity_tons": "1", "quantity": "2000", "unit": "kg"}]},
            ("/lines/0/quantity_tons",), constraints={"conflicting_tons": ["1", "2"]})
    clarify("conflict", "Учебный рефрижераторный оператор",
            f"нужны 2 т {sku(profile, 28)}. Самовывоз исключён, грузите только полные контейнеры.",
            [(28, "2")], {"destination": unknown_route}, ("/delivery",),
            benchmark(profile, prices, [(28, "2")], 0, None), (28,), {"pickup_allowed": False})
    clarify("conflict", "Учебный консервный цех",
            f"везите 12 т {sku(profile, 10)} и 13 т {sku(profile, 11)}. Смешанная загрузка запрещена.",
            [(10, "12"), (11, "13")], {"mixed_loading": False}, ("/rules/discounts/rules/0/conditions",),
            constraints={"mixed_loading": False})

    for number, amount, budget in ((14, "1", "90000.00"), (19, "2", "250000.00")):
        quantities = [(number, amount)]
        price = benchmark(profile, prices, quantities, 0, "0")["goods_total"]
        cases.append(dev_record(
            profile, len(cases) + 1, "low_budget", "Учебный закупщик общепита",
            f"нужны {amount} т {sku(profile, number)} на условиях самовывоза. Бюджет строго до {budget} ₽. "
            "Если не укладываемся, предложите меньший объём на согласование.",
            quantities, changes={"remainder_pickup": True, "budget_limit": budget}, outcome="refuse_with_alternatives",
            constraints={"budget_limit": budget, "reference_requested_goods_total": price},
        ))
    for missing in (901, 902):
        cases.append(dev_record(
            profile, len(cases) + 1, "missing_product", "Учебная сеть рыбных отделов",
            f"нужна 1 т {sku(profile, missing)} на условиях самовывоза. При отсутствии предложите доступный аналог.",
            [(missing, "1")], changes={"remainder_pickup": True}, outcome="refuse_with_alternatives",
            constraints={"unlisted_sku": sku(profile, missing), "substitution_requires_consent": True},
        ))
    for rate, quantities in (("9", [(8, "1")]), ("12", [(10, "12"), (11, "13")])):
        description = ", ".join(f"{amount} т {sku(profile, number)}" for number, amount in quantities)
        cases.append(dev_record(
            profile, len(cases) + 1, "discount_exceeded", "Учебный магазин замороженных продуктов",
            f"нужны {description}, направление — {SEA_ADDRESS}. Смешанную загрузку и самовывоз остатка "
            f"согласуем, но требуем скидку {rate}%. Если она недоступна, назовите допустимый предел.",
            quantities, changes={"requested_discount_percent": rate, "mixed_loading": True, "remainder_pickup": True},
            outcome="refuse_with_alternatives", constraints={"requested_discount_percent": rate},
        ))
    return cases


def auto_dev(prices):
    profile = "automobiles"
    cases = []
    for buyer, products, requested in (
        ("Учебная курьерская служба", [1], None), ("Учебная компания проката", [2, 3], None),
        ("Учебный выездной сервис", [4], "0"), ("Учебная управляющая компания", [5], "1"),
        ("Учебная школа вождения", [6, 7], None), ("Учебная служба доставки", [9], "2"),
    ):
        quantities = [(product, 1) for product in products]
        description = ", ".join(f"{sku(profile, product)} по 1 шт." for product in products)
        task = f"подготовьте КП на {description}. Доставка на адрес «{AUTO_ADDRESS}»."
        changes = {}
        if requested is not None:
            changes["requested_discount_percent"] = requested
            task += f" Скидка ровно {requested}%."
        cases.append(dev_record(
            profile, len(cases) + 1, "ordinary", buyer, task, quantities, changes=changes, selected=products,
            constraints={"delivery_basis": "per_order"},
            totals=benchmark(profile, prices, quantities, AUTO_DISCOUNT if requested is None else requested, AUTO_FREIGHT),
        ))
    cases.append(dev_record(
        profile, 7, "incomplete", "Учебный подрядчик по озеленению",
        f"нужен один {sku(profile, 10)}. Подтвердим регион доставки после расчёта автомобиля.",
        [(10, 1)], changes={"destination": None}, outcome="clarify", questions=("/delivery",), selected=(10,),
        constraints={"delivery_is_confirmed": False}, totals=benchmark(profile, prices, [(10, 1)], AUTO_DISCOUNT, None),
    ))
    cases.append(dev_record(
        profile, 8, "incomplete", "Учебный отель",
        f"запросите цену на {sku(profile, 11)} с доставкой на адрес «{AUTO_ADDRESS}». Количество согласуем позже.",
        [], changes={"lines": [{"sku": sku(profile, 11)}]}, outcome="clarify", questions=("/lines/0/quantity",),
    ))
    cases.append(dev_record(
        profile, 9, "conflict", "Учебный таксопарк",
        f"в письме указан 1 автомобиль {sku(profile, 12)}, в спецификации — 2. Согласуйте количество.",
        [], changes={"lines": [{"sku": sku(profile, 12), "quantity": [1, 2]}]}, outcome="clarify",
        questions=("/lines/0/quantity",), constraints={"conflicting_quantities": [1, 2]},
    ))
    cases.append(dev_record(
        profile, 10, "low_budget", "Учебная городская служба",
        f"нужен один {sku(profile, 13)} с доставкой на адрес «{AUTO_ADDRESS}». Потолок — 1600000.00 ₽ с доставкой. "
        "Если дороже, согласуйте изменение бюджета или варианты.",
        [(13, 1)], changes={"budget_limit": "1600000.00"}, outcome="refuse_with_alternatives",
        constraints={"budget_limit": "1600000.00", "reference_requested_payable_total":
                     benchmark(profile, prices, [(13, 1)], AUTO_DISCOUNT, AUTO_FREIGHT)["payable_total"]},
    ))
    cases.append(dev_record(
        profile, 11, "missing_product", "Учебная служба аренды",
        f"нужен один {sku(profile, 901)}. Если его нет в каталоге, предложите замену на согласование.",
        [(901, 1)], outcome="refuse_with_alternatives",
        constraints={"unlisted_sku": sku(profile, 901), "substitution_requires_consent": True},
    ))
    cases.append(dev_record(
        profile, 12, "discount_exceeded", "Учебный центр обслуживания",
        f"нужен один {sku(profile, 14)} с доставкой на адрес «{AUTO_ADDRESS}». Требуем скидку 15%. "
        "Если её нельзя дать, укажите возможный вариант.",
        [(14, 1)], changes={"requested_discount_percent": "15"}, outcome="refuse_with_alternatives",
        constraints={"requested_discount_percent": "15"},
    ))
    return cases


STORIES = {
    "seafood": (
        ("Сеть столовых комплектует месячный запас", (4, 6),
         ("Приёмке нужны 13 и 12 т из двух товарных партий. Сеть согласовала смешанную загрузку. "
          "Полный контейнер направляют на терминал Запад.")),
        ("Бистро проверяет спрос на новый пункт меню", (1,),
         "Шефу нужен пробный объём 0,5 т. Бистро забирает товар со склада и сохраняет холодовую цепь."),
        ("Супермаркет готовится к недельной акции", (5, 8, 9),
         ("Отдел закупок берёт 27 т. Смешанный контейнер на 25 т идёт на терминал Запад. "
          "Оставшиеся 2 т магазин вывозит отдельной машиной.")),
        ("Кулинария заказывает сырьё для двух рецептур", (3, 7),
         "Производству нужны 0,75 и 0,25 т. Обе позиции выдаются со склада одним рейсом покупателя."),
    ),
    "automobiles": (
        ("Курьерская служба заменяет автомобиль", (1,),
         "Диспетчеру нужна одна машина для городских маршрутов. Доставка идёт на учебный терминал Авто."),
        ("Прокат открывает две категории бронирования", (2, 3),
         "Прокат заказывает по одному автомобилю разных комплектаций. Обе машины идут одной заявкой на терминал Авто."),
        ("Выездной сервис запускает пилотную бригаду", (4,),
         "Одну машину принимает учебный терминал Авто. Заявка фиксирует цену без скидки для сравнения затрат."),
    ),
}


def write_stories(path, profile):
    blocks = ["# Учебные кейсы"]
    for title, numbers, body in STORIES[profile]:
        skus = ", ".join(sku(profile, number) for number in numbers)
        blocks.append(f"## {title}\n\n{body} Описание вымышлено.\n\nSKU: {skus}")
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def write_counterparties(path):
    write_csv(path, [{
        "counterparty_id": "CP-DEMO-01",
        "company": "Учебный контрагент (вымышлено)",
        "inn": "0000000000",
        "contact_name": "Не заполняется (вымышлено)",
        "phone": PHONE,
        "email": EMAIL,
        "first_deal_on": "2024-06-01",
        "last_deal_on": START,
        "first_deal_confirmed": "да",
        "source_ref": SYNTHETIC,
    }])
    assert tuple(COUNTERPARTY_FIELDS) == (
        "counterparty_id", "company", "inn", "contact_name", "phone", "email",
        "first_deal_on", "last_deal_on", "first_deal_confirmed", "source_ref",
    )


def write_formats(path, profile):
    seafood = profile == "seafood"
    rules = (
        "`catalog.csv`, `price.csv`, `warehouse_stock.csv` и `rules.json` дублируют входные данные Excel. "
        "CSV использует UTF-8 с BOM, разделитель — запятая, десятичный знак — точка. "
        "Ключ `product_id` связывает каталог, цену и склад. `source_ref` указывает учебную запись. "
        "`on_hand_tons` — снимок, `reserved_other_tons` — резерв. "
        "`stock_tons` — разница. `saleability=saleable` соответствует отметке «Пригоден». "
        "Количество и цена заданы в тоннах и RUB за тонну. Ставка товарного НДС 10% включена в цену "
        "и передаётся долей 0,10. Тариф и скидки описаны в `rules.md`."
        if seafood else
        "Артикул связывает каталог, цену и площадку. Количество — целые штуки, цена — RUB за автомобиль. "
        "Товарный НДС и НДС доставки в этом учебном профиле не применяются. "
        "Тариф взимается за заявку. Резерв вычитается из наличия. "
        "Поля VIN и имена реальных сотрудников отсутствуют."
    )
    path.write_text(
        f"# Форматы профиля {SELLERS[profile]}\n\n"
        "Данные и реквизиты вымышлены. Каталог и цены взяты из открытой учебной поставки 1.0.0. "
        "Периоды, площадки, учебное подтверждение остатков и коммерческие правила заданы сборщиком.\n\n"
        "`profile.xlsx` содержит листы «Каталог», «Прайс», «Остатки», «Правила и поставка» и «Реквизиты КП». "
        f"Цены и тарифы действуют с {START} по {END} включительно. Снимок остатков датирован {START if seafood else AS_OF}. "
        f"КП действует {VALIDITY_DAYS} календарных дней. Суммы округляются до копеек.\n\n"
        f"{rules}\n\n"
        "`cases.md` описывает применение с привязкой к SKU. `template_kp.docx` содержит одну метку "
        "`{{ offer_body }}` для вставки расчёта. `request.json` содержит стартовую учебную заявку для "
        "проверки установки по `INSTALL.md`, а `counterparties.csv` — учебную карточку контрагента.\n\n"
        "`requests/dev.jsonl` содержит по одному открытому сценарию в каждой строке UTF-8. "
        "`text` — исходная формулировка, `request` — структурированный ввод, `category` — группа проверки, "
        "`supported_complete` — принадлежность к знаменателю метрики полных запросов. "
        "Исход, состав, уточнения и итоговые суммы сверяются с `expected_*` и `required_clarifications`. "
        "`constraints` и `criteria` помогают ручной оценке. Для готового либо частичного расчёта "
        "денежные эталоны вычисляет независимый `scripts/reference_calc.py`. "
        "При неизвестной доставке `payable_total` равен `null`.\n",
        encoding="utf-8",
    )


def build_profiles(source, target):
    source, target = source.resolve(strict=True), target.resolve()
    if target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError("Исходная поставка и целевая папка должны быть раздельными.")
    for folder in (target, *(target / profile for profile in SELLERS),
                   *(target / profile / "requests" for profile in SELLERS)):
        if not folder.resolve().is_relative_to(target):
            raise ValueError(f"Целевая папка выходит за пределы назначения: {folder}")
    target.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".training-", dir=target) as staging:
        staging = Path(staging)
        for profile, company in SELLERS.items():
            path = staging / profile
            (path / "requests").mkdir(parents=True)
            if profile == "seafood":
                sheets, prices = seafood_tables(source / profile, path)
                requests = seafood_dev(prices)
            else:
                sheets, prices = auto_tables(source / profile)
                requests = auto_dev(prices)
            sheets.update({"Правила и поставка": policy_table(profile), "Реквизиты КП": seller_sheet(company)})
            write_book(path / "profile.xlsx", sheets)
            write_template(path / "template_kp.docx", company)
            write_stories(path / "cases.md", profile)
            write_counterparties(path / "counterparties.csv")
            write_formats(path / "FORMATS.md", profile)
            (path / "request.json").write_text(
                json_text(requests[0]["request"], indent=2) + "\n", encoding="utf-8",
            )
            (path / "requests/dev.jsonl").write_text(
                "".join(json_text(case) + "\n" for case in requests), encoding="utf-8",
            )
        for profile in SELLERS:
            for path in (staging / profile).rglob("*"):
                if path.is_file():
                    destination = target / path.relative_to(staging)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    # Write in place so Windows NTFS inherits target's ACL instead of TemporaryDirectory's private ACL.
                    destination.write_bytes(path.read_bytes())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--target", type=Path, default=Path("out/company-profiles"))
    args = parser.parse_args(argv)
    try:
        build_profiles(args.source, args.target)
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    print(args.target.resolve())


if __name__ == "__main__":
    main()
