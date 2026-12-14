"""Р2.2: валидация профиля — структура, связи, полнота; отчёт всех ошибок сразу."""
import json
from functools import lru_cache
from importlib.resources import files

from jsonschema import Draft202012Validator, FormatChecker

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
        elif rule.get('type') in ['volume_containers', 'seasonal_line_clearance', 'loyalty']:
            errors.append(f"В правиле {rule_id} не задан процент (поле 'percent')")
    return errors