from kp_plugin.llm.needs import CustomerNeedItem, CustomerNeeds
from kp_plugin.llm.p2_adapter import P2Settings, run_p2
from kp_plugin.llm.p4_catalog import P4Catalog
from kp_plugin.llm.selection import (CatalogProduct, SelectionSource, select_products,)
from kp_plugin.llm.unreachable import ConfirmedSource
import csv
from tempfile import TemporaryDirectory
from kp_plugin.profile.loader import load_prices
import json
from pathlib import Path
from decimal import Decimal
from collections import Counter

from kp_plugin.engine.calculation import calculate_offer


ROOT = Path(__file__).resolve().parent

D = Decimal

inputs = json.loads(
    (ROOT / "reference_inputs.json").read_text(
        encoding="utf-8"
    )
)

expected = json.loads(
    (ROOT / "reference_expected.json").read_text(
        encoding="utf-8"
    )
)

refs = {
    row["id"]: row
    for row in expected["expected"]
}

results = []


def get_data(case):
    data = inputs["defaults"].copy()
    data.update(case.get("overrides", {}))
    return data


def build_p2_inputs(data):

    pid = data["product_id"]

    catalog = {
        pid: {
            "product_id": pid,
            "name": "Synthetic P4 product",
            "container_capacity_tons": data.get(
                "container_capacity_tons", "25"
            ),
            "source_ref": "p4-catalog"
        }
    }

    prices = {
        pid: {
            "product_id": pid,
            "unit_price_rub_per_t": data["unit_price"],
            "tax_rate": str(
                D(data["vat_rate_percent"]) / 100
            ),
            "tax_included": (
                "да"
                if data["vat_basis"] == "included"
                else "нет"
            ),
            "source_ref": "p4-price"
        }
    }

    rules = {
        "discounts": {
            "rules": [
                {
                    "id": "D-01",
                    "type": "loyalty",
                    "percent": 3
                },
                {
                    "id": "D-02",
                    "type": "volume_containers",
                    "percent": 5
                }
            ]
        }
    }

    return catalog, prices, rules


def compare_money(data, actual, ref):

    if data["vat_basis"] == "included":

        components = {
            "gross_before_discount": actual["base_amount"],
            "discount_amount": actual["discount_amount"],
            "gross_after_discount": actual["total"],
            "included_vat": actual["tax"],
            "net_after_discount": (
                actual["total"] - actual["tax"]
            )
        }

    else:

        components = {
            "net_before_discount": actual["base_amount"],
            "discount_amount": actual["discount_amount"],
            "net_after_discount": (
                actual["base_amount"]
                - actual["discount_amount"]
            ),
            "added_vat": actual["tax"],
            "gross_after_discount": actual["total"]
        }

    differences = []

    for field, value in components.items():

        target = D(ref[field])

        if value != target:
            differences.append({
                "field": field,
                "expected": str(target),
                "actual": str(value),
                "difference": str(value - target)
            })

    return differences


def check_calculation(case, *, isolate_discount_arithmetic=False):

    cid = case["id"]
    data = get_data(case)
    ref = refs[cid]

    rate = D(data["discount_rate_percent"])
    quantity = D(data["quantity_tons"])

    capacity = D(
        data.get("container_capacity_tons", "25")
    )

    # Fixed-discount arithmetic scenarios.
    # Loyalty is used as an explicit test fixture.
    tenure = D("1") if rate == 3 else D("0")

    if isolate_discount_arithmetic:
        # Exactly one synthetic full container activates loyalty without volume
        # discount. Preserve the order quantity and all monetary inputs.
        data["container_capacity_tons"] = data["quantity_tons"]
        capacity = quantity

    if rate == 3 and quantity < capacity:

        return {
            "id": cid,
            "status": "UNVERIFIED",
            "reason": (
                "Fixed discount cannot be isolated "
                "with current P2 interface and "
                "standard container capacity"
            )
        }

    catalog, prices, rules = build_p2_inputs(data)
    actual = calculate_offer(
        product_id=data["product_id"],
        quantity_tons=quantity,
        catalog=catalog,
        prices=prices,
        rules=rules,
        client_tenure_years=tenure,
        requested_discount=rate
    )

    if not isinstance(actual, dict):

        return {
            "id": cid,
            "status": "FAIL",
            "actual": str(actual)
        }

    differences = compare_money(
        data,
        actual,
        ref
    )

    return {
        "id": cid,
        "status": "FAIL" if differences else "PASS",
        "differences": differences,
        "actual": actual
    }

def check_price_duplicates(case):

    cid = case["id"]
    data = get_data(case)
    ref = refs[cid]

    pid = data["product_id"]

    rows = []

    for row in case["price_rows"]:

        rows.append({
            "product_id": pid,
            "unit_price_rub_per_t": row["unit_price"],
            "currency": "RUB",
            "tax_rate": str(
                D(data["vat_rate_percent"]) / 100
            ),
            "tax_included": "да",
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
            "source_ref": "p4-price"
        })

    actual_error = None

    with TemporaryDirectory() as tmp:

        path = Path(tmp) / "price.csv"

        with path.open(
            "w",
            encoding="utf-8",
            newline=""
        ) as file:

            writer = csv.DictWriter(
                file,
                fieldnames=list(rows[0])
            )

            writer.writeheader()
            writer.writerows(rows)

        try:
            load_prices(path)

        except ValueError as exc:
            actual_error = str(exc)

    duplicate_rejected = (
        actual_error is not None
        and pid in actual_error
        and "дублирующиеся product_id" in actual_error
        and "строки 2, 3" in actual_error
    )

    actual = {
        "duplicate_rejected": duplicate_rejected,
        "error": actual_error
    }

    if ref["status"] == "BLOCKED":

        return {
            "id": cid,
            "status": (
                "PASS"
                if duplicate_rejected
                else "FAIL"
            ),
            "expected": ref,
            "actual": actual
        }

    return {
        "id": cid,
        "status": "DEFERRED",
        "reason": ref["reason"],
        "expected": ref,
        "actual": actual
    }

def check_price_validity(case):

    cid = case["id"]
    data = get_data(case)
    ref = refs[cid]

    pid = data["product_id"]
    quantity = D(data["quantity_tons"])

    catalog, prices, rules = build_p2_inputs(data)

    source = SelectionSource(
        source_id="p4-catalog",
        version="1.1.0",
        locator=pid
    )

    confirmed = ConfirmedSource(
        **source.model_dump(),
        confirmed=True
    )

    product = CatalogProduct(
        product_id=pid,
        name="Synthetic P4 product",
        unit="т",
        status="active",
        sources=(source,),
        stock_quantity=D("1000"),
        stock_sources=(source,),
        constraints_check="passed",
        constraint_sources=(source,)
    )

    needs = CustomerNeeds([
        CustomerNeedItem(
            product.name,
            quantity,
            "т"
        )
    ])

    profile = P4Catalog(
        (product,),
        (),
        ()
    )

    selection = select_products(
        needs,
        profile.products
    )

    catalog[pid].update({
        "unit": "т",
        "status": "active",
        "is_fictional": "да"
    })

    prices[pid].update({
        "currency": "RUB",
        "is_fictional": "да",
        "valid_from": data["valid_from"],
        "valid_to": data["valid_to"]
    })

    rules["pricing"] = {
        "currency": "RUB"
    }

    settings = P2Settings(
        profile_id="p4-reference",
        profile_version="1.1.0",
        price_snapshot_id="p4-reference-prices",
        p2_implementation="861d605",
        currency="RUB",
        trusted_inputs=False,
        input_sources=(confirmed,),
        as_of=data["order_date"]
    )

    core_calls = []

    def tracked_calculation(**kwargs):
        core_calls.append(True)
        return calculate_offer(**kwargs)

    result = run_p2(
        needs=needs,
        profile=profile,
        selection=selection,
        catalog=catalog,
        prices=prices,
        rules=rules,
        settings=settings,
        calculate_offer=tracked_calculation
    )

    actual = {
        "successful_calculation": (
            result.successful_calculation
        ),
        "core_calls": len(core_calls),
        "diagnostics": list(result.diagnostics),
        "raw_output": result.raw_output
    }

    if ref["status"] == "OK":

        if (
            not result.successful_calculation
            or len(core_calls) != 1
            or not isinstance(result.raw_output, dict)
        ):
            return {
                "id": cid,
                "status": "FAIL",
                "expected": ref,
                "actual": actual
            }

        differences = compare_money(
            data,
            result.raw_output,
            ref
        )

        return {
            "id": cid,
            "status": "FAIL" if differences else "PASS",
            "differences": differences,
            "expected": ref,
            "actual": actual
        }

    reason_mapping = {
        "PRICE_NOT_YET_VALID":
            "price_not_valid_on_calculation_date",

        "PRICE_EXPIRED":
            "price_not_valid_on_calculation_date",

        "MISSING_VALID_FROM":
            "missing_price_validity_dates",

        "MISSING_VALID_TO":
            "missing_price_validity_dates"
    }

    expected_diagnostic = reason_mapping[
        ref["reason"]
    ]

    blocked_correctly = (
        not result.successful_calculation
        and len(core_calls) == 0
        and any(
            expected_diagnostic in diagnostic
            for diagnostic in result.diagnostics
        )
    )

    return {
        "id": cid,
        "status": (
            "PASS"
            if blocked_correctly
            else "FAIL"
        ),
        "expected": ref,
        "actual": actual
    }

def check_discount_logic(case):

    cid = case["id"]
    data = get_data(case)
    ref = refs[cid]

    quantity = D(data["quantity_tons"])
    tenure = D(data["client_tenure_years"])

    catalog, prices, rules = build_p2_inputs(data)

    actual = calculate_offer(
        product_id=data["product_id"],
        quantity_tons=quantity,
        catalog=catalog,
        prices=prices,
        rules=rules,
        client_tenure_years=tenure,
        requested_discount=0
    )

    if not isinstance(actual, dict):
        return {
            "id": cid,
            "status": "ERROR",
            "error": str(actual)
        }

    if ref["status"] == "NOT_IMPLEMENTED":
        target = ref["target_business_result"]

    elif ref["status"] == "POLICY_UNRESOLVED":
        target = ref["conditional_business_result"]

    else:
        target = ref

    actual_rate = (
        actual["discount_amount"]
        / actual["base_amount"]
        * D("100")
    )

    actual_rate = actual_rate.quantize(D("0.0001"))

    expected_rate = D(
        target["discount_rate_percent"]
    )

    differences = compare_money(
        data,
        actual,
        target
    )

    if actual["containers"] != target["full_containers"]:
        differences.append({
            "field": "full_containers",
            "expected": target["full_containers"],
            "actual": actual["containers"]
        })

    if ref["status"] in (
        "NOT_IMPLEMENTED",
        "POLICY_UNRESOLVED"
    ):
        status = "DEFERRED"
    else:
        status = "FAIL" if differences else "PASS"

    print(
        f"  Discount: expected={expected_rate}% "
        f"actual={actual_rate}%"
    )

    print(
        f"  Rule: {actual['discount_rule']}"
    )

    result = {
        "id": cid,
        "status": status,
        "expected_discount_percent": str(expected_rate),
        "actual_effective_discount_percent": str(actual_rate),
        "expected": target,
        "actual": actual,
        "differences": differences
    }

    if status == "DEFERRED":
        result["reason"] = ref["reason"]

    return result

def main():

    arithmetic_checks = []
    for case in inputs["cases"]:

        cid = case["id"]

        if not cid.startswith(
            ("F3-", "F4-", "F5-", "F6-", "DISC-")
        ):
            continue

        try:
            if cid.startswith("F4-"):
                result = check_price_duplicates(case)

            elif cid.startswith("F5-"):
                result = check_price_validity(case)

            elif cid.startswith("DISC-"):
                result = check_discount_logic(case)

            else:
                result = check_calculation(case)

        except Exception as exc:

            result = {
                "id": cid,
                "status": "ERROR",
                "error": repr(exc)
            }

        results.append(result)

        print(cid, result["status"])

        for diff in result.get("differences", []):
            print("  ", diff)

        if "reason" in result:
            print("  ", result["reason"])

        if "error" in result:
            print("  ", result["error"])

        if result["status"] == "FAIL":
            print("  Actual:", result.get("actual"))

        if cid in {"F6-02", "F6-05"}:
            try:
                arithmetic = check_calculation(case, isolate_discount_arithmetic=True)
            except Exception as exc:
                arithmetic = {"id": cid, "status": "ERROR", "error": repr(exc)}
            arithmetic_checks.append(arithmetic)

    counts = Counter(
        row["status"] for row in results
    )

    print()
    print("SUMMARY")
    print("Total:", len(results))
    print("PASS:", counts["PASS"])
    print("FAIL:", counts["FAIL"])
    print("ERROR:", counts["ERROR"])
    print("UNVERIFIED:", counts["UNVERIFIED"])
    print("DEFERRED:", counts["DEFERRED"])

    print()
    print("SUPPLEMENTAL F6 ARITHMETIC (synthetic container capacity)")
    for check in arithmetic_checks:
        print(check["id"], check["status"])
        for diff in check.get("differences", []):
            print("  ", diff)
        if check["status"] != "PASS":
            print("  ", check.get("error", check.get("actual")))

    return int(
        counts["FAIL"] > 0
        or counts["ERROR"] > 0
        or counts["UNVERIFIED"] > 0
        or any(check["status"] != "PASS" for check in arithmetic_checks)
    )


if __name__ == "__main__":
    raise SystemExit(main())
