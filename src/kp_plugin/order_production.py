"""Run an educational order through R2 and the existing protocol document API."""

from dataclasses import asdict
from pathlib import Path

from kp_plugin.engine.order_calculation import (
    OrderBlocked,
    calculate_order,
    unique_rows,
)
from kp_plugin.llm.protocol_v2 import (
    _issue,
    _require_same_request,
    make_envelope,
    validate_envelope,
)
from kp_plugin.production_v2 import document_v2
from kp_plugin.profile.seller import read_seller

INPUT_KINDS = ("profile", "needs", "selection", "calculation_request")


def calculate_order_bundle(payload):
    envelopes = {kind: validate_envelope(payload[kind], expected_kind=kind) for kind in INPUT_KINDS}
    _require_same_request(*envelopes.values())
    profile, needs, selection, request = (envelopes[kind]["data"] for kind in INPUT_KINDS)
    meta = envelopes["calculation_request"]["meta"]

    try:
        verify_order_binding(profile, needs, selection, request)
        body = calculate_order(profile, request)
    except OrderBlocked as error:
        return make_envelope("calculation_result", {
            "request_ref": request["snapshot"], "status": "blocked", "result": None,
            "issues": [_issue(error.code, str(error), path=error.path)],
        }, meta)

    status = "partial" if body["unknown_components"] else "complete"
    return make_envelope("calculation_result", {
        "request_ref": request["snapshot"], "status": status, "result": body, "issues": [],
    }, meta)


def verify_order_binding(profile, needs, selection, request):
    refs = {f"{kind}_ref": snapshot["snapshot"]
            for kind, snapshot in (("profile", profile), ("needs", needs), ("selection", selection))}
    if (any(request[key] != ref for key, ref in refs.items())
            or selection["profile_ref"] != refs["profile_ref"] or selection["needs_ref"] != refs["needs_ref"]):
        raise OrderBlocked("STALE_SNAPSHOT", "/data", "Ссылки на снимки заказа не совпадают.")
    rows = unique_rows(request["lines"], "item_id", "/data/lines")
    selected = unique_rows(selection["items"], "item_id", "/data/items")
    wanted = unique_rows(needs["items"], "item_id", "/data/items")
    products = unique_rows(profile["catalog"], "product_id", "/data/catalog")
    if set(rows) != set(selected) or set(rows) != set(wanted):
        raise OrderBlocked("RESULT_INCONSISTENT", "/data/lines", "Состав заказа не совпадает с заявкой.")
    for item_id, line in rows.items():
        choice = selected[item_id]
        need = wanted[item_id]
        if choice["state"] != "selected":
            raise OrderBlocked("UNCONFIRMED_FACT", "/data/items", "Уточните невыбранную позицию.")
        product = products.get(line["product_id"])
        if not product or product["status"] != "active":
            raise OrderBlocked("PRODUCT_NOT_FOUND", "/data/lines", "Активный SKU отсутствует.")
        candidate = next((candidate for candidate in choice["candidates"]
                          if candidate["product_id"] == line["product_id"]), None)
        if (choice["selected_product_id"] != line["product_id"] or not candidate
                or candidate["constraint_state"] != "passed"
                or not candidate["source_refs"]
                or any(ref not in product["source_refs"] for ref in candidate["source_refs"])):
            raise OrderBlocked("UNCONFIRMED_FACT", "/data/items", "Выбор SKU или его ограничения не подтверждены.")
        if (need["product_query"]["state"] != "known" or need["season"]["state"] != "known"
                or need["season"]["value"] != product["season"]
                or need["quantity_tons"]["state"] != "known"):
            raise OrderBlocked("UNCONFIRMED_FACT", "/data/items", "Уточните товар, сезон или количество.")
        if (line["quantity_tons"] != choice["quantity_tons"]
                or line["quantity_tons"] != need["quantity_tons"]["value"]):
            raise OrderBlocked("RESULT_INCONSISTENT", "/data/lines", "Количество отличается от заявки.")


def run_order_bundle(payload, output_dir: Path, resource_root: Path):
    result = calculate_order_bundle(payload)
    output = {"ok": True, "calculation_result": result, "client_offer": False}
    if result["data"]["status"] == "blocked":
        return output

    seller_file = payload.get("seller_xlsx")
    seller = read_seller((resource_root / seller_file).resolve()) if seller_file else {}
    if seller:
        output["seller"] = seller
    document = document_v2(*(payload[kind] for kind in INPUT_KINDS), result, output_root=output_dir,
                           resource_root=resource_root, meta=payload["calculation_request"]["meta"], seller=seller)
    output["document"] = document if isinstance(document, dict) else asdict(document)
    return output
