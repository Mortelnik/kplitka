"""Р2.2: валидация профиля — структура, связи, полнота; отчёт всех ошибок сразу."""
import json
from collections import defaultdict
from datetime import date
from functools import lru_cache
from importlib.resources import files
from itertools import combinations

from jsonschema import Draft202012Validator, FormatChecker

from kp_plugin.engine.catalog_units import unit_code
from kp_plugin.engine.order_calculation import OrderBlocked


@lru_cache(maxsize=1)
def rules_validator():
    schema = json.loads(files("kp_plugin").joinpath("schemas/rules.schema.json").read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate_seafood_logistics(logistics):
    for error in rules_validator().iter_errors({"seafood_logistics": logistics}):
        path = "/rules/" + "/".join(str(part) for part in error.absolute_path)
        if error.validator == "required":
            field = next(field for field in error.validator_value if field not in error.instance)
            raise OrderBlocked("RULE_REQUIRED", f"{path}/{field}", f"Укажите поле «{field}» в правилах профиля.")
        raise OrderBlocked("RULE_INVALID", path, "Проверьте значение в правилах профиля.")


def _filled(value):
    return isinstance(value, str) and bool(value.strip())


def _pointer(*parts):
    return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def seller_name_conflict(rules_name, company):
    """Compare two populated names without discarding differences in legal form."""
    if not (_filled(rules_name) and _filled(company)):
        return None
    if rules_name.split() == company.split():
        return None
    return (f"Реквизиты продавца противоречат друг другу. Лист «Правила и поставка», "
            f"поле «Название продавца» — «{rules_name}». Лист «Реквизиты КП», "
            f"поле «Название компании» — «{company}».")


def _rule_errors(rules, add):
    def report(path, code, message):
        if path[-1] == "source_ref":
            add("SOURCE_REF_REQUIRED", _pointer(*path), "Укажите непустой источник записи.")
        else:
            add(code, _pointer(*path), message)

    for error in rules_validator().iter_errors(rules):
        path = ("rules", *error.absolute_path)
        if error.validator == "required":
            for field in error.validator_value:
                if field not in error.instance:
                    report((*path, field), "RULE_REQUIRED", f"Укажите поле «{field}» в правилах профиля.")
        else:
            report(path, "RULE_INVALID", f"Проверьте значение по схеме правил ({error.validator}).")


def _row_locations(rows, section, add):
    base = _pointer("data", section)
    if isinstance(rows, list):
        for index, row in enumerate(rows):
            yield None, f"{base}/{index}", row
    elif isinstance(rows, dict):
        for sku, group in sorted(rows.items(), key=lambda item: str(item[0])):
            path = _pointer("data", section, sku)
            if section != "catalog" and isinstance(group, list):
                for index, row in enumerate(group):
                    yield sku, f"{path}/{index}", row
            else:
                yield sku, path, group
    else:
        add("PROFILE_INVALID", base, "Укажите объект или список записей.")


def _profile_rows(profile, section, add):
    for sku, path, row in _row_locations(profile.get(section, {}), section, add):
        if not isinstance(row, dict):
            add("PROFILE_INVALID", path, "Укажите объект записи.")
            continue
        product_id = row.get("product_id", sku)
        if not _filled(product_id):
            add("SKU_REQUIRED", f"{path}/product_id", "Укажите артикул.")
        elif sku is not None and sku != product_id:
            add("SKU_MISMATCH", f"{path}/product_id", f"Артикул «{product_id}» не совпадает с ключом «{sku}».")
        yield product_id if _filled(product_id) else None, path, row


def _duplicate(identity, path, seen, add):
    if not _filled(identity):
        return
    if identity in seen:
        add("DUPLICATE_ID", path, f"Идентификатор «{identity}» уже указан в {seen[identity]}.")
    else:
        seen[identity] = path


def _fictional(row, path, add):
    value = row.get("is_fictional")
    if value is not True and not (isinstance(value, str) and value.strip().casefold() in {"да", "true", "вымышлено"}):
        add("FICTIONAL_MARKER_REQUIRED", f"{path}/is_fictional", "Явно отметьте, что данные вымышлены.")


def _check_price(row, path, product, add):
    dates = {}
    for field in ("valid_from", "valid_to"):
        value = row.get(field)
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError
            dates[field] = parsed
        except (TypeError, ValueError):
            add("PRICE_DATE_INVALID", f"{path}/{field}", "Укажите дату в формате ГГГГ-ММ-ДД.")
    try:
        price_unit = unit_code(row.get("unit"))
    except ValueError:
        add("PRICE_UNIT_INCOMPATIBLE", f"{path}/unit", "Укажите поддерживаемую единицу цены.")
    else:
        if product is not None:
            try:
                catalog_unit = unit_code(product.get("unit"))
            except ValueError:
                pass  # The catalog field has its own diagnostic.
            else:
                if (price_unit == "pcs") != (catalog_unit == "pcs"):
                    add("PRICE_UNIT_INCOMPATIBLE", f"{path}/unit",
                        f"Единица цены «{price_unit}» несовместима с единицей каталога «{catalog_unit}».")
    if len(dates) != 2:
        return None
    start, end = dates["valid_from"], dates["valid_to"]
    if start > end:
        add("PRICE_PERIOD_INVALID", f"{path}/valid_to", "Окончание действия цены раньше начала.")
        return None
    return start, end


def _rule_rows(rules):
    discounts = rules.get("discounts")
    logistics = rules.get("seafood_logistics")
    for path, rows, id_field in (
        ("/rules/discounts/rules", discounts.get("rules") if isinstance(discounts, dict) else None, "id"),
        ("/rules/delivery_tariffs", rules.get("delivery_tariffs"), "tariff_id"),
        ("/rules/seafood_logistics/tariffs", logistics.get("tariffs") if isinstance(logistics, dict) else None,
         "tariff_id"),
    ):
        if isinstance(rows, list):
            for index, row in enumerate(rows):
                if isinstance(row, dict):
                    yield f"{path}/{index}", row, id_field


def validate_normalized_profile(profile, *, require_fictional: bool = False) -> list[dict]:
    """Return all diagnostics in JSON Pointer order without changing the profile.

    Catalog maps SKUs to rows. Prices and stocks map SKUs to groups of rows.
    Any of these sections can also be a flat list of rows with product_id.
    Seller names are rules.seller_name and seller.company.
    """
    errors = set()

    def add(code, path, message):
        errors.add((path, code, message))

    def check_row(path, row):
        if not _filled(row.get("source_ref")):
            add("SOURCE_REF_REQUIRED", f"{path}/source_ref", "Укажите непустой источник записи.")
        if require_fictional:
            _fictional(row, path, add)

    if not isinstance(profile, dict):
        return [{"code": "PROFILE_INVALID", "field_path": "", "message_ru": "Укажите объект профиля."}]

    rules = profile.get("rules")
    _rule_errors(rules, add)
    seller = profile.get("seller")
    if isinstance(rules, dict):
        identifiers = defaultdict(dict)
        for path, row, id_field in _rule_rows(rules):
            check_row(path, row)
            _duplicate(row.get(id_field), f"{path}/{id_field}", identifiers[id_field], add)
        seller = profile.get("seller", rules.get("seller"))
        company = seller.get("company") if isinstance(seller, dict) else None
        conflict = seller_name_conflict(rules.get("seller_name"), company)
        if conflict:
            add("SELLER_DETAILS_CONFLICT", "/seller/company", conflict)
    if require_fictional:
        _fictional(seller if isinstance(seller, dict) else {}, "/seller", add)

    catalog, catalog_ids = {}, {}
    for sku, path, row in _profile_rows(profile, "catalog", add):
        check_row(path, row)
        _duplicate(sku, f"{path}/product_id", catalog_ids, add)
        try:
            unit_code(row.get("unit"))
        except ValueError:
            add("CATALOG_UNIT_INVALID", f"{path}/unit", "Укажите поддерживаемую единицу каталога.")
        if sku is not None:
            catalog.setdefault(sku, row)

    priced = set()
    periods = defaultdict(list)
    for section, id_field in (("prices", "price_id"), ("stocks", "line_id")):
        seen = {}
        for sku, path, row in _profile_rows(profile, section, add):
            check_row(path, row)
            _duplicate(row.get(id_field), f"{path}/{id_field}", seen, add)
            if sku is not None and sku not in catalog:
                add("PRODUCT_NOT_FOUND", f"{path}/product_id", f"Артикул «{sku}» отсутствует в каталоге.")
            if section == "prices":
                period = _check_price(row, path, catalog.get(sku), add)
                if sku is not None:
                    priced.add(sku)
                    if period is not None:
                        periods[sku].append((*period, path))

    for sku, row in catalog.items():
        if row.get("status") == "active" and sku not in priced:
            add("PRICE_NOT_FOUND", catalog_ids[sku], f"Для активного артикула «{sku}» нет записи в прайсе.")
    for sku, entries in periods.items():
        for (start, end, path), (other_start, other_end, other_path) in combinations(entries, 2):
            if start <= other_end and other_start <= end:
                add("PRICE_CONFLICT", f"{other_path}/valid_from", f"Период цены «{sku}» пересекается с {path}.")

    return [{"code": code, "field_path": path, "message_ru": message}
            for path, code, message in sorted(errors)]


def validate_profile(catalog, prices, rules):
    errors = []
    for product_id in catalog:
        if product_id not in prices:
            errors.append(f"Для продукта {product_id} нет цены в прайсе!")

    for rule in rules.get('discounts', {}).get('rules', []):
        rule_id = rule.get('id', 'Неизвестное правило')
        if 'percent' in rule:
            if not isinstance(rule['percent'], (int, float)):
                errors.append(f"В правиле {rule_id} процент должен быть числом, а не '{rule['percent']}'")
        elif rule.get('type') in ['volume_containers', 'seasonal_line_clearance', 'seasonal_full_stock', 'loyalty']:
            errors.append(f"В правиле {rule_id} не задан процент (поле 'percent')")
    return errors
