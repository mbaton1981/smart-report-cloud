"""Shared profile format for per-project management targets. No accounting data."""
from decimal import Decimal, InvalidOperation

FILENAME = "project-margin-targets.json"
DOMAIN = "margin-targets"
CAPABILITY = "margin_targets_v1"


def validate_plan(key, plan):
    if (not isinstance(key, str) or not key.strip() or len(key) > 256 or not key.isprintable()
            or not isinstance(plan, dict) or set(plan) != {"target", "price"}):
        raise ValueError("Неверный формат плана объекта")
    for field in ("target", "price"):
        value = plan[field]
        if field == "price" and value is None:
            continue
        try:
            number = Decimal(str(value))
            if (number.is_finite() and number == number.quantize(Decimal("0.01"))
                    and (0 <= number <= 100 if field == "target" else 0 < number <= Decimal("999999999.99"))):
                continue
        except (InvalidOperation, ValueError):
            pass
        raise ValueError("Проверьте цель маржи и цену договора")


def validate_record(key, record):
    if not isinstance(record, list) or len(record) != 1:
        raise ValueError("Неверный формат настроек маржи")
    validate_plan(key, record[0])
