"""Р2.1: загрузка профиля компании (catalog/price/rules/stock) из папки profiles/<name>."""
import csv
import json


def load_catalog(filepath):
    catalog = {}
    with open(filepath, mode='r', encoding='utf-8-sig') as file:
        reader = csv.DictReader(file)
        for row in reader:
            catalog[row['product_id']] = row
    return catalog


def load_prices(filepath):
    """Р2.1: загрузка прайса. F4: дубликат product_id — ошибка с номерами строк."""
    rows_by_id = {}
    with open(filepath, mode='r', encoding='utf-8-sig', newline='') as file:
        reader = csv.DictReader(file)
        for line_num, row in enumerate(reader, start=2):  # 1 = заголовок
            product_id = (row.get('product_id') or '').strip()
            if not product_id:
                raise ValueError(f"price.csv, строка {line_num}: пустой product_id")
            rows_by_id.setdefault(product_id, []).append((line_num, row))

    conflicts = {pid: locs for pid, locs in rows_by_id.items() if len(locs) > 1}
    if conflicts:
        details = "; ".join(
            f"product_id={pid!r}: строки {', '.join(str(n) for n, _ in locs)}"
            for pid, locs in conflicts.items()
        )
        raise ValueError(f"price.csv: конфликт цен (дублирующиеся product_id): {details}")

    return {pid: locs[0][1] for pid, locs in rows_by_id.items()}


def load_rules(filepath):
    with open(filepath, mode='r', encoding='utf-8') as file:
        return json.load(file)