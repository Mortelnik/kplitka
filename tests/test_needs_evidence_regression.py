from decimal import Decimal

from kp_plugin.llm.clarify import build_clarifications
from kp_plugin.llm.needs import FakeLLMClient, NeedsExtractor


def extract(text: str, *items: dict[str, object]):
    payload = {"items": list(items)}
    return NeedsExtractor(FakeLLMClient(payload)).extract(text)


def test_budget_number_does_not_confirm_item_quantity() -> None:
    needs = extract(
        "Нужна горбуша. Бюджет 500000 рублей.",
        {"product_name": "горбуша", "quantity": "500000", "unit": "кг"},
    )

    item = needs.items[0]
    assert "quantity" in item.unknown_fields
    assert not item.evidence["quantity"].verified
    assert [question.field_name for question in build_clarifications(needs)] == ["quantity", "unit"]


def test_date_year_does_not_confirm_item_quantity() -> None:
    needs = extract(
        "Нужна горбуша к 2026 году.",
        {"product_name": "горбуша", "quantity": "2026", "unit": "года"},
    )

    item = needs.items[0]
    assert "quantity" in item.unknown_fields
    assert "unit" in item.unknown_fields
    assert not item.evidence["quantity"].verified
    assert not item.evidence["unit"].verified


def test_quantity_of_another_item_does_not_confirm_this_item() -> None:
    needs = extract(
        "Нужны 2 кг горбуши и 7 кг кальмара.",
        {"product_name": "горбуши", "quantity": "7", "unit": "кг"},
    )

    item = needs.items[0]
    assert "quantity" in item.unknown_fields
    assert not item.evidence["quantity"].verified
    assert not item.evidence["unit"].verified


def test_shared_product_token_does_not_confirm_another_product() -> None:
    needs = extract(
        "Нужно филе минтая 2 кг.",
        {"product_name": "филе лосося", "quantity": "2", "unit": "кг"},
    )

    item = needs.items[0]
    assert "product_name" in item.unknown_fields
    assert not item.evidence["product_name"].verified


def test_russian_inflected_product_name_and_linked_quantity_unit_are_confirmed() -> None:
    needs = extract(
        "Нужны 500 кг горбуши.",
        {"product_name": "Горбуша", "quantity": "500", "unit": "кг"},
    )

    item = needs.items[0]
    assert item.evidence["product_name"].verified
    assert item.evidence["quantity"].verified
    assert item.evidence["unit"].verified
    assert item.quantity == Decimal(500)
    assert item.unit == "кг"


def test_quantity_unit_pair_is_confirmed_per_product_position() -> None:
    needs = extract(
        "Нужны 2 кг горбуши и 7 кг кальмара.",
        {"product_name": "горбуша", "quantity": "2", "unit": "кг"},
        {"product_name": "кальмар", "quantity": "7", "unit": "кг"},
    )

    assert all(item.evidence["quantity"].verified for item in needs.items)
    assert all(item.evidence["unit"].verified for item in needs.items)
    assert [item.quantity for item in needs.items] == [Decimal(2), Decimal(7)]


def test_quantity_alternatives_are_not_confirmed_without_clarification() -> None:
    text = "Горбуша 2 кг или 3 т."

    for quantity, unit in [("2", "кг"), ("3", "т")]:
        needs = extract(
            text,
            {"product_name": "горбуша", "quantity": quantity, "unit": unit},
        )

        item = needs.items[0]
        assert "quantity" in item.unknown_fields
        assert "unit" in item.unknown_fields
        assert not item.evidence["quantity"].verified
        assert not item.evidence["unit"].verified
        assert [question.field_name for question in build_clarifications(needs)] == ["quantity", "unit"]


def test_ambiguous_unit_alternative_is_not_confirmed() -> None:
    needs = extract(
        "Горбуша 2 кг/т.",
        {"product_name": "горбуша", "quantity": "2", "unit": "кг"},
    )

    item = needs.items[0]
    assert "quantity" in item.unknown_fields
    assert "unit" in item.unknown_fields
    assert not item.evidence["quantity"].verified
    assert not item.evidence["unit"].verified


def test_quantity_after_plus_belongs_to_the_other_product() -> None:
    needs = extract(
        "Горбуша 2 кг плюс кальмар 7 кг.",
        {"product_name": "горбуша", "quantity": "7", "unit": "кг"},
    )

    item = needs.items[0]
    assert "quantity" in item.unknown_fields
    assert not item.evidence["quantity"].verified
    assert not item.evidence["unit"].verified


def test_different_quantity_for_same_product_is_not_confirmed() -> None:
    needs = extract(
        "Горбуша 20 кг.",
        {"product_name": "горбуша", "quantity": "2", "unit": "кг"},
    )

    item = needs.items[0]
    assert "quantity" in item.unknown_fields
    assert not item.evidence["quantity"].verified


def test_hallucinated_product_name_does_not_confirm_any_item_fields() -> None:
    needs = extract(
        "Горбуша 2 кг.",
        {"product_name": "Тунец", "quantity": "2", "unit": "кг"},
    )

    item = needs.items[0]
    assert {"product_name", "quantity", "unit"}.issubset(item.unknown_fields)
    assert not any(item.evidence[field].verified for field in ("product_name", "quantity", "unit"))
    assert [question.field_name for question in build_clarifications(needs)] == [
        "product_name", "quantity", "unit"
    ]


def test_repeated_product_with_different_quantities_stays_unconfirmed() -> None:
    needs = extract(
        "Горбуша 2 кг. Горбуша 3 кг.",
        {"product_name": "горбуша", "quantity": "2", "unit": "кг"},
    )

    item = needs.items[0]
    assert {"product_name", "quantity", "unit"}.issubset(item.unknown_fields)
    assert not any(item.evidence[field].verified for field in ("product_name", "quantity", "unit"))


def test_unsupported_mass_unit_stays_unconfirmed() -> None:
    needs = extract(
        "Горбуша 2 центнера.",
        {"product_name": "горбуша", "quantity": "2", "unit": "центнера"},
    )

    item = needs.items[0]
    assert "quantity" in item.unknown_fields
    assert "unit" in item.unknown_fields
    assert not item.evidence["quantity"].verified
    assert not item.evidence["unit"].verified


def test_verified_evidence_quote_matches_its_exact_source_span() -> None:
    text = "Нужны 1,5 т горбуши."
    needs = extract(
        text,
        {"product_name": "Горбуша", "quantity": "1.5", "unit": "т"},
    )

    evidence = needs.items[0].evidence
    for field in ("product_name", "quantity", "unit"):
        reference = evidence[field]
        assert reference.verified
        assert reference.char_range is not None
        start, end = reference.char_range
        assert text[start:end] == reference.quote


def test_unlabeled_quantity_continuations_are_not_confirmed() -> None:
    texts = (
        "Горбуша 2 кг и 3 кг.",
        "Горбуша 2 кг, или 3 т.",
        "Горбуша 2 кг; 3 кг.",
    )

    for text in texts:
        needs = extract(
            text,
            {"product_name": "горбуша", "quantity": "2", "unit": "кг"},
        )

        item = needs.items[0]
        assert "quantity" in item.unknown_fields
        assert "unit" in item.unknown_fields
        assert not item.evidence["quantity"].verified
        assert not item.evidence["unit"].verified
        assert [question.field_name for question in build_clarifications(needs)] == ["quantity", "unit"]


def test_tunets_product_name_matches_genitive_form() -> None:
    needs = extract(
        "Нужны 2 кг тунца.",
        {"product_name": "Тунец", "quantity": "2", "unit": "кг"},
    )

    item = needs.items[0]
    assert item.evidence["product_name"].verified
    assert item.evidence["product_name"].quote == "тунца"
    assert item.evidence["quantity"].verified
    assert item.evidence["unit"].verified