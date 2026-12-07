"""Р2.1/F4: загрузчик прайса — дубликаты product_id не должны теряться молча."""
from pathlib import Path

import pytest

from kp_plugin.profile.loader import load_prices

FIXTURES = Path(__file__).parent / "fixtures" / "profile_loader"


def test_load_prices_rejects_duplicate_product_id():
    with pytest.raises(ValueError) as exc_info:
        load_prices(FIXTURES / "price_duplicate.csv")
    message = str(exc_info.value)
    assert "P1" in message
    assert "строки" in message
    assert "2" in message  # первая строка P1
    assert "3" in message  # вторая строка P1


def test_load_prices_row_order_does_not_change_result():
    with pytest.raises(ValueError) as first:
        load_prices(FIXTURES / "price_duplicate.csv")
    with pytest.raises(ValueError) as second:
        load_prices(FIXTURES / "price_duplicate_reordered.csv")
    for exc in (first, second):
        message = str(exc.value)
        assert "P1" in message
        assert "строки" in message


def test_load_prices_ok_without_duplicates():
    prices = load_prices(FIXTURES / "price_ok.csv")
    assert set(prices) == {"P1", "P2"}
    assert prices["P1"]["unit_price_rub_per_t"] == "100"
    assert prices["P2"]["unit_price_rub_per_t"] == "200"