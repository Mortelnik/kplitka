import csv
from datetime import date

import pytest

from kp_plugin.profile.counterparties import FIELDS, confirmed_first_deal


def test_imported_counterparty_requires_explicit_confirmed_source(tmp_path):
    path = tmp_path / "counterparties.csv"
    record = dict.fromkeys(FIELDS, "")
    record.update(counterparty_id="C-001", first_deal_on="2024-12-11",
                  last_deal_on="2026-01-10", source_ref="Реестр сделок:17")
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerow({**record, "first_deal_confirmed": "да"})
        writer.writerow({**record, "counterparty_id": "C-002", "first_deal_confirmed": "нет"})
    order = date(2026, 12, 11)
    assert confirmed_first_deal(path, "C-001", order) == (date(2024, 12, 11), "Реестр сделок:17")
    with pytest.raises(ValueError, match="подтверждённая дата"):
        confirmed_first_deal(path, "C-002", order)
