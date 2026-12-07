"""Confirmed project plans and conservative suggestions from Swedish quotations."""
import re
from decimal import Decimal

from expense_documents import parse_invoice_money


def plan_values(*fields):
    values = []
    for field in fields:
        raw = str(field if field is not None else "").strip().replace("\u00a0", " ").replace("\u202f", " ")
        if not raw:
            values.append(None)
            continue
        if not re.fullmatch(r"(?:\d+|\d{1,3}(?: \d{3})+)(?:[.,]\d{1,2})?", raw):
            raise ValueError("Укажите положительное число или ноль, максимум два знака после запятой.")
        values.append(format(Decimal(raw.replace(" ", "").replace(",", ".")), "f"))
    if values[0] is None:
        raise ValueError("Укажите полную сумму согласованной оферты без НДС.")
    if values[1] is not None and Decimal(values[1]) > Decimal(values[0]):
        raise ValueError("Стоимость материалов для клиента превышает полную сумму оферты.")
    return values


def pdf_prices(text):
    candidates = {"total_net": [], "material_sales_net": []}
    for line in text.splitlines():
        line = " ".join(line.split())
        if re.search(r"\b(?:rot|avdrag|efter|delbelopp|delsumma)\b", line, re.I):
            continue
        if re.match(r"^(?:totalt(?:\s+belopp)?|totalsumma|offertsumma|summa)\b", line, re.I):
            key = "total_net"
        elif re.match(r"^(?:(?:bygg-?\s*&\s*VVS-?)?material(?:kostnad)?)\b", line, re.I):
            key = "material_sales_net"
        else:
            continue
        match = re.search(r"\b(exkl|inkl)\.?\s*moms\s*[):]*\s*([\d][\d\s.,]*)\s*(?:kr|SEK)\s*$", line, re.I)
        if match:
            amount = parse_invoice_money(match[2].strip())
            if amount is not None:
                candidates[key].append((amount, match[1].lower() == "inkl", line))
    result = {}
    for key, items in candidates.items():
        preferred = [item for item in items if not item[1]] or items
        if preferred and len({item[0] for item in preferred}) == 1:
            result[key] = preferred[0]
    return result
