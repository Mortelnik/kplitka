"""Тесты на исправления F3 (НДС) и F6 (округление)."""
from decimal import Decimal

import pytest

from kp_plugin.engine.calculation import calculate_offer


def get_test_data():
    catalog = {
        "P1": {"name": "Тестовый товар", "container_capacity_tons": "10", "source_ref": "cat1"}
    }
    # Базовые правила для скидки
    rules = {
        "discounts": {
            "rules": [{"id": "D-01", "type": "volume_containers", "percent": 5}]
        }
    }
    return catalog, rules


def test_f3_tax_included():
    catalog, rules = get_test_data()
    # Цена 110, налог 0.1 (10%), ВКЛЮЧЕН в цену (да)
    prices = {
        "P1": {
            "unit_price_rub_per_t": "110",
            "tax_rate": "0.1",
            "tax_included": "да",
            "source_ref": "price1"
        }
    }
    # 2.5 тонны
    result = calculate_offer("P1", 2.5, catalog, prices, rules)

    # 110 * 2.5 = 275.00 (налог уже внутри, прибавлять не надо)
    assert result["base_amount"] == Decimal("275.00")
    assert result["total"] == Decimal("275.00")
    # Налог выделяется из 275.00: 275 * (0.1 / 1.1) = 25.00
    assert result["tax"] == Decimal("25.00")


def test_f3_unknown_tax_included():
    catalog, rules = get_test_data()
    prices = {
        "P1": {
            "unit_price_rub_per_t": "100",
            "tax_rate": "0.1",
            "tax_included": "может быть", # Неизвестное значение
            "source_ref": "price1"
        }
    }
    result = calculate_offer("P1", 1, catalog, prices, rules)
    assert "Ошибка" in result
    assert "tax_included" in result


def test_f6_rounding_sums_up():
    catalog = {"P1": {"name": "Товар", "container_capacity_tons": "1", "source_ref": "cat1"}}
    prices = {"P1": {"unit_price_rub_per_t": "1", "tax_rate": "0.1", "tax_included": "нет", "source_ref": "p1"}}
    rules = {"discounts": {"rules": [{"id": "D-01", "type": "volume_containers", "percent": 5}]}}

    # 5.7 тонн = 5 контейнеров и 0.7 самовывоз. Скидка 5% за 5 контейнеров.
    result = calculate_offer("P1", 5.7, catalog, prices, rules)

    # В старом коде было: base=5.70, discount=0.29, tax=0.54, total=5.96
    # В новом: total должен ровно совпасть с суммой компонентов
    assert result["base_amount"] == Decimal("5.70")
    assert result["discount_amount"] == Decimal("0.29")
    assert result["tax"] == Decimal("0.54")

    # Итог: 5.70 - 0.29 + 0.54 = 5.95
    assert result["total"] == Decimal("5.95")

    # Главная проверка F6: сумма частей равна итогу
    assert result["total"] == result["base_amount"] - result["discount_amount"] + result["tax"]


@pytest.mark.parametrize("rate,expected_tax", [("0.22", "2141.75"), ("0.10", "1079.72")])
def test_included_vat_uses_rounded_goods_and_discount(rate, expected_tax):
    catalog = {"P1": {"name": "Товар", "container_capacity_tons": "25", "source_ref": "synthetic"}}
    prices = {"P1": {"unit_price_rub_per_t": "100.01", "tax_rate": rate,
                     "tax_included": "да", "source_ref": "synthetic"}}
    rules = {"discounts": {"rules": [{"id": "V", "type": "volume_containers", "percent": 5}]}}
    result = calculate_offer("P1", "125.008", catalog, prices, rules)
    assert result["base_amount"] == Decimal("12502.05")
    assert result["discount_amount"] == Decimal("625.10")
    assert result["total"] == Decimal("11876.95")
    assert result["tax"] == Decimal(expected_tax)


@pytest.mark.parametrize("included,expected_tax,expected_total", [
    ("да", "21.43", "118.84"),
    ("нет", "26.14", "144.98"),
])
def test_discount_uses_rounded_base_before_vat(included, expected_tax, expected_total):
    catalog = {"P1": {"name": "Товар", "container_capacity_tons": "25", "source_ref": "synthetic"}}
    prices = {"P1": {"unit_price_rub_per_t": "1.00", "tax_rate": "0.22",
                     "tax_included": included, "source_ref": "synthetic"}}
    rules = {"discounts": {"rules": [{"id": "V", "type": "volume_containers", "percent": 5}]}}
    result = calculate_offer("P1", "125.095", catalog, prices, rules)
    assert result["base_amount"] == Decimal("125.10")
    assert result["discount_amount"] == Decimal("6.26")
    assert result["tax"] == Decimal(expected_tax)
    assert result["total"] == Decimal(expected_total)
