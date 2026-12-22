"""Reconcile confirmed gross shares with a single printed VAT summary, in öre."""
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP
import re

from expense_documents import parse_invoice_money


def _apportion(amount, weights):
    """Largest remainder, stable in the original invoice's allocation order."""
    units = abs(int(amount * 100))
    total = sum(weights)
    quotients = [divmod(units * weight, total) for weight in weights]
    cents = [q for q, _ in quotients]
    order = sorted(range(len(weights)), key=lambda i: -quotients[i][1])
    for i in order[:units - sum(cents)]:
        cents[i] += 1
    sign = -1 if amount < 0 else 1
    return [Decimal(sign * value).scaleb(-2) for value in cents]


def proportional_split(text, parts, net, vat, rounding, due):
    """Return all rows or none. A matching effective rate alone is not evidence."""
    if (len(parts) < 2 or any(x is None or not x.is_finite() or x != x.quantize(Decimal("0.01"))
                              for x in (net, vat, rounding, due))
            or min(net, vat, due) <= 0 or net + vat + rounding != due or abs(rounding) >= 1):
        return None
    text = text.replace("\xa0", " ").replace("\u202f", " ").replace("\t", " ").replace("\r", "")
    label = r"\b(?:Moms(?:sats)?|VAT(?: rate)?) *:? *(\d{1,2}(?:[,.]\d{1,2})?) *%"
    # Text extraction can merge the neighbouring bank column into the VAT row.
    # Accept only the labelled Swedish IBAN/BIC suffix, never arbitrary trailing amounts.
    bank = r"(?: +IBAN *:? *SE(?: *[0-9]){22}(?: +BIC *:? *[A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?)?)?"
    summaries = re.findall(r"^ *" + label + r" +([\d .,]+) *\( *([\d .,]+) *\)" + bank + r" *$",
                           text, re.I | re.M)
    if len(summaries) != 1 or len(re.findall(label, text, re.I)) != 1:
        return None
    rate, tax, basis = map(parse_invoice_money, summaries[0])
    if not rate or tax != vat or basis != net:
        return None
    # At exactly half an öre suppliers can round ties to even. The printed
    # VAT must still agree exactly with both the register and the invoice.
    raw_tax = net * rate / 100
    if vat not in {raw_tax.quantize(Decimal("0.01"), rounding=rule)
                   for rule in (ROUND_HALF_UP, ROUND_HALF_EVEN)}:
        return None
    gross = [parse_invoice_money(str(part.get("gross_amount"))) for part in parts]
    if any(v is None or v <= 0 for v in gross) or sum(gross) != due:
        return None
    weights = [int(value * 100) for value in gross]
    # Allocate the stated net and rounding independently. VAT is the balancing
    # component of each row, so all three invoice totals are conserved exactly.
    result = []
    for part, amount, base, adjustment in zip(parts, gross, _apportion(net, weights),
                                               _apportion(rounding, weights)):
        tax = amount - adjustment - base
        if base <= 0 or tax < 0:
            return None
        row = dict(net_amount=str(base), vat_amount=str(tax), rounding_amount=str(adjustment))
        if any(part.get(k) not in (None, "") and parse_invoice_money(str(part[k])) != Decimal(v)
               for k, v in row.items()):
            return None
        result.append(row)
    return result
