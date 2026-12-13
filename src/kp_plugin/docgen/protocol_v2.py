"""Educational protocol 2.0.0 document adapter and atomic artifact publisher."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from docx import Document
from docx.shared import Inches, Pt

from kp_plugin.docgen.seller import apply_seller
from kp_plugin.llm.protocol_v2 import (
    EDUCATIONAL_MARKING,
    ProtocolV2Error,
    _issue,
    _require_same_request,
    canonical_json_bytes,
    make_envelope,
    validate_envelope,
)


def _require_ref(actual: dict[str, Any], expected: dict[str, Any], path: str) -> None:
    if actual != expected:
        raise ProtocolV2Error("STALE_SNAPSHOT", path, "Snapshot reference does not match the current input", stage="document")


def _calculation_body(calculation_result: dict[str, Any]) -> dict[str, Any]:
    result = calculation_result["data"]
    if result["status"] == "blocked" or result["result"] is None:
        raise ProtocolV2Error(
            "UNCONFIRMED_FACT", "/data/result", "P2 returned no usable CalculatedBody",
            stage="calculation", status="blocked",
        )
    return result["result"]


def _relevant_cases(profile: dict[str, Any], task: str) -> dict[str, dict[str, Any]]:
    """Protocol 2.0.0 has no case/product links; require an exact full-task match."""
    cases = profile["data"]["cases"]
    by_id = {case["case_id"]: case for case in cases}
    if len(by_id) != len(cases):
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/cases", "Duplicate case IDs", stage="document")
    normalized_task = " ".join(task.split()).casefold()
    return {
        case_id: case for case_id, case in by_id.items()
        if case["use_permission"] == "permitted" and case["source_refs"]
        and " ".join(case["problem"].split()).casefold() == normalized_task
    }


def build_document_data_envelope(
    profile_envelope: dict[str, Any],
    needs_envelope: dict[str, Any],
    selection_envelope: dict[str, Any],
    calculation_request_envelope: dict[str, Any],
    calculation_result_envelope: dict[str, Any],
    *,
    meta: dict[str, Any],
    case_ids: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build DocumentData by copying a verified P2 body; no sums are recalculated."""
    profile = validate_envelope(profile_envelope, expected_kind="profile")
    needs = validate_envelope(needs_envelope, expected_kind="needs")
    selection = validate_envelope(selection_envelope, expected_kind="selection")
    request = validate_envelope(calculation_request_envelope, expected_kind="calculation_request")
    calculation_result = validate_envelope(calculation_result_envelope, expected_kind="calculation_result")
    _require_same_request(profile, needs, selection, request, calculation_result, {"meta": meta})

    profile_ref = profile["data"]["snapshot"]
    needs_ref = needs["data"]["snapshot"]
    selection_ref = selection["data"]["snapshot"]
    request_ref = request["data"]["snapshot"]
    calculation_ref = calculation_result["data"]["snapshot"]
    for data, name, reference in (
        (selection["data"]["profile_ref"], "selection.profile_ref", profile_ref),
        (selection["data"]["needs_ref"], "selection.needs_ref", needs_ref),
        (request["data"]["profile_ref"], "request.profile_ref", profile_ref),
        (request["data"]["needs_ref"], "request.needs_ref", needs_ref),
        (request["data"]["selection_ref"], "request.selection_ref", selection_ref),
        (calculation_result["data"]["request_ref"], "result.request_ref", request_ref),
    ):
        _require_ref(data, reference, f"/data/{name.replace('.', '/')}")

    body = _calculation_body(calculation_result)
    for field in ("profile_ref", "needs_ref", "selection_ref"):
        expected = {"profile_ref": profile_ref, "needs_ref": needs_ref, "selection_ref": selection_ref}[field]
        _require_ref(body[field], expected, f"/data/calculation/{field}")

    needs_items = {item["item_id"]: item for item in needs["data"]["items"]}
    selection_items = {item["item_id"]: item for item in selection["data"]["items"]}
    request_lines = {line["item_id"]: line for line in request["data"]["lines"]}
    lines = {line["item_id"]: line for line in body["lines"]}
    profile_products = {product["product_id"]: product for product in profile["data"]["catalog"]}
    if (len(needs_items) != len(needs["data"]["items"])
            or len(selection_items) != len(selection["data"]["items"])
            or len(request_lines) != len(request["data"]["lines"])
            or len(lines) != len(body["lines"])):
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/items", "Duplicate item IDs across calculation inputs", stage="document")
    if (set(needs_items) != set(selection_items) or set(needs_items) != set(request_lines)
            or set(needs_items) != set(lines)):
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/lines", "Calculation omitted or added a requested item", stage="document")
    for item_id, selection_item in selection_items.items():
        if selection_item["state"] != "selected" or selection_item["selected_product_id"] is None:
            question = next((entry["text"] for entry in selection["data"]["questions"]
                             if entry["item_id"] == item_id), None)
            raise ProtocolV2Error(
                "AMBIGUOUS_PRODUCT" if question else "UNCONFIRMED_FACT",
                f"/data/items/{item_id}", "Selection is incomplete", stage="selection",
                question=question, status="needs_clarification" if question else "blocked",
            )
        need_item = needs_items[item_id]
        if need_item["product_query"]["state"] != "known" or need_item["quantity_tons"]["state"] != "known":
            raise ProtocolV2Error("UNCONFIRMED_FACT", f"/data/needs/items/{item_id}", "Selected item lacks known product or normalized quantity", stage="selection")
        product = profile_products.get(selection_item["selected_product_id"])
        candidate = next((entry for entry in selection_item["candidates"]
                          if entry["product_id"] == selection_item["selected_product_id"]), None)
        if product is None or product["status"] != "active" or candidate is None:
            raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/selection/items/{item_id}", "Selected product is absent, inactive or not a candidate", stage="selection")
        profile_source_keys = {json.dumps(source, sort_keys=True) for source in product["source_refs"]}
        if (not candidate["source_refs"]
                or any(json.dumps(source, sort_keys=True) not in profile_source_keys for source in candidate["source_refs"])):
            raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/selection/items/{item_id}/candidates", "Candidate provenance differs from Profile", stage="selection")
        if candidate["constraint_state"] != "passed":
            raise ProtocolV2Error("UNCONFIRMED_FACT", f"/data/selection/items/{item_id}/candidates", "Candidate constraints are not confirmed", stage="selection")
        season = need_item["season"]
        if season["state"] != "known" or season["value"] != product["season"]:
            raise ProtocolV2Error("UNCONFIRMED_FACT", f"/data/needs/items/{item_id}/season", "Selected product season is not confirmed or does not match", stage="selection", question="Уточните сезон товара.", status="needs_clarification")
        if selection_item["quantity_tons"] != need_item["quantity_tons"]["value"]:
            raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/selection/items/{item_id}/quantity_tons", "Selection quantity differs from Needs", stage="selection")
        request_line = request_lines[item_id]
        if (request_line["product_id"] != selection_item["selected_product_id"]
                or request_line["quantity_tons"] != selection_item["quantity_tons"]):
            raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/request/lines/{item_id}", "CalculationRequest differs from Selection", stage="calculation")
        line = lines[item_id]
        if line["product_id"] != selection_item["selected_product_id"]:
            raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/lines/{item_id}/product_id", "P2 calculated a different selected product", stage="document")
        if selection_item["quantity_tons"] != line["quantity_tons"]:
            raise ProtocolV2Error("RESULT_INCONSISTENT", f"/data/lines/{item_id}/quantity_tons", "P2 calculation quantity differs from Selection", stage="document")

    task = needs["data"]["task"]
    if task["state"] != "known" or task["value"] is None:
        raise ProtocolV2Error(
            "UNCONFIRMED_FACT", "/data/task", "DocumentData requires a confirmed task description",
            stage="document", question="Уточните задачу клиента.", status="needs_clarification",
        )
    template = profile["data"]["template"]
    if template is None:
        raise ProtocolV2Error("TEMPLATE_UNAVAILABLE", "/data/template", "Profile has no selected template", stage="document")

    profile_cases = _relevant_cases(profile, task["value"])
    if len(set(case_ids)) != len(case_ids):
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/case_ids", "Duplicate case IDs", stage="document")
    for case_id in case_ids:
        case = profile_cases.get(case_id)
        if case is None:
            raise ProtocolV2Error("CASE_NOT_PERMITTED", "/data/case_ids", "Requested case is absent, not permitted or not relevant", stage="document")
    selected_case_ids = sorted(case_ids or profile_cases.keys())

    rationale = []
    for item_id, item in selection_items.items():
        candidate = next((entry for entry in item["candidates"]
                          if entry["product_id"] == item["selected_product_id"]), None)
        if candidate is None or not candidate["source_refs"]:
            raise ProtocolV2Error("UNCONFIRMED_FACT", f"/data/items/{item_id}/candidates", "Selected item has no sourced rationale", stage="selection")
        rationale.append({"text": candidate["rationale"], "source_refs": deepcopy(candidate["source_refs"])})

    products_text = "; ".join(
        f"{profile_products[item['selected_product_id']]['name']} (сезон {profile_products[item['selected_product_id']]['season']}, "
        f"количество {item['quantity_tons']} т)"
        for item in selection["data"]["items"]
    )
    document_data = {
        "profile_ref": deepcopy(profile_ref),
        "needs_ref": deepcopy(needs_ref),
        "selection_ref": deepcopy(selection_ref),
        "calculation_ref": deepcopy(calculation_ref),
        "calculation": deepcopy(body),
        "mode": "educational_draft",
        "marking": EDUCATIONAL_MARKING,
        "client_offer": False,
        "buyer_name": None,
        "client_task": task["value"],
        "solution_text": f"Задача клиента: {task['value']}. Выбранные позиции: {products_text}.",
        "rationale": rationale,
        "case_ids": selected_case_ids,
        "template": deepcopy(template),
        "seller_name": profile["data"]["seller"]["name"],
    }
    result = make_envelope("document_data", document_data, meta)
    if result["data"]["calculation"] != body:
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/calculation", "P3 changed the P2 body", stage="document")
    return result


def _template_path(profile: dict[str, Any], resource_root: str | Path) -> Path | None:
    template = profile["data"]["template"]
    if template is None:
        return None
    root = Path(resource_root).resolve()
    relative = PurePosixPath(template["resource_path"])
    candidate = (root / Path(*relative.parts)).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    if template["sha256"] != f"sha256:{digest}":
        return None
    return candidate


def _render_document(document_data: dict[str, Any], template_path: Path, target: Path,
                     cases: tuple[dict[str, Any], ...] = ()) -> None:
    """Render supplied values only; every monetary/quantity string is copied verbatim."""
    document = Document(template_path)
    document.add_paragraph(document_data["marking"])
    document.add_heading(document_data["seller_name"], level=0)
    if document_data["buyer_name"] is not None:
        document.add_paragraph(f"Покупатель: {document_data['buyer_name']}")
    body = document_data["calculation"]
    document.add_paragraph(f"Дата заказа: {body['order_date']}")
    document.add_paragraph(f"Дата формирования: {body['issued_on']}")
    document.add_paragraph(f"Срок действия до: {body['expires_on']}")
    document.add_heading("Задача", level=1)
    document.add_paragraph(document_data["client_task"])
    document.add_heading("Предлагаемое решение", level=1)
    document.add_paragraph(document_data["solution_text"])

    if cases:
        document.add_heading("Примеры по задаче", level=1)
        for case in cases:
            document.add_heading(case["title"], level=2)
            document.add_paragraph(f"Задача: {case['problem']}")
            document.add_paragraph(f"Решение: {case['solution']}")
            for source in case["source_refs"]:
                document.add_paragraph(
                    f"Источник: {source['source_id']}; версия: {source['version']}; "
                    f"расположение: {source['locator']}"
                )

    if document_data["rationale"]:
        document.add_heading("Основания подбора", level=1)
        for rationale in document_data["rationale"]:
            document.add_paragraph(rationale["text"])

    document.add_heading("Состав поставки", level=1)
    section = document.sections[-1]
    page_width = section.page_width
    left_margin = section.left_margin
    right_margin = section.right_margin
    # Match python-docx's table defaults when the template omits these values.
    available_width = (
        (Inches(8.5) if page_width is None else page_width)
        - (Inches(1) if left_margin is None else left_margin)
        - (Inches(1) if right_margin is None else right_margin)
    )
    widths = (30, 11, 13, 23, 23)
    mixed_price_units = any(line["unit"] == "kg" for line in body["lines"])
    price_heading = "Цена за единицу" if mixed_price_units else "Цена за тонну"
    groups = (
        (("Товар", "Сезон", "Количество, т", price_heading, "До скидки"),
         ("product_name", "season", "quantity_tons", "unit_price", "gross_before_discount")),
        (("Товар", "Скидка", "После скидки", "Включённый НДС", "Без НДС"),
         ("product_name", "discount_amount", "gross_after_discount", "included_vat", "net_after_discount")),
    )
    for group_index, (headers, fields) in enumerate(groups):
        if group_index:
            document.add_paragraph("Стоимость по позициям, руб.")
        table = document.add_table(rows=1, cols=5)
        table.autofit = False
        if "Table Grid" in document.styles:
            table.style = "Table Grid"
        group_widths = widths if not group_index else (28, 18, 18, 18, 18)
        for column, percent in zip(table.columns, group_widths, strict=True):
            column.width = available_width * percent // 100
        for index, (cell, label) in enumerate(zip(table.rows[0].cells, headers, strict=True)):
            cell.width = available_width * group_widths[index] // 100
            cell.text = label
            for run in cell.paragraphs[0].runs:
                run.bold = True
                run.font.size = Pt(9)
        for line in body["lines"]:
            for index, (cell, field) in enumerate(zip(table.add_row().cells, fields, strict=True)):
                cell.width = available_width * group_widths[index] // 100
                cell.text = str(line[field])
                if field == "unit_price" and mixed_price_units:
                    cell.text += " ₽/кг" if line["unit"] == "kg" else " ₽/т"
                for run in cell.paragraphs[0].runs:
                    run.font.size = Pt(9)
    for line in body["lines"]:
        document.add_paragraph(
            f"{line['product_name']}: скидка {line['discount_rate_percent']}%; "
            f"НДС {line['vat_rate_percent']}% включён в цену. Суммы в рублях."
        )

    fulfillment = body["fulfillment"]
    document.add_heading("Исполнение", level=1)
    document.add_paragraph(f"Общий объём, т: {fulfillment['total_quantity_tons']}")
    document.add_paragraph(f"Полных контейнеров: {fulfillment['full_containers']}")
    document.add_paragraph(f"Самовывоз, т: {fulfillment['pickup_tons']}")
    document.add_paragraph(f"Мелкий опт: {'да' if body['small_wholesale'] else 'нет'}")

    document.add_heading("Итоги расчёта", level=1)
    labels = {
        "goods_before_discount": "Товары до скидки",
        "goods_discount": "Скидка на товары",
        "goods_gross": "Товары со скидкой, с НДС",
        "goods_vat": "НДС в стоимости товаров",
        "goods_net": "Товары без НДС",
        "known_services_net": "Известные услуги без НДС",
        "known_services_vat": "НДС известных услуг",
        "known_services_gross": "Известные услуги с НДС",
        "known_total_net": "Известные компоненты без НДС",
        "known_total_vat": "НДС известных компонентов",
        "known_total_gross": "Итог по известным компонентам",
    }
    for key, value in body["totals"].items():
        paragraph = document.add_paragraph()
        run = paragraph.add_run(f"{labels[key]}: {value} руб.")
        if key == "known_total_gross":
            run.bold = True
    components = {"delivery": "Доставка", "handling": "Погрузка и разгрузка", "storage": "Хранение"}
    for cost in body["costs"]:
        name = components[cost["component"]]
        if cost["state"] == "known":
            document.add_paragraph(
                f"{name}: без НДС {cost['net']} руб.; НДС {cost['vat']} руб.; "
                f"с НДС {cost['gross']} руб."
            )
        elif cost["state"] == "unknown":
            reason = cost["reason"].strip()
            detail = "" if reason.casefold().rstrip(". ") == "требует согласования" else f" Причина: {reason}"
            document.add_paragraph(f"{name}: требует согласования.{detail}")
        else:
            document.add_paragraph(f"{name}: не применяется. Причина: {cost['reason']}")
    if body["unknown_components"]:
        document.add_paragraph("Требуют согласования: " + ", ".join(
            components[component] for component in body["unknown_components"]
        ))
    document.save(target)


def _document_result(data_ref: dict[str, Any], calculation_ref: dict[str, Any], summary_ref: dict[str, Any],
                     status: str, issues: list[dict[str, Any]], *, meta: dict[str, Any],
                     artifacts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return make_envelope("document_result", {
        "document_data_ref": deepcopy(data_ref),
        "calculation_ref": deepcopy(calculation_ref),
        "summary_ref": deepcopy(summary_ref),
        "status": status,
        "artifacts": deepcopy(artifacts or []),
        "delivery_state": "not_verified",
        "delivery_evidence_ref": None,
        "issues": deepcopy(issues),
        "client_offer": False,
    }, meta, include_snapshot=False)


class _StagingCleanupError(Exception):
    def __init__(self, original: Exception, cleanup: OSError) -> None:
        super().__init__(str(original))
        self.original = original
        self.cleanup = cleanup


def _publish_staging_directory(staging: Path, final: Path) -> Path:
    try:
        if final.exists():
            raise FileExistsError(final)
        staging.rename(final)
        return final
    except Exception as error:
        try:
            shutil.rmtree(staging)
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            raise _StagingCleanupError(error, cleanup_error) from error
        raise


def publish_document_result(
    profile_envelope: dict[str, Any],
    document_data_envelope: dict[str, Any],
    summary_envelope: dict[str, Any],
    calculation_result_envelope: dict[str, Any],
    *,
    output_root: str | Path,
    resource_root: str | Path,
    meta: dict[str, Any],
    seller: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Publish DOCX and summary as a same-filesystem atomic directory rename."""
    profile = validate_envelope(profile_envelope, expected_kind="profile")
    document_data = validate_envelope(document_data_envelope, expected_kind="document_data")
    summary = validate_envelope(summary_envelope, expected_kind="summary")
    calculation_result = validate_envelope(calculation_result_envelope, expected_kind="calculation_result")
    _require_same_request(profile, document_data, summary, calculation_result, {"meta": meta})
    docdata = document_data["data"]
    calc_ref = calculation_result["data"]["snapshot"]
    _require_ref(docdata["profile_ref"], profile["data"]["snapshot"], "/data/profile_ref")
    _require_ref(docdata["calculation_ref"], calc_ref, "/data/calculation_ref")
    _require_ref(summary["data"]["document_data_ref"], docdata["snapshot"], "/data/summary_ref")
    _require_ref(summary["data"]["calculation_ref"], calc_ref, "/data/summary/calculation_ref")
    if docdata["calculation"] != summary["data"]["calculation"] or docdata["calculation"] != calculation_result["data"]["result"]:
        raise ProtocolV2Error("RESULT_INCONSISTENT", "/data/calculation", "Document/summary differ from P2 result", stage="document")
    relevant_cases = _relevant_cases(profile, docdata["client_task"])
    if len(set(docdata["case_ids"])) != len(docdata["case_ids"]) or any(
        case_id not in relevant_cases for case_id in docdata["case_ids"]
    ):
        raise ProtocolV2Error("CASE_NOT_PERMITTED", "/data/case_ids", "Document case is absent, not permitted or not relevant", stage="document")
    cases = tuple(relevant_cases[case_id] for case_id in docdata["case_ids"])

    issues = []
    if profile["data"]["dataset_approval_ref"] is None:
        issues.append(_issue("DATASET_NOT_APPROVED", "P4 dataset approval reference is absent.",
                             path="/data/dataset_approval_ref", subject_ref=profile["data"]["snapshot"]))
    try:
        template_path = _template_path(profile, resource_root)
    except OSError as error:
        failure = _issue("ARTIFACT_FAILED", f"Template access failed: {type(error).__name__} (errno={error.errno}).",
                         path="/data/template", subject_ref=docdata["snapshot"])
        return _document_result(docdata["snapshot"], calc_ref, summary["data"]["snapshot"],
                                "failed", [failure], meta=meta)
    if template_path is None:
        issues.append(_issue("TEMPLATE_UNAVAILABLE", "The declared template is missing or its hash does not match.",
                             path="/data/template", subject_ref=profile["data"]["snapshot"]))
    if issues:
        return _document_result(docdata["snapshot"], calc_ref, summary["data"]["snapshot"], "blocked", issues, meta=meta)

    staging = None
    try:
        root = Path(output_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        run_id = uuid4().hex
        staging = Path(tempfile.mkdtemp(prefix=".pending-", dir=root))
        final = root / f"run-{run_id}"
        docx_path = staging / "offer.docx"
        summary_path = staging / "summary.json"
        _render_document(docdata, template_path, docx_path, cases)
        if seller:
            apply_seller(docx_path, {key: value for key, value in seller.items() if key != "company"})
        summary_path.write_bytes(canonical_json_bytes(summary))
        Document(docx_path)
        if json.loads(summary_path.read_text(encoding="utf-8")) != summary:
            raise ValueError("Summary artifact failed verification")
        prefix = PurePosixPath(final.name)
        artifacts = [
            {"artifact_id": f"{run_id}-docx", "kind": "docx", "relative_path": (prefix / "offer.docx").as_posix(),
             "sha256": "sha256:" + hashlib.sha256(docx_path.read_bytes()).hexdigest(),
             "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
            {"artifact_id": f"{run_id}-summary", "kind": "summary_json", "relative_path": (prefix / "summary.json").as_posix(),
             "sha256": "sha256:" + hashlib.sha256(summary_path.read_bytes()).hexdigest(),
             "media_type": "application/json"},
        ]
        result = _document_result(docdata["snapshot"], calc_ref, summary["data"]["snapshot"],
                                  "generated", [], meta=meta, artifacts=artifacts)
        _publish_staging_directory(staging, final)
        staging = None
        return result
    except Exception as error:  # noqa: BLE001 - report rendering and filesystem failures
        original_error = error.original if isinstance(error, _StagingCleanupError) else error
        failures = [_issue("ARTIFACT_FAILED", f"Artifact generation failed: {type(original_error).__name__}.",
                         path="/data/artifacts", subject_ref=docdata["snapshot"])
                    ]
        if staging is not None:
            try:
                if isinstance(error, _StagingCleanupError):
                    raise error.cleanup
                shutil.rmtree(staging)
            except FileNotFoundError:
                pass  # The publication helper already removed this staging directory.
            except OSError as cleanup_error:
                failures.append(_issue(
                    "ARTIFACT_FAILED",
                    f"Staging cleanup failed for {staging.name}: {type(cleanup_error).__name__} "
                    f"(errno={cleanup_error.errno}); staging may remain.",
                    path="/data/artifacts", subject_ref=docdata["snapshot"],
                ))
        return _document_result(docdata["snapshot"], calc_ref, summary["data"]["snapshot"],
                                "failed", failures, meta=meta)
