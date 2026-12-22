from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import threading
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from expense_categories import CATEGORY_UNCLASSIFIED, confirmed_expense_category


MIGRATION_ID = "supplier_documents_v1"
CENT = Decimal("0.01")
VALID_DOCUMENT_TYPES = {"invoice", "receipt", "credit_note", "transfer_receipt", "manual"}
VALID_REVIEW_STATUSES = {"draft", "requires_review", "confirmed"}
VALID_PAYMENT_STATUSES = {"unknown", "unpaid", "partially_paid", "paid"}
DOCUMENT_SOURCES = {
    "manual_upload": {"available": True, "label": "Ручная загрузка"},
    "email": {"available": False, "label": "E-post", "reason": "официальный коннектор и авторизация не настроены"},
    "kivra": {"available": False, "label": "Kivra", "reason": "официальный коннектор и авторизация не настроены"},
}


class DocumentExtractionError(RuntimeError):
    pass


class DuplicateDocumentError(ValueError):
    def __init__(self, matches: list[dict[str, Any]]):
        self.matches = matches
        super().__init__("Найдены возможные дубликаты документа.")


@dataclass(frozen=True)
class ExtractionResult:
    text: str
    method: str
    confidence: float | None
    pages: tuple[str, ...] = ()
    page_elements: tuple[tuple[dict[str, Any], ...], ...] = ()
    # One-based pages whose element coordinates came from a PDF rendered at 2x.
    ocr_pdf_pages: tuple[int, ...] = ()


def parse_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    text = str(value).strip().replace("\u00a0", " ")
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()")
    text = re.sub(r"[^0-9,.'+\-]", "", text)
    if not re.search(r"\d", text):
        return None
    if "," in text and "." in text:
        decimal_separator = "," if text.rfind(",") > text.rfind(".") else "."
        thousands_separator = "." if decimal_separator == "," else ","
        text = text.replace(thousands_separator, "").replace(decimal_separator, ".")
    elif "," in text:
        tail = text.rsplit(",", 1)[1]
        text = text.replace(",", ".") if len(tail) in (1, 2) else text.replace(",", "")
    elif text.count(".") > 1:
        parts = text.split(".")
        text = "".join(parts[:-1]) + "." + parts[-1] if len(parts[-1]) in (1, 2) else "".join(parts)
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    return -amount if negative else amount


def decimal_text(value: Decimal | str | int | float | None) -> str | None:
    amount = parse_decimal(value)
    if amount is None:
        return None
    return format(amount.quantize(CENT, rounding=ROUND_HALF_UP), ".2f")


def _label_value(lines: list[str], labels: str) -> str | None:
    pattern = re.compile(rf"^\s*(?:{labels})(?:\s*[:#№]\s*|\s+)(.*?)\s*$", re.IGNORECASE)
    for line in lines:
        match = pattern.match(line)
        if match and match.group(1):
            value = match.group(1).strip(" :#")
            if re.match(r"^(?:Fakturans|Faktura(?:nummer|datum)?|företagsinfo|Leverantör|Moms|Netto|Summa|Valuta)\b", value, re.IGNORECASE):
                continue
            return value or None
    return None


def _clean_extracted_text(value: Any) -> str:
    return str(value or "").translate({ord("\x00"): None, ord("\ufffe"): None, ord("\uffff"): None})


def _identity_key(value: str | None) -> str:
    normalized = unicodedata.normalize("NFKD", _clean_extracted_text(value).casefold())
    return "".join(character for character in normalized
                   if character.isalnum() and unicodedata.category(character) != "Mn")


def _is_invoice_recipient_caption(value: str) -> bool:
    return _identity_key(value) in {
        "mottagare", "moagare", "fakturamottagare", "fakturamoagare",
        "fakturaadress", "faktureringsadress", "fakturerattill",
        "betalningsavsandare", "kopare", "koparensadress", "buyer", "leveransadress", "forsakringstagare",
    }


# Some Swedish invoices put the unlabelled billing address immediately after
# OCR. "Leveransadress" on the other side can contain delivery instructions.
_BILLING_AFTER_OCR = re.compile(
    r"^Faktura(?:nr|nummer)\.?\s*:?[ \t]*(\d+)\nOCR(?:[ -]?nr)?\s*:?[ \t]*(\d+)\n"
    r"([^\n:@]{2,120}[ \t]+(?:AB|HB|KB|Aktiebolag))\n[^\n]{2,120}\n"
    r"\d{3} ?\d{2}[ \t]+[^\n]+\nKund(?:nr|nummer)\.?\s*:?[ \t]*\d+\b", re.I | re.M)
_SELLER_ADDRESS = re.compile(
    r"^(?:Post)?adress[ \t]*:?\n([^\n:@]{2,120}[ \t]+(?:AB|HB|KB|Aktiebolag))\n"
    r"(?:[^\n]{1,120}\n){1,3}\d{3} ?\d{2} [^\n]+\n"
    r"(?:(?!(?:Post)?adress\b|Bankgiro\b|Organisationsnr\b)[^\n]{1,140}\n){0,15}"
    r"Bankgiro\s*:?\s*\d{3,4}[- ]?\d{4}\n"
    r"Organisations(?:nr|nummer)\.?\s*:?\s*(\d{6}[- ]?\d{4})\n"
    r"Momsreg\.?\s*nr\.?\s*:?\s*(SE\d{12})\b", re.I | re.M)


def _address_text(text):
    return "\n".join(line.strip() for line in _clean_extracted_text(text).splitlines() if line.strip())


def registered_invoice_parties(pages):
    """Join a verified contact footer to the same invoice, never to a later attachment."""
    if not pages or len({p.get("attachment_index", 0) for p in pages}) != 1:
        return None
    headers, contacts = set(), {}
    for index, page in enumerate(pages):
        text = _address_text(page.get("text") or "")
        matches = _BILLING_AFTER_OCR.findall(text)
        if not matches:
            if index == 0:
                return None
            continue
        headers.update(matches)
        for seller, org, vat in _SELLER_ADDRESS.findall(text):
            digits = re.sub(r"\D", "", org)
            if vat.upper() != "SE" + digits + "01":
                return None
            contacts[(seller, digits, vat.upper())] = page
    if len(headers) != 1 or len(contacts) != 1:
        return None
    invoice, ocr, buyer = next(iter(headers))
    (seller, digits, vat), page = next(iter(contacts.items()))
    if _identity_key(seller) == _identity_key(buyer):
        return None
    return dict(invoice_number=invoice, payment_reference=ocr, recipient_name=buyer,
                supplier_name=seller, supplier_org_number=digits[:6] + "-" + digits[6:],
                supplier_vat_number=vat, page=page.get("page", 1),
                attachment_index=page.get("attachment_index", 0))


def _invoice_recipient_details(text: str) -> tuple[str, str] | None:
    billed = _BILLING_AFTER_OCR.search(_address_text(text))
    if billed:
        return billed[3], "OCR / Kundnr"
    lines = [line.strip() for line in _clean_extracted_text(text).replace("\r", "\n").split("\n")
             if line.strip()]
    for index, line in enumerate(lines):
        caption, separator, inline_value = line.partition(":")
        if re.fullmatch(r"Fakturaadress\s*Kundnummer", caption, re.I):
            caption = "Fakturaadress"
        if not _is_invoice_recipient_caption(caption.strip()):
            continue
        if separator and inline_value.strip():
            return inline_value.strip(), caption.strip()
        for candidate in lines[index + 1:index + 5]:
            if _is_invoice_recipient_caption(candidate) or re.match(r"^Fakturanummer\b", candidate, re.I):
                break
            if (not re.search(r"[A-Za-zÅÄÖåäö]", candidate)
                    or re.search(r"\d|[:/@]", candidate)
                    or len(re.findall(r"[A-Za-zÅÄÖåäö]+", candidate)) < 2):
                continue
            return candidate, caption.strip()
    return None


def invoice_currency_suggestion(fields):
    """Suggest a currency from an ambiguous kr total and the billing address."""
    if fields.get("document_type") != "invoice" or fields.get("currency_code") not in (None, "", "UNKNOWN"):
        return None
    text = _clean_extracted_text(fields.get("raw_text"))
    if re.search(r"\b(?:SEK|NOK|DKK|ISK|EUR|USD|GBP|CHF|PLN)\b", text, re.IGNORECASE):
        return None
    total = parse_invoice_money(fields.get("gross_amount"))
    if total is None or not any(
        parse_invoice_money(match[1]) == total for match in re.finditer(
            r"^[ \t]*(?:Invoice[ \t]+total|Total|Amount[ \t]+due)[ \t]*:?[ \t]*(.+?kr)[ \t]*$",
            text, re.IGNORECASE | re.MULTILINE,
        )
    ):
        return None

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    billing_headers = [index for index, line in enumerate(lines) if re.fullmatch(r"Bill to\s*:?", line, re.IGNORECASE)]
    if len(billing_headers) != 1:
        return None
    address = lines[billing_headers[0] + 1:billing_headers[0] + 8]
    countries = {"sweden": ("SEK", r"\d{3} ?\d{2}"),
                 "denmark": ("DKK", r"\d{4}"), "norway": ("NOK", r"\d{4}")}
    for postcode_line, country in zip(address, address[1:]):
        if re.match(r"(?:Ship to|Subtotal|Total|Amount due)\b", postcode_line, re.IGNORECASE):
            break
        if country.casefold() in countries:
            currency, postcode = countries[country.casefold()]
            if re.search(rf"(?<!\d){postcode}(?!\d)", postcode_line):
                return currency, f"Предложено {currency}: итог в kr, страна в адресе плательщика — {country}."
            break
    return None


def _invoice_footer_registration_blocks(page, recipient_name: str | None = None):
    lines = [line.strip() for line in _clean_extracted_text(page.get("text") or "").splitlines()
             if line.strip()]
    recipient_key = _identity_key(recipient_name)
    for number_index, line in enumerate(lines):
        match = re.fullmatch(r"(\d{6})[- ]?(\d{4})", line)
        if not match:
            continue
        registration_number = f"{match.group(1)}-{match.group(2)}"
        for name_index in range(number_index - 1, max(-1, number_index - 6), -1):
            name = lines[name_index]
            name_key = _identity_key(name)
            if (not name_key or name_key == recipient_key or re.search(r"\d|[:/@]", name)
                    or len(re.findall(r"[A-Za-zÅÄÖåäö]+", name)) < 2
                    or not re.fullmatch(r"[A-Za-zÅÄÖåäö&.'’()\- ]{3,120}", name)):
                continue
            if not any(_identity_key(previous) == name_key for previous in lines[:name_index]):
                continue
            yield {
                "name": name,
                "registration_number": registration_number,
                "source": {
                    "page": page.get("page", 1),
                    "text": line,
                    "caption": "unlabelled organisation number",
                    "kind": "seller_registration_block",
                },
            }
            break


_ENGLISH_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_ENGLISH_DATE = re.compile(r"([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})")
_SWEDISH_MONTHS = ("januari", "februari", "mars", "april", "maj", "juni",
                   "juli", "augusti", "september", "oktober", "november", "december")
_SWEDISH_DATE = re.compile(r"(\d{1,2})\s+([a-zA-Z]{3,9})\.?\s+(\d{4})")
_ENGLISH_INVOICE_COLUMNS = ("invoice #", "invoice date", "terms", "due date", "currency")


def _date_value(value: str | None) -> str | None:
    if not value:
        return None
    swedish_date = _SWEDISH_DATE.fullmatch(value.strip())
    if swedish_date:
        day, name, year = swedish_date.groups()
        for month, full in enumerate(_SWEDISH_MONTHS, 1):
            if name.casefold() in (full, full[:3]) or (month == 9 and name.casefold() == "sept"):
                try:
                    return datetime(int(year), month, int(day)).date().isoformat()
                except ValueError:
                    return None
        return None
    english_date = _ENGLISH_DATE.fullmatch(value.strip())
    if english_date:
        name, day, year = english_date.groups()
        for month, full_name in enumerate(_ENGLISH_MONTHS, 1):
            if name.casefold() in (full_name.casefold(), full_name[:3].casefold()):
                try:
                    return datetime(int(year), month, int(day)).strftime("%Y-%m-%d")
                except ValueError:
                    return None
        return None
    match = re.search(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", value)
    if match:
        year, month, day = map(int, match.groups())
    else:
        compact = re.fullmatch(r"\s*(\d{4})(\d{2})(\d{2})\s*", value)
        if compact:
            year, month, day = map(int, compact.groups())
        else:
            match = re.search(r"\b(\d{2})-(\d{2})-(\d{2})\b", value)
        if not compact and match:
            short_year, month, day = map(int, match.groups())
            # Swedish YY-MM-DD uses a fixed pivot: 00-49 -> 2000s, 50-99 -> 1900s.
            year = 2000 + short_year if short_year < 50 else 1900 + short_year
        elif not compact:
            match = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", value)
            if not match:
                return None
            day, month, year = map(int, match.groups())
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


_PRINTED_AMOUNT = r"-?(?:\d{1,3}(?:[ \xa0\u202f]\d{3})+|\d+)[.,]\d{2}"


def _paid_order_summary(text):
    """A combined store order and terminal receipt must document full payment."""
    if len(re.findall(r"^\s*Orderbekräftelse\s*$", text, re.I | re.M)) != 1:
        return None
    if len(re.findall(r"^--- [^\n]+ ---$", text, re.M)) > 1:
        return None
    if len(re.findall(r"^[ \t]*Betald summa\b", text, re.I | re.M)) != 1:
        return None
    amount = rf"({_PRINTED_AMOUNT})"
    block = re.search(
        rf"^Sum[ \t]+{amount}[ \t]+{amount}[ \t]+{amount}\s+"
        rf"Totalt inkl\.? moms[ \t]+{amount}\s+Terminal[ \t]+{amount}\s+"
        rf"Betald summa[ \t]+{amount}\s+Återstår att betala[ \t]+{amount}\s+"
        r"Kortbetalningsinformation\s*$", text, re.M | re.I)
    if not block:
        return None
    net, vat, gross, total, terminal, paid, due = map(parse_invoice_money, block.groups())
    if net + vat == gross == total == terminal == paid and gross > 0 and due == 0:
        return {"net_amount": net, "vat_amount": vat, "gross_amount": gross, "amount_due": due}
    return None


def non_invoice_document_type(text: str) -> str | None:
    headings = [line.strip() for line in (text or "").splitlines() if line.strip() and not line.startswith("---")]
    header = "\n".join(headings[:60])
    if re.search(
            r"^\s*Beslut\s+om\s+(?:trängselskatt|fordonsskatt(?:\s+och\s+avgifter)?|"
            r"infrastrukturavgift)\s*$",
            header, re.IGNORECASE | re.MULTILINE):
        return "tax_decision"
    if re.search(r"^\s*ORDERBEKRÄFTELSE\s*$", header, re.IGNORECASE | re.MULTILINE):
        if not _paid_order_summary(text):
            return "order_confirmation"
    return None


def parse_document_text(text: str) -> dict[str, Any]:
    lines = [line.strip() for line in _clean_extracted_text(text).replace("\r", "\n").split("\n")
             if line.strip()]
    full_text = "\n".join(lines)
    lower_text = full_text.casefold()
    receipt_heading = any(re.fullmatch(
        r"kvitto|receipt|kassakvitto|kontantnota", line, re.IGNORECASE) for line in lines[:3])
    non_invoice_type = non_invoice_document_type(full_text)
    is_transfer_receipt = bool(re.search(
        r"payment\s+(?:confirmation|receipt|proof)|transfer\s+(?:confirmation|receipt|proof|date|amount)|"
        r"transaction\s+(?:confirmation|receipt|date|amount)|betalningsbekräftelse|betalningsbekraftelse|"
        r"överföringsbekräftelse|overforingsbekraftelse|banköverföring|bankoverforing|bank\s+transfer",
        lower_text,
    ))

    supplier_name = _label_value(lines, r"Leverantör|Leverantor|Supplier|Seller|Säljare|Saljare")
    if non_invoice_type:
        supplier_name = None
    if is_transfer_receipt and supplier_name and re.sub(r"[^a-z0-9]+", "", supplier_name.casefold()) in {"lunar", "lunarbank"}:
        supplier_name = None
    supplier_org_number = _label_value(lines, r"Leverantörens\s+Org\.?\s*nr|Leverantorens\s+Org\.?\s*nr|Org\.?\s*nr|Organisationsnummer")
    supplier_vat_number = _label_value(lines, r"VAT(?:\s*(?:no\.?|number|nr))?|Momsreg\.?\s*nr")
    if non_invoice_type:
        supplier_org_number = None
        supplier_vat_number = None
    invoice_number = _label_value(lines, r"Fakturanummer|Faktura\s*nr|Invoice\s*(?:number|no\.?)")
    payment_reference = _label_value(
        lines, r"OCR(?:-nummer)?|Betalningsreferens|Payment\s*reference|Transaction\s*ID")
    order_number = _label_value(lines, r"Ordernummer|Order\s*(?:#|nr\.?|no\.?|number)")
    document_date = _date_value(_label_value(
        lines, r"Fakturadatum|Invoice\s*date|Date\s+of\s+issue|Kvitto(?:datum)?|Document\s*date|Date"))
    if is_transfer_receipt:
        transfer_date = _date_value(_label_value(
            lines, r"Transfer\s+date|Transaction\s+date|Överföringsdatum|Overforingsdatum|Transaktionsdatum|Datum|Date"
        ))
        document_date = transfer_date or document_date
    due_date = _date_value(_label_value(lines, r"Förfallodatum|Forfallodatum|Due\s*date|Date\s+due|Payment\s*due"))

    net_raw = _label_value(lines, r"Netto|Belopp\s+ex(?:kl)?\.?\s*moms|Summa\s+exkl\.?\s*moms|Amount\s+excl\.?\s*VAT")
    due_raw = _label_value(
        lines, r"A(?:tt)?\s+betala|Summa\s+att\s+betala|Belopp\s+att\s+betala|Amount\s+due")
    gross_labels = (
        r"Summa\s+totalt|Total\s+inkl\.?\s*moms|Summa\s+inkl\.?\s*moms|"
        r"Totalbelopp|Total\s+amount|Dokumentets\s+total|Totalt")
    if receipt_heading:
        gross_labels += r"|Total"
    gross_raw = _label_value(lines, gross_labels)
    vat_total_raw = _label_value(lines, r"Moms\s+totalt|Total\s+moms|Total\s+VAT|Momsbelopp")

    vat_lines: list[dict[str, str]] = []
    for line in lines:
        rate_first = re.fullmatch(r"(?:Moms|VAT)\s+(25|12|6|0)\s*%\s*:?\s+(-?[\d][\d\s.,']*)(?:\s+(?:SEK|kr))?", line, re.IGNORECASE)
        amount_first = re.fullmatch(r"(-?[\d][\d\s.,']*)\s+(25|12|6|0)\s*%\s+(?:Moms|VAT)", line, re.IGNORECASE)
        match = rate_first or amount_first
        if match:
            if rate_first:
                rate, raw_amount = match.groups()
            else:
                raw_amount, rate = match.groups()
            amount = parse_decimal(raw_amount)
            if amount is not None:
                vat_lines.append({"rate": rate, "amount": decimal_text(amount) or "0.00"})

    vat_total = parse_decimal(vat_total_raw)
    if vat_lines and vat_total is None:
        unique_vat_lines = list({
            (item["rate"], item["amount"]): item for item in vat_lines
        }.values())
        vat_total = sum(
            (parse_decimal(item["amount"]) or Decimal(0) for item in unique_vat_lines),
            Decimal(0),
        )
    elif vat_total is None and re.search(r"\bingen moms\b|\bno vat\b|\bvat exempt\b", lower_text):
        vat_total = Decimal(0)

    net_amount = parse_decimal(net_raw)
    gross_amount = parse_decimal(gross_raw)
    amount_due = parse_decimal(due_raw)
    transfer_amount = None
    if is_transfer_receipt:
        transfer_amount_raw = _label_value(
            lines,
            r"Transfer\s+amount|Amount\s+transferred|Transaction\s+amount|"
            r"Överfört\s+belopp|Overfort\s+belopp|Belopp|Amount",
        )
        transfer_amount = parse_decimal(transfer_amount_raw)
        if transfer_amount is None:
            currency_amounts = []
            for line in lines:
                match = re.search(
                    r"(?<!\d)(-?(?:\d{1,3}(?:[ \u00a0']\d{3})+|\d+)(?:[,.]\d{2})?)\s*(?:SEK|kr)\b",
                    line,
                    re.IGNORECASE,
                )
                if match:
                    amount = parse_decimal(match.group(1))
                    if amount is not None:
                        currency_amounts.append(amount)
            if len(currency_amounts) == 1:
                transfer_amount = currency_amounts[0]

        gross_amount = transfer_amount
        net_amount = None
        vat_total = None
        amount_due = None
        vat_lines = []

    currency_match = re.search(r"\b(SEK|EUR|NOK|DKK|USD|GBP|CHF|PLN)\b", full_text, re.IGNORECASE)
    if currency_match:
        currency = currency_match.group(1).upper()
    elif re.search(r"\b(?:kr|kronor)\b", full_text, re.IGNORECASE):
        currency = "SEK"
    else:
        currency = "UNKNOWN"

    is_credit_note = bool(re.search(r"kreditfaktura|credit\s+note|credit\s+invoice", lower_text))
    has_invoice_identity = (
        re.search(r"(?:fakturanummer|invoice\s*(?:number|no\.?))\s*:", full_text, re.IGNORECASE)
        and re.search(r"(?:fakturadatum|faktureringsdatum|invoice\s*date)\s*:",
                      full_text, re.IGNORECASE)
        or any(line.casefold() == "invoice" for line in lines[:3])
        and re.search(r"^Invoice\s*#\s*$", full_text, re.IGNORECASE | re.MULTILINE)
        and re.search(r"^Invoice\s+Date\s*$", full_text, re.IGNORECASE | re.MULTILINE)
    )
    is_receipt = bool(_paid_order_summary(full_text)) or (receipt_heading or bool(re.search(
        r"kvitto|receipt|kassakvitto|\bkontantnota\b", lower_text)) and not has_invoice_identity)
    reverse_charge = bool(re.search(r"omvänd\s+skattskyldighet|omvand\s+skattskyldighet|reverse\s+charge", lower_text))
    if non_invoice_type:
        invoice_number = None
        document_date = None
        due_date = None
        payment_reference = None
    reasons = []
    if is_transfer_receipt:
        reasons.append("Распознана квитанция банковского перевода, а не фактура; проверьте получателя и связь с расходом.")
        if not supplier_name:
            reasons.append("Поставщик не определён. Lunar распознан как банк/логотип и не подставлен как поставщик.")
        if not document_date:
            reasons.append("Дата перевода не найдена; проверьте её по оригиналу.")
        if transfer_amount is None:
            reasons.append("Сумма перевода не найдена; проверьте её по оригиналу.")
        reasons.append("Нетто и НДС не вычислялись: квитанция перевода не даёт основания для расчёта НДС.")
    else:
        if not supplier_name:
            reasons.append("Поставщик не удалось надёжно определить; проверьте и заполните поле вручную.")
        if re.search(r"köpare|kopare|buyer", lower_text) and not supplier_name:
            reasons.append("Найдены данные покупателя, но они не подтверждают имя поставщика.")
        if not full_text:
            reasons.append("В документе не распознан текст; заполните поля вручную по оригиналу.")
        if not document_date:
            reasons.append("Дата фактуры/чека не распознана; проверьте её по оригиналу.")
        if not invoice_number and not is_credit_note:
            reasons.append("Номер фактуры не распознан; проверьте его по оригиналу.")
        if currency == "UNKNOWN":
            reasons.append("Валюта не распознана; выберите её вручную.")
        if net_amount is None:
            reasons.append("Сумма без НДС не найдена; проверьте её по оригиналу. Оценочное значение не подставлялось.")
        if gross_amount is None:
            reasons.append("Итоговая сумма не распознана; проверьте её по оригиналу.")
        if reverse_charge:
            reasons.append("Обнаружено указание на обратное начисление НДС; проверьте его по оригиналу.")

    if not is_transfer_receipt and net_amount is not None and vat_total is not None and gross_amount is not None:
        difference = (net_amount + vat_total - gross_amount).copy_abs()
        if difference > Decimal("0.02"):
            reasons.append(f"Нетто + НДС отличаются от итога на {decimal_text(difference)}.")
    elif not is_transfer_receipt and net_amount is not None and gross_amount is not None and vat_total is None and abs(net_amount - gross_amount) > Decimal("0.02"):
        reasons.append("НДС не удалось установить для проверки общей суммы.")
    if not is_transfer_receipt and vat_total_raw and vat_lines:
        stated_vat = parse_decimal(vat_total_raw)
        if stated_vat is not None and abs(stated_vat - vat_total) > Decimal("0.02"):
            reasons.append("Общая сумма НДС не совпадает с суммой строк по ставкам.")

    return {
        "supplier_name": supplier_name,
        "supplier_org_number": supplier_org_number,
        "supplier_vat_number": supplier_vat_number,
        "document_type": non_invoice_type or (
            "transfer_receipt" if is_transfer_receipt else
            "credit_note" if is_credit_note else "receipt" if is_receipt else "invoice"
        ),
        "non_invoice_document_type": non_invoice_type,
        "expense_category": "Квитанция перевода" if is_transfer_receipt else None,
        "suggested_verification_status": "requires_review" if is_transfer_receipt else None,
        "document_date": document_date,
        "due_date": due_date,
        "invoice_number": invoice_number,
        "payment_reference": payment_reference,
        "order_number": order_number,
        "currency_code": currency,
        "net_amount": decimal_text(net_amount),
        "vat_amount": decimal_text(vat_total),
        "gross_amount": decimal_text(gross_amount),
        "transfer_amount": decimal_text(transfer_amount),
        "amount_due": decimal_text(amount_due),
        "vat_lines": vat_lines,
        "reverse_charge": reverse_charge,
        "review_reasons": reasons,
        "raw_text": full_text,
    }


def parse_invoice_money(value):
    text = str(value or "").strip().replace("−", "-").replace("\u00a0", " ").replace("\u202f", " ")
    text = re.sub(r"\s*[*†]+\s*$", "", text)
    currency = r"SEK|EUR|NOK|DKK|USD|GBP|CHF|PLN|kr|[$€£]"
    text = re.sub(rf"^(?:{currency})\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(rf"\s*(?:{currency})\s*$", "", text, flags=re.IGNORECASE)
    pattern = (
        r"-?(?:\d+(?:[,.]\d{1,2})?|\d{1,3}(?:[ ']\d{3})+(?:[,.]\d{1,2})?"
        r"|\d{1,3}(?:\.\d{3})+,\d{1,2}|\d{1,3}(?:,\d{3})+\.\d{1,2})"
    )
    return parse_decimal(text) if re.fullmatch(pattern, text) else None


def _receipt_line_amount_total(text: str, currency_code: str | None) -> Decimal | None:
    if currency_code != "USD":
        return None
    lines = [line.strip() for line in (text or "").splitlines()]
    header_index = next((index for index, line in enumerate(lines)
                         if re.search(r"\bDescription\b", line, re.IGNORECASE)
                         and re.search(r"\bAmount\b", line, re.IGNORECASE)), None)
    if header_index is None:
        return None
    total_index = next((index for index in range(header_index + 1, len(lines))
                        if re.match(r"^Total(?:\s+amount)?\b", lines[index], re.IGNORECASE)), None)
    if total_index is None:
        return None
    values = [
        parse_invoice_money(match.group(1))
        for line in lines[header_index + 1:total_index]
        for match in re.finditer(r"\$\s*(-?\d{1,3}(?:,\d{3})*(?:\.\d{2})?)", line)
    ]
    if not values or any(value is None for value in values):
        return None
    return sum(values, Decimal(0))


def invoice_layout_rows(elements, caption_patterns=()):
    def separate_captions(left, right):
        return (any(re.fullmatch(rf"(?:{pattern})\s*:?", left, re.IGNORECASE) for pattern in caption_patterns)
                and any(re.fullmatch(rf"(?:{pattern})\s*:?", right, re.IGNORECASE) for pattern in caption_patterns))

    rows = []
    for element in sorted(elements, key=lambda item: (item["y0"], item["x0"])):
        center = (element["y0"] + element["y1"]) / 2
        row = next((item for item in reversed(rows[-3:]) if abs(item[0] - center) <= 3), None)
        if row is None:
            row = [center, []]
            rows.append(row)
        row[1].append(element)
    result = []
    for _, words in rows:
        runs = []
        for word in sorted(words, key=lambda item: item["x0"]):
            word_height = max(1, word["y1"] - word["y0"])
            if (runs and word["x0"] - runs[-1]["x1"] < max(6, word_height * 1.2)
                    and not separate_captions(runs[-1]["text"], word["text"])):
                run = runs[-1]
                run["text"] += " " + word["text"]
                run["x1"] = max(run["x1"], word["x1"])
                run["y1"] = max(run["y1"], word["y1"])
            else:
                runs.append(dict(word))
        result.append(runs)
    for row in result:
        for cell in list(row):
            if cell not in row:
                continue
            adjacent = []
            for other_row in result:
                if other_row is row:
                    continue
                for other in other_row:
                    overlap = min(cell["y1"], other["y1"]) - max(cell["y0"], other["y0"])
                    height = max(1, min(cell["y1"] - cell["y0"], other["y1"] - other["y0"]))
                    gap = other["x0"] - cell["x1"]
                    if (0 <= gap < max(6, height * 1.2) and overlap / height > 0.6
                            and not separate_captions(cell["text"], other["text"])):
                        adjacent.append((gap, other_row, other))
            if adjacent:
                _, other_row, other = min(adjacent, key=lambda item: item[0])
                cell["text"] += " " + other["text"]
                cell["x1"] = other["x1"]
                cell["y0"] = min(cell["y0"], other["y0"])
                cell["y1"] = max(cell["y1"], other["y1"])
                other_row.remove(other)
    result = [sorted(row, key=lambda item: item["x0"]) for row in result if row]
    result.sort(key=lambda row: min(item["y0"] for item in row))
    return result


def _legacy_beijer_number(rows):
    if not any(cell["text"].strip().casefold() == "beijer byggmaterial ab"
               for row in rows for cell in row):
        return None
    for heading, labels in zip(rows[:5], rows[1:6]):
        if (len(heading) == 2 and heading[0]["text"].strip().casefold() == "faktura"
                and re.fullmatch(r"\d{12}", heading[1]["text"].strip())
                and {cell["text"].strip().casefold() for cell in labels} >= {"kundnr", "fakturanr"}):
            return heading[1]
    return None


def _legacy_beijer_totals(rows):
    captions = ("fakturadatum", "förfallodatum", "avgift", "summa exkl.moms",
                "moms kr", "moms %", "öresutj.", "att betala")
    for heading, values in zip(rows, rows[1:]):
        if tuple(cell["text"].strip().casefold().replace("exkl. moms", "exkl.moms")
                 for cell in heading) != captions:
            continue
        if (len(values) not in (8, 9)
                or min(cell["y0"] for cell in values) - max(cell["y1"] for cell in heading) > 24
                or not all(re.fullmatch(r"\d{2}-\d{2}-\d{2}", cell["text"]) for cell in values[:2])):
            continue
        net, vat, rate, adjustment, currency, payable = values[-6:]
        rounding = adjustment["text"].strip()
        if rounding.endswith("-"):
            rounding = "-" + rounding[:-1]
        amounts = [parse_invoice_money(value) for value in
                   (net["text"], vat["text"], rate["text"], rounding, payable["text"])]
        net_amount, vat_amount, vat_rate, rounding_amount, amount_due = amounts
        if (None in amounts or currency["text"].strip().upper() != "SEK"
                or not Decimal(0) <= vat_rate <= Decimal(100)
                or net_amount + vat_amount + rounding_amount != amount_due):
            continue
        return {
            "net_amount": (net_amount, net, heading[3]),
            "vat_amount": (vat_amount, vat, heading[4]),
            "vat_rate": (vat_rate, rate, heading[5]),
            "rounding_amount": (rounding_amount, adjustment, heading[6]),
            "amount_due": (amount_due, payable, heading[7]),
        }
    return {}


def _legacy_beijer_order_lines(rows):
    lines, sources = [], []
    for row in rows:
        text = " ".join(cell["text"] for cell in row)
        delivery = re.match(r"^Lev\.dat\s+\d{6}\b.*?\bFS\s*nr\s+(\d+-\d+)\b", text, re.IGNORECASE)
        marker = re.match(r"^Lev\.adr\s+(P\s*\d{4,6})(?=\s|$)", text, re.IGNORECASE)
        references = re.findall(r"\bMärke\s*/\s*Ordnr\.?\s+(P\s*\d{4,6})(?=\s|$)", text, re.IGNORECASE)
        if delivery:
            identifier = delivery[1]
            cell = next(item for item in row if identifier in item["text"])
            lines.append(f"Order nr: {identifier}")
            kind = "order_header"
        elif marker and all(normalize_object_marking(other) == normalize_object_marking(marker[1])
                            for other in references):
            cell = row[0]
            lines.append(f"Proj.nr.: {marker[1]}")
            kind = "order_header"
        elif re.match(r"^Totalt\s+följesedel\b", text, re.IGNORECASE) and len(row) > 1:
            cell = row[-1]
            if parse_invoice_money(cell["text"]) is None:
                continue
            lines.append(f"Summa order: {cell['text']}")
            kind = "order_total"
        else:
            continue
        sources.append({"box": [cell[axis] for axis in ("x0", "y0", "x1", "y1")], "kind": kind})
    return lines, sources


def invoice_order_lines(rows):
    if _legacy_beijer_number(rows):
        return _legacy_beijer_order_lines(rows)
    captions = (
        r"Proj\s*\.\s*nr\s*\.?|Märkning|Ert\s+ordernr", r"Sälj\s*\.\s*ordnr\s*\.?",
        r"Order\s*(?:nr\.?|no\.?|number|#)|Ordernummer|Order\b", r"Summa\s+order(?:\s+exkl\.?\s*moms)?",
        r"Moms\s+order(?:\s+\d+(?:[,.]\d+)?\s*%)?",
    )
    lines = []
    sources = []
    for row in rows:
        for index, cell in enumerate(row):
            for caption in captions:
                match = re.fullmatch(rf"({caption})(?:\s*:\s*|\s+)?(.*?)", cell["text"].strip(), re.IGNORECASE)
                if not match:
                    continue
                label, value = match.groups()
                value_cell = cell
                if not value:
                    if not cell["text"].rstrip().endswith(":") and not re.match(r"Summa\s+order|Märkning|Ert\s+ordernr", label, re.IGNORECASE):
                        continue
                    candidates = row[index + 1:]
                    if re.match(r"Summa\s+order", label, re.IGNORECASE):
                        candidates = [item for item in candidates if parse_invoice_money(item["text"]) is not None]
                        if len(candidates) != 1:
                            continue
                    if not candidates:
                        continue
                    value_cell = candidates[0]
                    value = value_cell["text"]
                if re.fullmatch(r"Märkning|Ert\s+ordernr", label, re.IGNORECASE):
                    label = "Proj.nr."
                elif label.casefold() == "order":
                    label = "Order nr"
                lines.append(f"{label}: {value}")
                sources.append({"box": [value_cell[axis] for axis in ("x0", "y0", "x1", "y1")],
                                "kind": "order_total" if re.match(r"Summa\s+order", label, re.IGNORECASE) else "order_header"})
                break
    header_patterns = (
        ("order", re.compile(r"Sälj\s*\.\s*ordnr\s*\.?", re.IGNORECASE)),
        ("project", re.compile(
            r"Proj\s*\.\s*nr\s*\.?|Märke\s*/\s*Ordnr\s*\.?|Märkning|Ert\s+ordernr",
            re.IGNORECASE,
        )),
    )
    for row_index, row in enumerate(rows[:-1]):
        headers = []
        for cell in row:
            text = cell["text"].strip()
            for kind, pattern in header_patterns:
                if re.fullmatch(rf"{pattern.pattern}\s*:?", text, re.IGNORECASE):
                    headers.append((kind, cell))
                    break
        if not headers:
            continue
        values_row = rows[row_index + 1]
        row_height = max(cell["y1"] - cell["y0"] for cell in row)
        gap = min(cell["y0"] for cell in values_row) - max(cell["y1"] for cell in row)
        if gap < 0 or gap > max(24, row_height * 3):
            continue
        headers.sort(key=lambda item: (item[1]["x0"] + item[1]["x1"]) / 2)
        centers = [(cell["x0"] + cell["x1"]) / 2 for _, cell in headers]
        for index, (kind, header) in enumerate(headers):
            lower = float("-inf") if index == 0 else (centers[index - 1] + centers[index]) / 2
            upper = float("inf") if index == len(headers) - 1 else (centers[index] + centers[index + 1]) / 2
            candidates = [
                cell for cell in values_row
                if lower <= (cell["x0"] + cell["x1"]) / 2 < upper
                and cell["text"].strip()
            ]
            if len(candidates) != 1:
                continue
            value_cell = candidates[0]
            value = value_cell["text"].strip()
            if kind == "order":
                if not re.fullmatch(r"[\w./-]+", value):
                    continue
                label = "Sälj.ordnr."
            else:
                if not re.fullmatch(r"[\w./-]+", value):
                    continue
                label = "Proj.nr."
            lines.append(f"{label}: {value}")
            sources.append({
                "box": [value_cell[axis] for axis in ("x0", "y0", "x1", "y1")],
                "kind": "order_header",
            })
    ordered = sorted(
        zip(lines, sources),
        key=lambda item: (item[1]["box"][1], item[1]["box"][0]),
    )
    return [line for line, _source in ordered], [source for _line, source in ordered]


def invoice_seller_blocks(cells, page):
    candidates = []
    width = max((cell["x1"] for cell in cells), default=1)
    height = max((cell["y1"] for cell in cells), default=1)
    recipient = _invoice_recipient_details(page.get("text") or "")
    recipient_key = _identity_key(recipient[0]) if recipient else ""
    registered_company = re.compile(
        r"(?:^|[,|])\s*(?P<name>[A-ZÅÄÖ0-9][A-ZÅÄÖa-zåäö0-9&.'’()\- ]{1,100}?"
        r"\b(?:AB|HB|KB|Aktiebolag|Ltd\.?|GmbH|AS|Inc\.?))"
        r"(?P<branch>\s+Norge\s*,\s*Sverige\s+filial)?(?=,|\s|$)",
        re.IGNORECASE,
    )
    for cell in cells:
        value = cell["text"].strip()
        if recipient_key and _identity_key(value) == recipient_key:
            continue
        if any(
                (_is_invoice_recipient_caption(other["text"])
                 or re.match(r"^(?:Faktura(?:mottagare|adress)|Mottagare|Fakturerat\s+till|Faktureringsadress|Betalningsavsändare|Köparens\s+adress|Köpare|Buyer|Leveransadress)\b",
                             other["text"], re.IGNORECASE))
                and abs(other["x0"] - cell["x0"]) < 24
                and 0 <= cell["y0"] - other["y0"] < 100
                for other in cells):
            continue
        for registered in registered_company.finditer(value):
            name = re.sub(r"\s*,\s*", ", ",
                          registered.group("name") + (registered.group("branch") or "")).strip()
            identity = invoice_supplier_identifiers(page, name)
            if identity["values"]:
                candidates.append((99 if registered.group("branch") else 98,
                                   name, page, cell, "seller_registration_block"))
        if re.fullmatch(r"(?:Post|Besöks)?adress\s*:?", value, re.IGNORECASE):
            below = [other for other in cells if abs(other["x0"] - cell["x0"]) < 12
                     and 4 < other["y0"] - cell["y0"] < 28
                     and re.fullmatch(r"[^\d@:/]{3,160}", other["text"].strip())]
            if below:
                nearest = min(below, key=lambda other: other["y0"])
                candidates.append((90, nearest["text"].strip(), page, nearest, "seller_address_block"))
        company = re.match(
            r"^(.+?\b(?:AB|HB|KB|Aktiebolag|Ltd\.?|GmbH|AS|Inc\.?)(?:\s+Servicecenter)?)(?=\s*[,|]|$)",
            value, re.IGNORECASE)
        if not company:
            continue
        name = company.group(1)
        if ":" in name:
            continue
        # A receipt may identify the seller in the footer without a postal address.
        receipt_footer = (
            cell["y0"] > height * 0.9
            and re.search(r"\bKONTANTNOTA\b", str(page.get("text") or ""), re.IGNORECASE)
            and any(re.search(r"\b(?:Org\.?\s*nr|Organisationsnummer)\b", other["text"], re.IGNORECASE)
                    for other in cells)
        )
        address_lines = [other["text"] for other in cells
                         if abs(other["x0"] - cell["x0"]) < 16 and 5 < other["y0"] - cell["y0"] < 42]
        has_address = any(re.search(r"\b(?:Box\s*\d+|\d{3}\s?\d{2}\b)|[A-Za-zÅÄÖåäö]+(?:väg|gatan|vägen)\s*\d", line, re.IGNORECASE)
                          for line in [value[len(name):], *address_lines])
        if not has_address and not receipt_footer:
            continue
        company_stem = re.sub(
            r"\s+(?:AB|HB|KB|Aktiebolag|Ltd\.?|GmbH|AS|Inc\.?)$",
            "", name, flags=re.IGNORECASE)
        own_registration = any(
            re.match(rf"^(?:{re.escape(company_stem)}\s+)?(?:Org\.?\s*(?:nr|nummer)|Organisationsn(?:ummer|r)|Momsreg|VAT\s*/)", other["text"], re.IGNORECASE)
            and abs(other["x0"] - cell["x0"]) < 24 and 0 <= other["y0"] - cell["y0"] < 80
            for other in cells
        )
        identity = invoice_supplier_identifiers(page, name)
        own_registration = own_registration or bool(identity["values"])
        if cell["y0"] < height * 0.3:
            candidates.append((95 if own_registration else 82 if cell["x0"] < width * 0.45 else 80,
                               name, page, cell, "seller_address_block"))
        elif cell["y0"] > height * 0.65:
            candidates.append((95 if own_registration else 85, name, page, cell, "seller_address_block"))
    for registration in _invoice_footer_registration_blocks(page, recipient[0] if recipient else None):
        name = registration["name"]
        name_key = _identity_key(name)
        if any(_identity_key(existing[1]) == name_key for existing in candidates):
            continue
        name_cell = next((cell for cell in cells if _identity_key(cell["text"]) == name_key), None)
        if name_cell is None:
            name_cell = {"text": name, "x0": 0, "x1": 0, "y0": 0, "y1": 0}
        candidates.append((97, name, page, name_cell, "seller_registration_block"))
    receipt_text = str(page.get("text") or "")
    if re.search(r"\b(?:kvitto|receipt|kassakvitto|kontantnota)\b", receipt_text, re.IGNORECASE):
        lines = [line.strip() for line in receipt_text.splitlines() if line.strip()]
        total_indexes = [index for index, line in enumerate(lines)
                         if re.match(r"^(?:Summa\s+totalt|Total(?:belopp)?|Att\s+betala)\b",
                                     line, re.IGNORECASE)]
        if total_indexes:
            legal_name = re.compile(
                r"^(.+?\b(?:AB|HB|KB|Aktiebolag|Ltd\.?|GmbH|AS|Inc\.?))(?=\s|[,|]|$)",
                re.IGNORECASE,
            )
            for line in lines[max(total_indexes) + 1:]:
                match = legal_name.match(line)
                if match:
                    candidates.append((70, match.group(1).strip(), page,
                                       {"text": line, "x0": 0, "x1": 500, "y0": height * 0.85,
                                        "y1": height * 0.85 + 10},
                                       "receipt_footer_legal_name"))
    return candidates


def _registered_billing_contact(page):
    """Keep the contact name and registration from the same printed supplier block."""
    text = _clean_extracted_text(page.get("text") or "")
    name = r"([\w&.'’ -]+?\sAB(?:\s*\(publ\))?)"
    number = r"(\d{6}\s*-?\s*\d{4})"
    address = re.match(
        rf"\s*{name},[ \t]+Box\s+\d+,[^\n]+\nTelefon:[^\n]+\n"
        rf"Org\.?\s*Nr:\s*{number},\s*Momsreg\.?\s*Nr:\s*(SE\d{{12}})\b", text, re.I)
    if address:
        seller, org, vat = address.groups()
        if vat.upper() == "SE" + re.sub(r"\D", "", org) + "01":
            return seller.strip(), org, vat.upper()
    patterns = (
        rf"Organisationsnummer[ \t]+{number}\s+Moms No\.?\s+(SE\d{{12}})\s+Frågor angående fakturan[ \t]+{name}[ \t]*$",
        rf"Org\.\s*nr:\s*{number}\s+{name}\s+IBAN:",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I | re.M)
        if match:
            parts = match.groups()
            org = re.sub(r"\s", "", parts[0])
            vat = parts[1] if len(parts) == 3 else None
            if vat and vat.upper() != "SE" + org.replace("-", "") + "01":
                continue
            return parts[-1].strip(), org, vat
    # Invoice footer with interleaved contact and bank columns (e.g. ID06).
    match = re.search(rf"^{name}\s+Box\s+[\d\s]+[A-Za-zÅÄÖåäö ]+\s+Telefon\s+"
                      rf"[^\n]+\s+E-post\s+[^\s]+@[^\s]+\s+[A-Z0-9]{{8,11}}\s+SE\d+\s+"
                      rf"{number}\s+Organisationsnr\b", text, re.I | re.M)
    if match:
        seller, org = match.groups()
        vat = "SE" + re.sub(r"\D", "", org) + "01"
        if re.search(rf"\bMomsreg\.nr\s+{vat}\b", text, re.I):
            return seller.strip(), org, vat
    return None


def invoice_supplier_identifiers(page, supplier_name):
    stem = re.sub(
        r"\s+(?:AB|HB|KB|Aktiebolag|Ltd\.?|GmbH|AS|Inc\.?)$",
        "", supplier_name, flags=re.IGNORECASE)
    if not stem:
        return {}
    lines = [line.strip() for line in str(page.get("text") or "").splitlines() if line.strip()]
    identifiers = {}
    sources = {}
    labels = {
        "supplier_org_number": re.compile(
            rf"\b{re.escape(stem)}\s+(?:org\.?\s*(?:nr|nummer)|organisationsnummer)\b",
            re.IGNORECASE,
        ),
        "supplier_vat_number": re.compile(
            rf"\b{re.escape(stem)}\s+(?:moms(?:nummer|reg(?:istrerings)?(?:nummer|nr)?)|"
            r"VAT(?:\s*(?:no\.?|number|nr))?)\b",
            re.IGNORECASE,
        ),
    }
    patterns = {
        "supplier_org_number": re.compile(r"(?<!\d)\d{6}[- ]?\d{4}(?!\d)"),
        "supplier_vat_number": re.compile(r"(?<!\w)SE[\s-]*\d(?:[\s-]*\d){11}(?!\w)", re.IGNORECASE),
    }
    supplier_aliases = [supplier_name]
    without_branch = re.sub(r"\s+Norge\s*,\s*Sverige\s+filial$", "", supplier_name,
                            flags=re.IGNORECASE)
    if without_branch != supplier_name:
        supplier_aliases.append(without_branch)
    exact_name_patterns = []
    for alias in supplier_aliases:
        exact_name = []
        for token in re.split(r"(\s*,\s*|\s+)", alias.strip()):
            if not token:
                continue
            exact_name.append(r",\s*" if "," in token else r"\s+" if token.isspace() else re.escape(token))
        exact_name_patterns.append(re.compile("".join(exact_name), re.IGNORECASE))
    exact_labels = {
        "supplier_org_number": re.compile(r"\b(?:Org\.?\s*(?:nr|nummer)|Organisationsnummer)\b", re.IGNORECASE),
        "supplier_vat_number": re.compile(
            r"\b(?:Moms(?:nummer|reg(?:istrerings)?(?:nummer|nr)?)|VAT(?:\s*(?:no\.?|number|nr))?)\b",
            re.IGNORECASE,
        ),
    }
    for key, label in exact_labels.items():
        for line in lines:
            for name_pattern in exact_name_patterns:
                for match in name_pattern.finditer(line):
                    context = line[match.end():match.end() + 140]
                    caption = label.search(context)
                    value = patterns[key].search(context, caption.end()) if caption else None
                    if value:
                        identifiers[key] = re.sub(r"\s+", "", value.group(0))
                        sources[key] = {
                            "page": page.get("page", 1), "text": context,
                            "kind": "seller_identity_block",
                        }
                        break
                if key in identifiers:
                    break
            if key in identifiers:
                break
    for key, label in labels.items():
        for index, line in enumerate(lines):
            match = label.search(line)
            if not match:
                continue
            for candidate in (line[match.end():], *lines[index + 1:index + 3]):
                value = patterns[key].search(candidate)
                if value:
                    identifiers[key] = re.sub(r"\s+", "", value.group(0))
                    sources[key] = {
                        "page": page.get("page", 1),
                        "text": candidate,
                        "kind": "seller_identity_block",
                    }
                    break
            if key in identifiers:
                break
    rows = invoice_layout_rows(page.get("elements") or [])
    sellers = [cell for row in rows for cell in row
               if cell["text"].strip().casefold() == supplier_name.casefold()]
    for seller in sellers:
        for key, pattern in patterns.items():
            if key in identifiers:
                continue
            caption = (r"Org\.?\s*(?:nr|nummer)|Organisationsnummer" if key == "supplier_org_number"
                       else r"Momsreg(?:istrerings)?(?:nummer|nr)|VAT(?:\s*(?:no\.?|number|nr))?")
            matches = []
            for row in rows:
                for index, cell in enumerate(row):
                    if (not 0 < cell["y0"] - seller["y0"] < 160
                            or not seller["x0"] - 140 <= cell["x0"] <= seller["x0"] + 24):
                        continue
                    inline = re.fullmatch(rf"(?:{caption})\s*:?\s+(.+)", cell["text"], re.IGNORECASE)
                    if inline and pattern.fullmatch(inline.group(1)) and cell["x1"] > seller["x0"]:
                        matches.append((inline.group(1), cell))
                    if not re.fullmatch(rf"(?:{caption})\s*:?", cell["text"], re.IGNORECASE):
                        continue
                    for value_cell in row[index + 1:]:
                        value = pattern.fullmatch(value_cell["text"].strip())
                        if value and abs(value_cell["x0"] - seller["x0"]) < 24:
                            matches.append((value.group(0), value_cell))
            if len({value for value, _ in matches}) == 1:
                value, cell = matches[0]
                identifiers[key] = re.sub(r"\s+", "", value)
                sources[key] = {
                    "page": page.get("page", 1), "text": cell["text"],
                    "kind": "seller_identity_block",
                    "box": [cell[axis] for axis in ("x0", "y0", "x1", "y1")],
                }
    if "supplier_org_number" not in identifiers:
        supplier_key = _identity_key(supplier_name)
        for registration in _invoice_footer_registration_blocks(page):
            if _identity_key(registration["name"]) == supplier_key:
                identifiers["supplier_org_number"] = registration["registration_number"]
                sources["supplier_org_number"] = registration["source"]
                break
    return {"values": identifiers, "sources": sources}


def invoice_context(text):
    return {
        "reverse_charge": bool(re.search(r"omvänd\s+(?:moms|skattskyldighet|betalningsskyldighet)|reverse\s+charge", text or "", re.IGNORECASE)),
        "prepaid": bool(re.search(
            r"förskottsbetald|betalt\s+med\s+kort|kvar\s+att\s+betala|"
            r"^[ \t]*Applied[ \t]+transactions[ \t]*:[ \t]*\r?\n"
            r"(?:[ \t]*\r?\n)*[^\r\n]*[ \t]-[$€£]?\d[^\r\n]*"
            r"[\s\S]*?^[ \t]*Balance[ \t]+due[ \t]*:",
            text or "", re.IGNORECASE | re.MULTILINE,
        )),
    }


def invoice_fiscal_summary_totals(rows):
    results = []
    for title_index, row in enumerate(rows):
        if not any(re.fullmatch(r"Moms\s*specifikation", cell["text"].strip(), re.IGNORECASE)
                   for cell in row):
            continue
        header_match = next(((index, candidate) for index, candidate in
                             enumerate(rows[title_index + 1:title_index + 6], title_index + 1)
                             if any(re.fullmatch(r"Moms\s*belopp(?:\s+(?:i\s+)?SEK)?",
                                                 cell["text"].strip(), re.IGNORECASE)
                                    for cell in candidate)
                             and any(re.fullmatch(r"Brutto\s*belopp(?:\s+(?:i\s+)?SEK)?",
                                                  cell["text"].strip(), re.IGNORECASE)
                                     for cell in candidate)), None)
        if header_match is None:
            continue
        header_index, header = header_match
        vat_column = next(cell for cell in header
                          if re.fullmatch(r"Moms\s*belopp(?:\s+(?:i\s+)?SEK)?",
                                          cell["text"].strip(), re.IGNORECASE))
        gross_column = next(cell for cell in header
                            if re.fullmatch(r"Brutto\s*belopp(?:\s+(?:i\s+)?SEK)?",
                                            cell["text"].strip(), re.IGNORECASE))
        totals = [candidate for candidate in rows[header_index + 1:header_index + 9]
                  if candidate and re.fullmatch(r"Totalt", candidate[0]["text"].strip(), re.IGNORECASE)]
        if not totals:
            continue
        total = totals[-1]
        for key, column in (("vat_amount", vat_column), ("gross_amount", gross_column)):
            center = (column["x0"] + column["x1"]) / 2
            tolerance = max(24, (column["x1"] - column["x0"]) * 0.75)
            amounts = [(abs((cell["x0"] + cell["x1"]) / 2 - center), cell)
                       for cell in total[1:] if parse_invoice_money(cell["text"]) is not None
                       and abs((cell["x0"] + cell["x1"]) / 2 - center) <= tolerance]
            if not amounts:
                continue
            amounts.sort(key=lambda item: item[0])
            if len(amounts) > 1 and amounts[0][0] == amounts[1][0]:
                continue
            value_cell = amounts[0][1]
            results.append((key, decimal_text(parse_invoice_money(value_cell["text"])), column, value_cell))
    return results


def required_document_fields(document_type):
    if document_type == "tax_decision":
        return ("supplier_name", "document_date", "gross_amount", "currency_code")
    common = ("supplier_name", "document_date", "net_amount", "vat_amount", "currency_code")
    return common + (("gross_amount",) if document_type == "receipt"
                     else ("invoice_number", "amount_due"))


def _payment_slip_summary(page, candidates):
    """Read the printed invoice summary separately from the bank slip's OCR and payment amount."""
    text = page["text"]
    money = r"[-−]?[\d][\d \u00a0.,]*[ \t]*(?:kr|SEK)\b"
    summary = re.compile(r"\bFakturanr\.?\s*:\s*([\w/-]+)\s*\|\s*Fakturabelopp\s*:\s*(" + money +
                         r")(?:\s*\|\s*Varav moms\s*:\s*(" + money + r"))?", re.I)
    for match in summary.finditer(text):
        source = {"source": page.get("source"), "page": page.get("page", 1),
                  "attachment_index": page.get("attachment_index", 0), "text": match[0],
                  "kind": "payment_slip_summary"}
        number, gross, vat = match.groups()
        if any(c.isdigit() for c in number):
            candidates["invoice_number"].append((number, dict(source, caption="Fakturanr")))
        for key, raw, label in (("gross_amount", gross, "Fakturabelopp"), ("vat_amount", vat, "Varav moms")):
            amount = parse_invoice_money(raw)
            if amount is not None:
                candidates[key].append((decimal_text(amount), dict(source, caption=label)))

        # Svenskalag prints the association again above its registered address.
        # The payment provider and the customer also appear on the same page.
        if not re.search(r"Faktura skapad via Svenskalag\.se\b", text, re.I):
            continue
        footer = re.match(r"\s*([^\n•|]{2,100}?)\s*•[^|]{1,350}?\bOrg\.?\s*nr\.?\s*[: ]\s*\d{6}-?\d{4}\b",
                          text[match.end():], re.I)
        if footer:
            seller = footer[1].strip()
            if any(line.strip().casefold() == seller.casefold() for line in text[:match.start()].splitlines()):
                candidates["supplier_name"].append((seller, dict(source, text=seller, caption="Org.nr",
                                                                kind="seller_registration_block")))


def _scanned_invoice_summary(page, candidates):
    """Read the printed cells of the leasing statement and the authority's fee summary."""
    cells = page["elements"]
    captions = {_identity_key(cell["text"]) for cell in cells}
    leasing = {"nordeafinanssverigeabpubl", "leasingavgift", "totaltattbetala"} <= captions
    fee = {"kronofogden", "totaltexklmoms", "momsbelopp", "attbetalaisek"} <= captions
    if not (leasing or fee):
        return

    def caption(key):
        matches = [cell for cell in cells if _identity_key(cell["text"]) == key]
        return matches[0] if len(matches) == 1 else None

    money = r"[+-]?(?:\d{1,3}(?:[ \xa0]\d{3})+|\d+)[,.]\d{2}"

    def nearby(label, pattern, *, right=False, last_column=False):
        if label is None:
            return None
        height = max(1, label["y1"] - label["y0"])
        matches = []
        for cell in cells:
            if not re.fullmatch(pattern, cell["text"].strip()):
                continue
            dy = cell["y0"] - label["y0"]
            if right:
                overlap = min(label["y1"], cell["y1"]) - max(label["y0"], cell["y0"])
                fits = overlap > min(height, cell["y1"] - cell["y0"]) * 0.6 and cell["x0"] >= label["x1"]
            else:
                fits = (height * 0.4 <= dy <= height * 1.65
                        and cell["x0"] >= label["x0"] - height * 0.5
                        and (last_column or cell["x0"] <= label["x1"] + height * 0.5))
            if fits:
                matches.append(cell)
        return matches[0] if len(matches) == 1 else None

    def add(key, value, label, cell):
        candidates[key].append((value, {
            "page": page.get("page", 1), "attachment_index": page.get("attachment_index", 0),
            "source": page.get("source"), "text": cell["text"], "caption": label["text"],
            "box": [cell[axis] for axis in ("x0", "y0", "x1", "y1")],
            "kind": "scanned_invoice_summary",
        }))

    for key, title in (("document_date", "utskriftsdatum" if leasing else "fakturadatum"),
                       ("due_date", "forfallodatum")):
        label = caption(title)
        cell = nearby(label, r"\d{4}-\d{2}-\d{2}")
        if cell and _date_value(cell["text"]):
            add(key, _date_value(cell["text"]), label, cell)
    if leasing:
        seller = caption("nordeafinanssverigeabpubl")
        if seller:
            add("supplier_name", seller["text"], seller, seller)
    due_label = caption("totaltattbetala" if leasing else "attbetalaisek")
    due = nearby(due_label, money, last_column=True)
    if not due:
        return
    if fee:
        add("currency_code", "SEK", due_label, due_label)
        net_label, vat_label = caption("totaltexklmoms"), caption("momsbelopp")
        net_cell, vat_cell = nearby(net_label, money), nearby(vat_label, money)
        rounding_label = caption("oresavr")
        rounding_cell = nearby(rounding_label, money)
    else:
        vat_rows = [(cell, match) for cell in cells if (match := re.fullmatch(
            r"moms(\d+(?:[.,]\d{1,2})?)%ber[aä]knadp[aå]beloppet(-?\d+[.,]\d{2})",
            re.sub(r"\s+", "", cell["text"]), re.I))]
        if len(vat_rows) != 1:
            return
        vat_label, match = vat_rows[0]
        vat_cell = nearby(vat_label, money, right=True)
        net_label = net_cell = vat_label
        rounding_label = caption("oresutjamning")
        rounding_cell = nearby(rounding_label, money, right=True)
        if rounding_label and not rounding_cell:
            return
    if not net_cell or not vat_cell:
        return
    net = parse_invoice_money(match[2] if leasing else net_cell["text"])
    vat = parse_invoice_money(vat_cell["text"])
    total = parse_invoice_money(due["text"])
    rounding = parse_invoice_money(rounding_cell["text"]) if rounding_cell else Decimal(0)
    if None in (net, vat, total, rounding) or net + vat + rounding != total:
        return
    if leasing and (net * parse_invoice_money(match[1]) / 100).quantize(CENT, rounding=ROUND_HALF_UP) != vat:
        return
    add("net_amount", decimal_text(net), net_label, net_cell)
    add("vat_amount", decimal_text(vat), vat_label, vat_cell)
    add("amount_due", decimal_text(total), due_label, due)
    if rounding_cell:
        add("rounding_amount", decimal_text(rounding), rounding_label, rounding_cell)
    else:
        add("gross_amount", decimal_text(total), due_label, due)


_TILL_COLUMNS = re.compile(r"^(BRUTTO|MOMS|NETTO)\s+(BRUTTO|MOMS|NETTO)\s+(BRUTTO|MOMS|NETTO)$",
                           re.I | re.M)


def _till_tax_row(text, header, purchase_totals):
    """Deskewed OCR may emit MOMS, NETTO, BRUTTO and put the rate inside the row."""
    columns = [name.upper() for name in header.groups()]
    if len(purchase_totals) != 1:
        return
    # A till's tax code can be joined to the percentage (e.g. "1 25 %" -> "125%").
    # Never infer the amounts from this token.
    rate = r"(?:\d\s*)?\d{1,2}(?:[.,]\d+)?\s*%"
    cell = rf"\s+({rate}|{_PRINTED_AMOUNT})"
    row = re.match(cell * 4 + "$", text[header.end():], re.M)
    if not row:
        return
    amounts = [raw for raw in row.groups() if not raw.endswith("%")]
    if len(amounts) != 3:
        return
    values = dict(zip(columns, map(parse_invoice_money, amounts)))
    gross, vat, net = values["BRUTTO"], values["MOMS"], values["NETTO"]
    if None in values.values() or purchase_totals != {gross} or net + vat != gross or not 0 <= vat <= net:
        return
    return gross, vat, net, header[0] + row[0]


def _cash_register_receipt(page, candidates):
    """Read a till's printed labels even when photo OCR puts the value on the next line."""
    lines = [line.strip() for line in page["text"].splitlines() if line.strip()]
    source = {"page": page.get("page", 1), "source": page.get("source"),
              "attachment_index": page.get("attachment_index", 0), "kind": "cash_register_receipt"}

    def add(key, value, caption, raw):
        candidates[key].append((value, dict(source, caption=caption, text=raw)))

    text = "\n".join(lines)
    amount = rf"({_PRINTED_AMOUNT})"
    paid_order = _paid_order_summary(text)
    if paid_order:
        for key, value in paid_order.items():
            candidates[key].append((decimal_text(value), dict(source, caption="Betald summa / Kortbetalningsinformation",
                                                               text=decimal_text(value), priority=5)))
        for match in re.finditer(r"^Butik\s+\d+[ \t]+([^\n]+)$", text, re.M | re.I):
            add("supplier_name", match[1], "Butik", match[0])
        for match in re.finditer(r"^Datum/Tid[ \t]+(\d{4}-\d{2}-\d{2})[ \t]+\d{2}:\d{2}$", text, re.M | re.I):
            if date := _date_value(match[1]):
                add("document_date", date, "Datum/Tid", match[0])

    # A till may print the VAT breakdown vertically after the terminal slip.
    # The independent purchase total disambiguates item amounts and repeated photos.
    summa = r"Summa(?:\s*\[\d+\])?"
    purchase_totals = {parse_invoice_money(raw) for raw in re.findall(
        rf"^(?:{summa}\s+SEK|SEK\s+{summa})\s+{amount}$", text, re.M | re.I)}
    headers = [m for m in _TILL_COLUMNS.finditer(text) if len(set(m[0].upper().split())) == 3]
    if headers and purchase_totals:
        for value in purchase_totals:
            add("gross_amount", decimal_text(value), "Summa", decimal_text(value))
        add("currency_code", "SEK", "Summa", "SEK")
        # Ignore loose matches to adjacent columns, even when the row is damaged.
        # Only a complete row agreeing with the independently printed Summa is safe.
        row = _till_tax_row(text, headers[0], purchase_totals) if len(headers) == 1 else None
        if not row:
            return "unverified"
        gross, vat, net, evidence = row
        for key, value in (("gross_amount", gross), ("vat_amount", vat), ("net_amount", net)):
            candidates[key].append((decimal_text(value), dict(source, kind="verified_till_tax_row", caption="BRUTTO / MOMS / NETTO",
                                                               text=evidence, priority=5)))
        # Match the merchant printed on the terminal to the store's own domain.
        for domain in re.findall(r"^www\.(\w+)\.se$", text, re.I | re.M):
            for name in re.findall(rf"^({re.escape(domain)}[ \t]+[A-Za-zÅÄÖåäö-]+)$", text, re.I | re.M):
                add("supplier_name", name, "Butik / webbplats", name)
        for stamp in re.finditer(r"^(\d{4}-\d{2}-\d{2})\s+\d{2}:\d{2}$", text, re.M):
            if date := _date_value(stamp[1]):
                add("document_date", date, "Datum / terminal", stamp[0])
        return "verified"

    totals = []
    tax_rows = []
    for index, line in enumerate(lines):
        total = re.fullmatch(r"(Totalt\s*(SEK))\s*:?\s*(.*)", line, re.I)
        tax = re.fullmatch(r"(INR\s+VARA\s+(\d{1,2}(?:[.,]\d+)?)\s*%)\s*:?\s*(.*)", line, re.I)
        match = total or tax
        if match:
            raw = match[3] or (lines[index + 1] if index + 1 < len(lines) else "")
            # A bare register identifier after a damaged total is not an amount.
            amount = parse_invoice_money(raw) if re.fullmatch(r"[-−]?[\d .,\u00a0]+[.,]\d{2}", raw) else None
            if total and amount is not None:
                add("gross_amount", decimal_text(amount), total[1], raw)
                add("currency_code", "SEK", total[1], total[2])
                totals.append(amount)
            if tax:
                tax_rows.append((tax[1], parse_decimal(tax[2]), amount, raw))

        footer = re.fullmatch(r"((?:\d{4}|\d{2})-\d{2}-\d{2})\s*(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d"
                              r"\s*-\s*(\d+)\s*/\s*[A-Z0-9]+", line, re.I)
        if footer and (date := _date_value(footer[1])):
            add("document_date", date, "Datum / kassa", line)
            if footer[2] in lines[:index]:
                add("invoice_number", footer[2], "Kvittonummer / kassa", line)

    if len(set(totals)) == 1 and len(tax_rows) == 1:
        caption, rate, vat, raw = tax_rows[0]
        if vat is not None and (totals[0] * rate / (100 + rate)).quantize(CENT, rounding=ROUND_HALF_UP) == vat:
            add("vat_amount", decimal_text(vat), caption, raw)

    # Retailer header: legal name, street, postcode, then Swedish VAT registration.
    if not totals:
        return
    for index, name in enumerate(lines[:12]):
        if (re.fullmatch(r"[^:|]{2,100}\s+AB", name, re.I)
                and len(lines) > index + 2
                and re.fullmatch(r".+\s+\d+[A-Z]?", lines[index + 1], re.I)
                and re.fullmatch(r"\d{3}\s?\d{2}\s+[^\d]+", lines[index + 2])
                and any(re.fullmatch(r"Momsregistreringsnr\.?\s*:?\s*SE\d{12}", row, re.I)
                        for row in lines[index + 3:index + 6])):
            add("supplier_name", name, "Momsregistreringsnr", name)


def parse_invoice_pages(pages):
    raw_text = "\n\n".join(str(page.get("text") or "") for page in pages)
    text = _clean_extracted_text(raw_text)
    fields = parse_document_text(text)
    paid_order = _paid_order_summary(text)
    if paid_order and (len({p.get("attachment_index", 0) for p in pages}) != 1
                       or not any(_paid_order_summary(p.get("text") or "") for p in pages)):
        fields.update(document_type="order_confirmation", non_invoice_document_type="order_confirmation")
    text_supplier_name = fields.get("supplier_name")
    non_invoice_type = fields.get("non_invoice_document_type")
    if (non_invoice_type == "tax_decision"
            and re.search(r"^\s*Beslut\s+om\s+infrastrukturavgift\s*$",
                          text, re.IGNORECASE | re.MULTILINE)):
        fields["document_subtype"] = "infrastructure_fee_decision"
    labels = {
        "supplier_name": r"Leverantör|Supplier|Seller|Returadress|Return\s+address",
        "invoice_number": r"Fakturanummer|Fakturanr\s*/\s*OCR(?:\s*[- ]?\s*nr\.?)?|"
                          r"Faktura\s*/\s*OCR(?:\s*[- ]?\s*(?:nummer|nr\.?)?)?|"
                          r"Faktura\s*nr\.?|Invoice\s*(?:number|no\.?)",
        "payment_reference": r"Faktura\s*/\s*OCR[- ]nummer|OCR(?:(?:-|\s+)\s*(?:nummer|nr)(?:/meddelande)?|/Meddelande|-/referensnummer)?|Betalningsreferens|Payment\s*reference|Transaction\s*ID|Vänligen\s+ange\s+referens",
        "order_number": r"Ordernummer|Order\s*(?:#|nr\.?|no\.?|number)",
        "document_date": r"Fakturadatum|Faktureringsdatum|Datum|Invoice\s*date|Date\s+of\s+issue|Date",
        "due_date": r"Förfallodatum|Förfallodag|Oss\s+tillhanda(?:\s+senast)?|Tillhanda\s+senast|Due\s*date|Date\s+due|Payment\s*due",
        "currency_code": r"Fakturans\s+valuta|Valuta|Currency",
        "net_amount": r"Netto|Nettosumma(?:\s+artiklar)?|Artiklar\s+ex\.?\s*moms|Summa\s+netto|Varuvärde|Belopp\s+ex(?:kl)?\.?\s*moms|(?:Summa|Totalt?)(?:\s+belopp)?\s+exkl(?:usive|\.)?\s*moms|Exkl\.?\s*moms|Totalt\s+fakturerat\s+belopp\s+exkl\.?\s*moms",
        "vat_amount": r"Moms\s+totalt|Moms\s*belopp(?:\s+(?:i\s+)?SEK)?|Moms(?:\s*\(?\s*\d+(?:[,.]\d+)?\s*%\s*\)?)?|Total\s+moms|Total\s+VAT|Summa\s+moms\s+på\s+momsbelagda\s+produkter,?\s*\d+\s*%",
        "rounding_amount": r"Öresavrundning|Öresavr\.?|Öresutjämning|Avrundning|Avrundningsdifferens|Rounding",
        "amount_due": r"A(?:tt)?\s+betala(?:\s*\((?:SEK|EUR|NOK|DKK|USD|GBP|CHF|PLN)\))?|Kvar\s+att\s+betala|Summa\s+att\s+betala|Belopp\s+att\s+betala|Totalt\s+att\s+betala|Amount\s+due|Fakturatotal|Fakturabelopp|Totalt\s+fakturerat\s+belopp\s+inkl\.?\s*moms|Totalt\s+belopp\s+inkl\.?\s*moms|Totalbelopp\s+i\s+SEK",
        "gross_amount": r"Summa\s+totalt|Totalt?(?:\s+belopp)?\s+inkl\.?\s*moms|Summa\s+inkl\.?\s*moms|Totalbelopp(?:\s+inkl\.?\s*moms)?(?:\s+i\s+SEK)?|Invoice\s+total|Totalt",
        "taxable_net_amount": r"Totalbelopp\s+momspliktigt",
        "exempt_net_amount": r"Totalbelopp\s+ej\s+momspliktigt",
    }
    is_receipt = fields.get("document_type") == "receipt"
    if is_receipt:
        labels["gross_amount"] += r"|Total"
        labels["document_date"] += r"|Kvitto(?:datum)?|Köpdatum|Följesedeldatum"
        labels["invoice_number"] += r"|Kvittonummer|Kvitto\s*nr\.?|Kontantnota"
        labels["vat_amount"] += r"|Varav\s+moms(?:\s*\(?\s*\d+(?:[,.]\d+)?\s*%\s*\)?)?"
    if fields.get("document_type") == "credit_note":
        labels["amount_due"] += r"|Summa\s+er\s+tillgodo|Belopp\s+att\s+återfå"
    amount_caption_patterns = tuple(labels.values()) + (
        r"Frakt\s+ex(?:kl)?\.?\s*moms",
        r"Bankkonto\s*(?:nr\.?|nummer)?",
    )
    candidates = {key: [] for key in labels}
    fiscal_summary_matches = {"vat_amount": [], "gross_amount": []}
    companies = []
    supplier_identity = None
    field_sources = {}
    order_pages = []
    due_caption_seen = False
    recipient_matches = []
    for page in pages:
        recipient = _invoice_recipient_details(str(page.get("text") or ""))
        if recipient:
            recipient_matches.append((recipient[0], recipient[1], page))
    recipient_names = {_identity_key(name) for name, _caption, _page in recipient_matches}
    recipient_diagnostics = []
    if len(recipient_names) == 1:
        recipient_name, recipient_caption, recipient_page = recipient_matches[0]
        fields["recipient_name"] = recipient_name
        field_sources["recipient_name"] = [{
            "page": recipient_page.get("page", 1),
            "text": recipient_name,
            "caption": recipient_caption,
            "kind": "recipient_label_block",
        }]
    elif len(recipient_names) > 1:
        recipient_diagnostics.append("В документе найдены разные получатели; проверьте оригинал.")

    def checked_value(key, raw):
        value = str(raw).strip().strip(":")
        if key.endswith("amount") or key == "amount_due":
            return decimal_text(parse_invoice_money(value))
        if key in {"document_date", "due_date"}:
            pattern = (
                r"(?:\d{4}[-/.]?\d{2}[-/.]?\d{2}|\d{2}-\d{2}-\d{2}|"
                r"\d{1,2}[./]\d{1,2}[./]\d{4})"
                r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:[AP]M)?(?:\s+[A-Z]{2,5})?)?"
            )
            if re.fullmatch(pattern, value) or _ENGLISH_DATE.fullmatch(value) or _SWEDISH_DATE.fullmatch(value):
                return _date_value(value)
            return None
        if key == "currency_code":
            return value.upper() if re.fullmatch(r"SEK|EUR|NOK|DKK|USD|GBP|CHF|PLN", value, re.IGNORECASE) else None
        if key == "invoice_number":
            return value if re.fullmatch(r"(?=[\w/-]*\d)[\w/-]{1,120}", value) else None
        if key == "order_number":
            return value if re.fullmatch(r"(?=[\w./-]*\d)[\w./-]{1,120}", value) else None
        if key == "payment_reference":
            value = re.sub(r"\s+vid\s+betalning\.?$", "", value, flags=re.IGNORECASE)
            return value if re.fullmatch(r"(?=[\w /-]*\d)[\w /-]{1,120}", value) else None
        value = re.sub(r"^(?:Returadress|Return\s+address)\s*:\s*", "", value, flags=re.IGNORECASE)
        if re.fullmatch(r".+\s(?:AB|Aktiebolag|Ltd\.?|GmbH|AS)", value, re.IGNORECASE):
            return value
        return None

    fallback_invoice_candidates = []
    fallback_supplier_candidates = []
    fallback_gross_candidates = []
    fallback_net_candidates = []
    fallback_vat_candidates = []
    fallback_due_candidates = []
    fallback_date_candidates = []
    till_tables = {}
    legacy_invoice_numbers = []
    legacy_invoice_totals = {key: [] for key in ("net_amount", "vat_amount", "rounding_amount", "amount_due")}
    for source_page in pages:
        page = {
            **source_page,
            "text": _clean_extracted_text(source_page.get("text") or ""),
            "elements": [
                {**element, "text": _clean_extracted_text(element.get("text") or "")}
                for element in source_page.get("elements") or []
            ],
        }
        elements = page["elements"]
        if fields.get("document_type") == "invoice":
            _payment_slip_summary(page, candidates)
            _scanned_invoice_summary(page, candidates)
            contact = _registered_billing_contact(page) if page.get("page", 1) == 1 else None
            if contact:
                seller, org, vat = contact
                origin = {"page": 1, "attachment_index": page.get("attachment_index", 0),
                          "kind": "seller_registration_block", "caption": "Organisationsnummer"}
                candidates["supplier_name"].append((seller, {**origin, "text": seller}))
                identity = {"supplier_org_number": org}
                if vat:
                    identity["supplier_vat_number"] = vat
                supplier_identity = {"values": identity, "sources": {
                    key: {**origin, "text": value} for key, value in identity.items()}}
        elif is_receipt:
            table_status = _cash_register_receipt(page, candidates)
            if table_status:
                till_tables[page.get("attachment_index", 0), page.get("page", 1)] = table_status
        if elements:
            rows = invoice_layout_rows(elements, amount_caption_patterns)
        else:
            rows = [[{"text": line.strip(), "x0": 0, "x1": 500, "y0": index * 15, "y1": index * 15 + 10}]
                    for index, line in enumerate(str(page.get("text") or "").splitlines()) if line.strip()]
        legacy_number = _legacy_beijer_number(rows)
        if legacy_number:
            origin = {"source": page.get("source"), "page": page.get("page", 1),
                      "attachment_index": page.get("attachment_index", 0)}
            legacy_invoice_numbers.append((legacy_number["text"].strip(), {
                **origin, "caption": "FAKTURA", "text": legacy_number["text"], "kind": "header",
                "box": [legacy_number[axis] for axis in ("x0", "y0", "x1", "y1")],
            }))
            for key, (value, cell, caption) in _legacy_beijer_totals(rows).items():
                if key in legacy_invoice_totals:
                    legacy_invoice_totals[key].append((decimal_text(value), {
                        **origin, "caption": caption["text"], "text": cell["text"], "kind": "invoice_total",
                        "box": [cell[axis] for axis in ("x0", "y0", "x1", "y1")],
                    }))
        cells = [cell for row in rows for cell in row]
        page_lines = [line.strip() for line in str(page.get("text") or "").splitlines() if line.strip()]
        for index, line in enumerate(page_lines):
            source = {"source": page.get("source"), "page": page.get("page", 1),
                      "attachment_index": page.get("attachment_index", 0)}
            if (index + 1 < len(page_lines)
                    and re.fullmatch(r"Exkl\.?\s*moms\s+Moms\s+Totalt\s+Att betala", line, re.I)):
                amount = rf"({_PRINTED_AMOUNT})"
                row = re.fullmatch(rf"{amount}\s+{amount}\s+{amount}\s+SEK\s+{amount}",
                                   page_lines[index + 1], re.I)
                if row:
                    net, vat, gross, due = map(parse_invoice_money, row.groups())
                    if net + vat == gross == due:
                        evidence = {**source, "kind": "invoice_tax_summary", "caption": line,
                                    "text": row[0], "priority": 5}
                        for key, value in (("net_amount", net), ("vat_amount", vat),
                                           ("gross_amount", gross), ("amount_due", due)):
                            candidates[key].append((decimal_text(value), evidence))
            if (index + 1 < len(page_lines)
                    and re.fullmatch(r"Momspliktigt belopp\s+Moms\s+Moms belopp\s+Totalt belopp", line, re.I)):
                summary = re.fullmatch(r"SEK\s+([\d ,.]+?)\s+(\d+(?:[,.]\d+)?)%\s+([\d ,.]+?)\s+SEK\s+([\d ,.]+)",
                                       page_lines[index + 1].replace("\xa0", " ").replace("\u202f", " "), re.I)
                if summary:
                    net, rate, vat, total = map(parse_invoice_money, summary.groups())
                    if (None not in (net, rate, vat, total) and net + vat == total
                            and (net * rate / 100).quantize(CENT, rounding=ROUND_HALF_UP) == vat):
                        evidence = {**source, "kind": "invoice_tax_summary", "caption": line,
                                    "text": page_lines[index + 1]}
                        fallback_net_candidates.append((decimal_text(net), evidence))
                        fallback_gross_candidates.append((decimal_text(total), evidence))
                        if not invoice_context(text)["prepaid"]:
                            fallback_due_candidates.append((decimal_text(total), evidence))
            if (index + 1 < len(page_lines) and line.casefold() == "utskriftsdatum:"
                    and "Försäkringstagare:" in page_lines):
                issued = checked_value("document_date", page_lines[index + 1])
                if issued:
                    fallback_date_candidates.append((issued, {**source, "text": page_lines[index + 1],
                                                               "caption": line, "kind": "header"}))
            if 0 < index < 10 and index + 1 < len(page_lines):
                issue = re.fullmatch(r"Date\s+of\s+issue\s*:?\s+(.+)", page_lines[index - 1], re.IGNORECASE)
                due = re.fullmatch(r"Date\s+due\s*:?\s+(.+)", line, re.IGNORECASE)
                seller = page_lines[index + 1]
                if (issue and due and checked_value("document_date", issue[1])
                        and checked_value("due_date", due[1])
                        and re.fullmatch(r"[\w&.,'’()\- ]+\s+Limited", seller, re.IGNORECASE)
                        and any(re.fullmatch(r"Bill\s+to\s*:?", item, re.IGNORECASE)
                                for item in page_lines[index + 2:index + 14])):
                    fallback_supplier_candidates.append((seller, {
                        **source, "text": seller, "kind": "seller_header_block",
                    }))
            total = re.fullmatch(r"Total\s*:?\s+(.+)", line, re.IGNORECASE)
            if total and fields.get("document_type") == "invoice" and index + 1 < len(page_lines):
                due_total = re.fullmatch(r"Amount\s+due\s*:?\s+(.+)", page_lines[index + 1], re.IGNORECASE)
                amount = checked_value("gross_amount", total[1])
                if amount is not None and due_total and checked_value("amount_due", due_total[1]) is not None:
                    fallback_gross_candidates.append((amount, {
                        **source, "text": line, "caption": "Total", "kind": "invoice_total",
                    }))
            if fields.get("document_type") == "invoice" and index + 2 < len(page_lines):
                subtotal = re.fullmatch(r"Subtotal\s*:\s*(.+)", line, re.IGNORECASE)
                tax_line, total_line = page_lines[index + 1:index + 3]
                tax = re.fullmatch(r"Tax\s*:\s*(.+)", tax_line, re.IGNORECASE)
                invoice_total = re.fullmatch(r"Invoice\s+total\s*:\s*(.+)", total_line, re.IGNORECASE)
                if subtotal and tax and invoice_total:
                    net, vat, gross = (parse_invoice_money(match[1]) for match in (subtotal, tax, invoice_total))
                    if None not in (net, vat, gross) and net + vat == gross:
                        fallback_net_candidates.append((decimal_text(net), {
                            **source, "text": line, "caption": "Subtotal", "kind": "invoice_tax_summary",
                        }))
                        fallback_vat_candidates.append((decimal_text(vat), {
                            **source, "text": tax_line, "caption": "Tax", "kind": "invoice_tax_summary",
                        }))
            if (fields.get("document_type") == "invoice" and index + 1 < len(page_lines)
                    and re.fullmatch(r"Balance\s+due\s*:", line, re.IGNORECASE)
                    and invoice_context("\n".join(page_lines[:index + 1]))["prepaid"]):
                balance = checked_value("amount_due", page_lines[index + 1])
                if balance is not None:
                    fallback_due_candidates.append((balance, {
                        **source, "text": page_lines[index + 1], "caption": line, "kind": "payment_balance",
                    }))
            header = _ENGLISH_INVOICE_COLUMNS
            if (line.casefold() == header[0]
                    and tuple(item.casefold() for item in page_lines[index:index + len(header)]) == header):
                values = page_lines[index + len(header):index + 2 * len(header)]
                if (len(values) == len(header)
                        and checked_value("invoice_number", values[0])
                        and checked_value("due_date", values[3])
                        and checked_value("currency_code", values[4])):
                    fallback_invoice_candidates.append((values[0], {
                        **source, "text": values[0], "caption": line, "kind": "header",
                    }))
                    value = checked_value("document_date", values[1])
                    if value:
                        fallback_date_candidates.append((value, {
                            "source": page.get("source"), "page": page.get("page", 1),
                            "attachment_index": page.get("attachment_index", 0),
                            "text": values[1], "caption": page_lines[index + 1], "kind": "header",
                        }))
                    heading = next((pos for pos, item in enumerate(page_lines[:3])
                                    if item.casefold() == "invoice"), None)
                    if heading is not None and heading + 1 < index:
                        seller = page_lines[heading + 1]
                        if re.fullmatch(r"[\w&.,'’()\- ]+\s+Inc\.?", seller, re.IGNORECASE):
                            fallback_supplier_candidates.append((seller, {
                                **source, "text": seller, "kind": "seller_header_block",
                            }))
            if (line.casefold() == "faktura" and index + 2 < len(page_lines)
                    and re.fullmatch(r"nr\.?", page_lines[index + 1], re.IGNORECASE)
                    and re.fullmatch(r"(?=[\w/-]*\d)[\w/-]{1,120}", page_lines[index + 2])):
                fallback_invoice_candidates.append((page_lines[index + 2], {
                    "source": page.get("source"), "page": page.get("page", 1),
                    "attachment_index": page.get("attachment_index", 0),
                    "text": page_lines[index + 2], "caption": "Faktura Nr", "kind": "header",
                }))
            # Колоночный заголовок «Datum …» со значениями строкой ниже: дата берётся
            # из колонки под подписью. Строки позиций аренды и сроков оплаты содержат
            # цифры в строке подписи либо не проходят проверку формата даты.
            if index + 1 < len(page_lines) and not any(ch.isdigit() for ch in line):
                header_tokens = line.split()
                date_columns = [pos for pos, token in enumerate(header_tokens)
                                if re.fullmatch(labels["document_date"], token, re.IGNORECASE)]
                if len(date_columns) == 1:
                    value_tokens = page_lines[index + 1].split()
                    position = date_columns[0]
                    value = (checked_value("document_date", value_tokens[position])
                             if position < len(value_tokens) else None)
                    if value:
                        fallback_date_candidates.append((value, {
                            "source": page.get("source"), "page": page.get("page", 1),
                            "attachment_index": page.get("attachment_index", 0),
                            "text": value_tokens[position],
                            "caption": header_tokens[position], "kind": "header",
                        }))
            if re.fullmatch(r"A(?:TT)?\s+BETALA\s*:?", line, re.IGNORECASE) and index:
                amount_line = re.sub(r"^SEK\s*", "", page_lines[index - 1], flags=re.IGNORECASE)
                amount_line = re.sub(r"\s*(?:SEK|kr)\s*$", "", amount_line, flags=re.IGNORECASE).strip()
                if re.fullmatch(r"-?[\d\s.,]+", amount_line):
                    amount = checked_value("amount_due", amount_line)
                    if amount is not None:
                        fallback_due_candidates.append((amount, {
                            "source": page.get("source"), "page": page.get("page", 1),
                            "attachment_index": page.get("attachment_index", 0),
                            "text": page_lines[index - 1], "caption": line,
                            "kind": "invoice_total",
                        }))
            vat_match = re.fullmatch(
                r"Moms\s+(\d+(?:[,.]\d+)?)\s*%\s+p[åa]\s+(-?[\d.,]+)\s+(-?[\d.,]+)",
                line, re.IGNORECASE,
            )
            if vat_match:
                rate, taxable_raw, vat_raw = vat_match.groups()
                rate_value = parse_decimal(rate)
                taxable = parse_invoice_money(taxable_raw)
                vat = parse_invoice_money(vat_raw)
                if (rate_value is not None and taxable is not None and vat is not None
                        and (taxable * rate_value / 100).quantize(CENT, rounding=ROUND_HALF_UP) == vat):
                    fallback_vat_candidates.append((decimal_text(vat), {
                        "source": page.get("source"), "page": page.get("page", 1),
                        "attachment_index": page.get("attachment_index", 0),
                        "text": vat_raw, "caption": line, "kind": "invoice_total", "priority": 3,
                    }))
        for key, value, caption, value_cell in invoice_fiscal_summary_totals(rows):
            fiscal_summary_matches[key].append((value, {
                "source": page.get("source"), "page": page.get("page", 1),
                "attachment_index": page.get("attachment_index", 0),
                "box": [value_cell[axis] for axis in ("x0", "y0", "x1", "y1")],
                "text": value_cell["text"], "caption": caption["text"],
                "kind": "fiscal_summary_total", "priority": 5,
            }))
        if page.get("page", 1) == 1:
            companies.extend(invoice_seller_blocks(cells, page))
        order_lines, order_sources = invoice_order_lines(rows)
        order_pages.append({**page, "text": "\n".join(order_lines), "line_sources": order_sources})
        for row in rows:
            if not row:
                continue
            rate_match = re.fullmatch(r"(\d+(?:[,.]\d+)?)\s*%\s*MOMS", row[0]["text"], re.IGNORECASE)
            amounts = [(cell, parse_invoice_money(cell["text"])) for cell in row[1:]]
            amounts = [(cell, value) for cell, value in amounts if value is not None]
            if rate_match and len(amounts) == 2:
                rate = parse_decimal(rate_match.group(1))
                (base_cell, taxable), (vat_cell, vat) = amounts
                if (taxable * rate / 100).quantize(CENT, rounding=ROUND_HALF_UP) == vat:
                    candidates["vat_amount"].append((decimal_text(vat), {
                        "page": page.get("page", 1), "attachment_index": page.get("attachment_index", 0),
                        "text": vat_cell["text"], "caption": row[0]["text"],
                        "kind": "invoice_total", "priority": 3,
                        "box": [vat_cell[axis] for axis in ("x0", "y0", "x1", "y1")],
                    }))
        if is_receipt:
            for row in rows:
                for index, cell in enumerate(row):
                    if re.fullmatch(r"Moms", cell["text"], re.IGNORECASE):
                        following = row[index + 1:index + 3]
                        if following:
                            total_value = re.fullmatch(
                                r"totalt\s*:\s*(.+)", following[0]["text"], re.IGNORECASE)
                            total_caption = re.fullmatch(
                                r"totalt\s*:?", following[0]["text"], re.IGNORECASE)
                            value_candidates = (
                                [(following[0], total_value.group(1))]
                                if total_value else
                                [(following[1], following[1]["text"])]
                                if total_caption and len(following) > 1 else []
                            )
                            amount_cells = [(other, parse_invoice_money(value))
                                            for other, value in value_candidates]
                            amount_cells = [(other, value) for other, value in amount_cells
                                            if value is not None]
                            if len(amount_cells) == 1:
                                amount_cell, amount = amount_cells[0]
                                candidates["vat_amount"].append((decimal_text(amount), {
                                    "page": page.get("page", 1),
                                    "attachment_index": page.get("attachment_index", 0),
                                    "caption": "Moms totalt", "text": amount_cell["text"],
                                    "kind": "invoice_total", "priority": 3,
                                    "box": [amount_cell[axis] for axis in ("x0", "y0", "x1", "y1")],
                                }))
                    if re.search(r"\bFöljesedeldatum\s*$", cell["text"], re.IGNORECASE):
                        dates = [other for other in row if other["x0"] >= cell["x1"]
                                 and checked_value("document_date", other["text"]) is not None]
                        if len(dates) == 1:
                            other = dates[0]
                            candidates["document_date"].append((checked_value("document_date", other["text"]), {
                                "page": page.get("page", 1), "attachment_index": page.get("attachment_index", 0),
                                "caption": "Följesedeldatum", "text": other["text"], "kind": "header",
                                "box": [other[axis] for axis in ("x0", "y0", "x1", "y1")],
                            }))
                    included_vat = re.fullmatch(
                        r"TOTAL\s*\(\s*Inkl\.?\s*moms\s+(SEK|EUR|NOK|DKK)\s+([\d\s.,]+)\s*\)",
                        cell["text"], re.IGNORECASE,
                    )
                    if included_vat:
                        gross_cells = [other for other in row if other["x0"] >= cell["x1"]
                                       and parse_invoice_money(other["text"]) is not None]
                        vat = decimal_text(parse_invoice_money(included_vat.group(2)))
                        if len(gross_cells) == 1 and vat is not None:
                            for key, other, value in (
                                ("vat_amount", cell, vat),
                                ("gross_amount", gross_cells[0], decimal_text(parse_invoice_money(gross_cells[0]["text"]))),
                            ):
                                candidates[key].append((value, {
                                    "page": page.get("page", 1), "attachment_index": page.get("attachment_index", 0),
                                    "caption": cell["text"], "text": other["text"], "kind": "invoice_total",
                                    "priority": 3, "box": [other[axis] for axis in ("x0", "y0", "x1", "y1")],
                                }))
        for cell in cells:
            cell_text = cell["text"].strip()
            if fields.get("currency_code") == "UNKNOWN":
                currency_codes = set(re.findall(r"\b(SEK|EUR|NOK|DKK|USD|GBP|CHF|PLN)\b", "\n".join(item["text"] for item in cells), re.IGNORECASE))
                if len(currency_codes) == 1:
                    fields["currency_code"] = currency_codes.pop().upper()
            for key, label in labels.items():
                if legacy_number and key == "invoice_number":
                    continue
                if key == "gross_amount" and not is_receipt and re.fullmatch(
                        r"Totalt", cell_text, re.IGNORECASE):
                    # An unqualified total is safe only in a labelled fiscal summary,
                    # never an item-table subtotal.
                    if not any(cell in row and any(re.fullmatch(
                            rf"(?:{labels['amount_due']}|{labels['net_amount']})\s*:?",
                            other["text"].strip(), re.IGNORECASE) for other in row if other is not cell)
                               for row in rows):
                        continue
                if (key == "vat_amount" and re.fullmatch(r"Moms", cell_text, re.IGNORECASE)
                        and re.search(
                            r"\b(?:Total\s+moms|Moms\s+totalt|Moms\s*belopp)\b",
                            "\n".join(page_lines), re.IGNORECASE,
                        )):
                    continue
                if key == "gross_amount" and any(
                    cell in row and any(
                        other["x1"] <= cell["x0"]
                        and re.fullmatch(r"Moms", other["text"].strip(), re.IGNORECASE)
                        for other in row)
                    for row in rows
                ):
                    continue
                if is_receipt and key == "gross_amount" and any(
                    cell in row and sum(bool(re.fullmatch(
                        r"Antal|A\s*pris|Rabatt\s*(?:%|kr)|Artikel\s*nr|Beskrivning", other["text"], re.IGNORECASE
                    )) for other in row) >= 2 for row in rows
                ):
                    continue
                if key == "due_date" and re.match(rf"^(?:{label})(?:\s|:|$)", cell_text, re.IGNORECASE):
                    due_caption_seen = True
                inline = re.fullmatch(rf"(?:{label})(?:\s*:\s*|\s+)(.+)", cell_text, re.IGNORECASE)
                raw_value = inline.group(1) if inline else None
                value_cell = cell
                if re.fullmatch(rf"(?:{label})\s*:?", cell_text, re.IGNORECASE):
                    def is_caption(other):
                        return any(re.fullmatch(
                            rf"(?:{caption})\s*:?", other["text"].strip(), re.IGNORECASE
                        ) for caption in amount_caption_patterns)

                    row_tolerance = 6 if is_receipt and key == "vat_amount" and re.match(r"Varav\s+moms", cell_text, re.IGNORECASE) else 4
                    same_row_values = [other for other in cells if other["x0"] >= cell["x1"]
                                       and abs(other["y0"] - cell["y0"]) < row_tolerance
                                       and checked_value(key, other["text"]) is not None
                                       and not any(is_caption(between)
                                                   and cell["x1"] <= between["x0"] < other["x0"]
                                                   and abs(between["y0"] - cell["y0"]) < row_tolerance for between in cells)]
                    right_headers = [other["x0"] for other in cells
                                     if abs(other["y0"] - cell["y0"]) < 4 and other["x0"] > cell["x0"]]
                    right_edge = min(right_headers) if right_headers else cell["x1"] + 100
                    aggregate_values = []
                    if key == "vat_amount" and re.fullmatch(r"Moms\s*belopp(?:\s*SEK)?", cell_text, re.IGNORECASE):
                        total_rows = [row for row in rows if 4 < row[0]["y0"] - cell["y0"] < 120
                                      and re.fullmatch(r"Totalt?", row[0]["text"].strip(), re.IGNORECASE)]
                        if total_rows:
                            aggregate_values = [item for item in total_rows[0]
                                                if cell["x0"] - 5 <= item["x0"] < right_edge - 5
                                                and checked_value(key, item["text"]) is not None]
                    neighbors = [other for other in cells if other is not cell and (
                        4 < other["y0"] - cell["y0"] < 42
                            and (cell["x0"] - 5 <= (other["x0"] + other["x1"]) / 2 < right_edge - 5
                                or abs(other["x1"] - cell["x1"]) < 6)
                        and not any(is_caption(between) and cell["y0"] + 4 < between["y0"] <= other["y0"] + 2
                                    and abs(between["x0"] - cell["x0"]) < 25 for between in cells)
                    ) and checked_value(key, other["text"]) is not None]
                    if key == "vat_amount" and re.fullmatch(r"Moms\s*belopp(?:\s*SEK)?", cell_text, re.IGNORECASE):
                        neighbors = [other for other in neighbors if abs(other["x1"] - cell["x1"]) < 8
                                     or cell["x0"] <= other["x0"] and other["x1"] <= cell["x1"] + 8]
                    if len(aggregate_values) == 1:
                        value_cell = aggregate_values[0]
                        raw_value = value_cell["text"]
                    elif len(same_row_values) == 1:
                        value_cell = same_row_values[0]
                        raw_value = value_cell["text"]
                    elif not same_row_values and neighbors:
                        distance = min(abs(other["y0"] - cell["y0"]) for other in neighbors)
                        nearest = [other for other in neighbors if abs(other["y0"] - cell["y0"]) == distance]
                        if len(nearest) == 1:
                            value_cell = nearest[0]
                            raw_value = value_cell["text"]
                value = checked_value(key, raw_value) if raw_value is not None else None
                if value is not None:
                    source = {"source": page.get("source"), "page": page.get("page", 1),
                              "attachment_index": page.get("attachment_index", 0),
                              "box": [value_cell[axis] for axis in ("x0", "y0", "x1", "y1")],
                              "text": value_cell["text"], "caption": cell_text,
                              "kind": "invoice_total" if "amount" in key else "header"}
                    if key == "vat_amount":
                        row_with_total = any(value_cell in row and re.fullmatch(r"Totalt?", row[0]["text"].strip(), re.IGNORECASE) for row in rows)
                        ledger_row = any(cell in row and any(other is not cell and is_caption(other) for other in row) for row in rows) if re.fullmatch(rf"(?:{label})\s*:?", cell_text, re.IGNORECASE) else False
                        source["priority"] = (4 if re.fullmatch(r"Moms\s*belopp\s+i\s+SEK", cell_text, re.IGNORECASE)
                                              else 3 if row_with_total or ledger_row or re.search(r"\d.*%", cell_text)
                                              else 2 if re.search(r"belopp", cell_text, re.IGNORECASE) else 1)
                    candidates[key].append((value, source))
    candidates["invoice_number"].extend(legacy_invoice_numbers)
    for key, matches in legacy_invoice_totals.items():
        if matches:
            attachments = {source["attachment_index"] for _, source in matches}
            candidates[key] = matches + [
                (value, source) for value, source in candidates[key]
                if source.get("attachment_index", 0) not in attachments
            ]
    for key, fallbacks in (
        ("invoice_number", fallback_invoice_candidates),
        ("gross_amount", fallback_gross_candidates),
        ("net_amount", fallback_net_candidates),
        ("vat_amount", fallback_vat_candidates),
        ("amount_due", fallback_due_candidates),
        ("document_date", fallback_date_candidates),
    ):
        if not candidates[key]:
            candidates[key].extend(fallbacks)
    if not candidates["supplier_name"] and text_supplier_name:
        supplier_page = next((
            page for page in pages
            if re.search(r"^\s*(?:Leverantör|Leverantor|Supplier|Seller)\s*[:\s]",
                         str(page.get("text") or ""), re.IGNORECASE | re.MULTILINE)
        ), pages[0] if pages else {})
        candidates["supplier_name"].append((text_supplier_name, {
            "page": supplier_page.get("page", 1),
            "text": text_supplier_name,
            "caption": "explicit supplier label",
            "kind": "explicit_supplier_label",
        }))
    if (fields.get("document_type") == "invoice" and not candidates["supplier_name"]
            and any(caption == "OCR / Kundnr" for _, caption, _ in recipient_matches)):
        # In this layout an address alone is not proof of the issuer. A later
        # footer must agree with the first page's invoice number and OCR.
        parties = registered_invoice_parties(pages)
        companies = [c for c in companies if _identity_key(c[1]) not in recipient_names]
        fallback_supplier_candidates = [(name, src) for name, src in fallback_supplier_candidates
                                        if _identity_key(name) not in recipient_names]
        if (parties and len(recipient_names) == 1
                and all(_identity_key(c[1]) == _identity_key(parties["supplier_name"])
                        for c in companies if c[0] >= 95)
                and all(all(v == parties[k] for v, _ in candidates[k])
                        for k in ("invoice_number", "payment_reference"))):
            origin = {k: parties[k] for k in ("page", "attachment_index")}
            origin.update(kind="seller_registration_block", caption="Adress / Organisationsnr / Momsreg. nr")
            seller = parties["supplier_name"]
            candidates["supplier_name"].append((seller, {**origin, "text": seller}))
            identity = {k: parties[k] for k in ("supplier_org_number", "supplier_vat_number")}
            supplier_identity = {"values": identity, "sources": {
                key: {**origin, "text": value} for key, value in identity.items()}}
    if not candidates["supplier_name"] and companies:
        priority = max(item[0] for item in companies)
        best = [item for item in companies if item[0] == priority]
        if len({item[1].casefold() for item in best}) == 1:
            _, company, page, cell, kind = best[0]
            candidates["supplier_name"].append((company, {"page": page.get("page", 1), "text": cell["text"],
                                                       "kind": kind}))
            supplier_identity = invoice_supplier_identifiers(page, company)
    if not candidates["supplier_name"]:
        candidates["supplier_name"].extend(fallback_supplier_candidates)
    fiscal_summary_pages = {
        (source.get("attachment_index", 0), source["page"])
        for _, source in candidates["taxable_net_amount"]
        if any((other.get("attachment_index", 0), other["page"]) ==
               (source.get("attachment_index", 0), source["page"])
               for _, other in candidates["exempt_net_amount"])
    }
    diagnostics = list(recipient_diagnostics)
    if "unverified" in till_tables.values():
        diagnostics.append("Не удалось сверить BRUTTO, MOMS и NETTO с итогом чека. Проверьте суммы по оригиналу.")
    for key, matches in candidates.items():
        if key in {"net_amount", "vat_amount", "gross_amount"}:
            matches = [(v, s) for v, s in matches if (s.get("attachment_index", 0), s.get("page", 1)) not in till_tables
                       or s.get("kind") == "verified_till_tax_row"
                       or s.get("caption", "").strip().casefold() not in {"netto", "moms", "brutto"}]
        if key in fiscal_summary_matches and fiscal_summary_matches[key]:
            matches = fiscal_summary_matches[key]
        if key == "vat_amount" and fiscal_summary_pages:
            matches = [(value, source) for value, source in matches
                       if (source.get("attachment_index", 0), source["page"]) in fiscal_summary_pages]
        if key == "vat_amount" and matches:
            priority = max(source.get("priority", 1) for _, source in matches)
            matches = [(value, source) for value, source in matches if source.get("priority", 1) == priority]
        values = {value for value, _ in matches}
        if len(values) == 1:
            fields[key] = matches[0][0]
            field_sources[key] = [source for _, source in matches]
        elif len(values) > 1:
            fields[key] = None
            diagnostics.append(f"Несколько различных значений поля {key}; требуется сверка по оригиналу.")
        elif key not in ("currency_code",):
            fields[key] = None
    if is_receipt:
        def amount_boxes(key):
            return {(s.get("attachment_index", 0), s.get("page", 1), tuple(s["box"]))
                    for s in field_sources.get(key, []) if s.get("box")}

        if amount_boxes("net_amount") & amount_boxes("vat_amount"):
            for key in ("net_amount", "vat_amount"):
                fields[key] = None
                field_sources.pop(key, None)
            diagnostics.append("Одна сумма на чеке прочитана и как нетто, и как НДС. Сверьте обе суммы.")
    if supplier_identity is not None:
        for key in ("supplier_org_number", "supplier_vat_number"):
            fields[key] = supplier_identity["values"].get(key)
            if key in supplier_identity["sources"]:
                field_sources[key] = [supplier_identity["sources"][key]]
    if fields.get("net_amount") is None and all(fields.get(key) is not None for key in ("taxable_net_amount", "exempt_net_amount", "vat_amount", "gross_amount")):
        explicit_net = Decimal(fields["taxable_net_amount"]) + Decimal(fields["exempt_net_amount"])
        # A fiscal overview may print an adjustment before its inclusive total.
        if (len(fiscal_summary_pages) == 1 and len({p.get("attachment_index", 0) for p in pages}) == 1
                and not candidates["rounding_amount"]
                and fields.get("amount_due") == fields["gross_amount"]):
            overview = next(page for page in pages if
                            (page.get("attachment_index", 0), page.get("page", 1)) in fiscal_summary_pages)
            adjustments = re.findall(r"^\s*Justeringsbelopp[ \t]+([−-]?[\d ,.]+)\s*$",
                                     overview.get("text", ""), re.I | re.M)
            if len(adjustments) == 1:
                adjustment = parse_invoice_money(adjustments[0].replace("−", "-"))
                before_adjustment = explicit_net + Decimal(fields["vat_amount"])
                if adjustment is not None and before_adjustment + adjustment == Decimal(fields["amount_due"]):
                    fields["rounding_amount"] = decimal_text(adjustment)
                    field_sources["rounding_amount"] = [{"kind": "invoice_total", "caption": "Justeringsbelopp",
                                                         "page": overview.get("page", 1), "text": adjustments[0]}]
                    fields["gross_amount"] = decimal_text(before_adjustment)
                    field_sources["gross_amount"] = (field_sources["taxable_net_amount"]
                                                     + field_sources["exempt_net_amount"] + field_sources["vat_amount"])
        if explicit_net + Decimal(fields["vat_amount"]) == Decimal(fields["gross_amount"]):
            fields["net_amount"] = decimal_text(explicit_net)
            field_sources["net_amount"] = field_sources.get("taxable_net_amount", []) + field_sources.get("exempt_net_amount", [])
    amount_due = parse_decimal(fields.get("amount_due"))
    rounding_amount = parse_decimal(fields.get("rounding_amount"))
    derived_gross = False
    for page in pages:
        insurance = _clean_extracted_text(page.get("text") or "")
        exemption = re.search(r"Avseende försäkrings- och försäkringsförmedlartjänster tillämpas undantaget för moms", insurance, re.I)
        subtotal = re.search(r"^Belopp:\s*([\d ,.]+)\s*$", insurance, re.M | re.I)
        if (exemption and subtotal and "Fordonsförsäkring" in insurance
                and re.search(r"^Att betala:", insurance, re.I | re.M)
                and len({p.get("attachment_index", 0) for p in pages}) == 1
                and not candidates["vat_amount"] and not candidates["net_amount"]
                and fields.get("vat_amount") is None and amount_due is not None and rounding_amount is not None):
            premium = parse_invoice_money(subtotal[1])
            if premium is not None and premium + rounding_amount == amount_due:
                fields["net_amount"] = decimal_text(premium)
                fields["vat_amount"] = "0.00"
                for key, evidence in (("vat_amount", exemption[0]), ("net_amount", subtotal[0].strip())):
                    field_sources[key] = [{"kind": "insurance_statement", "page": page.get("page", 1),
                                           "text": evidence}]
    if (fields.get("gross_amount") is None and amount_due is not None
            and rounding_amount is not None and not fields.get("prepaid")
            and field_sources.get("amount_due") and field_sources.get("rounding_amount")):
        fields["gross_amount"] = decimal_text(amount_due - rounding_amount)
        field_sources["gross_amount"] = [{
            "kind": "derived_from_stated_totals",
            "operation": "amount_due_minus_explicit_rounding",
            "sources": field_sources["amount_due"] + field_sources["rounding_amount"],
        }]
        derived_gross = True
    if (derived_gross and fields.get("net_amount") is None
            and fields.get("vat_amount") is not None and field_sources.get("vat_amount")):
        fields["net_amount"] = decimal_text(
            Decimal(fields["gross_amount"]) - Decimal(fields["vat_amount"]))
        field_sources["net_amount"] = [{
            "kind": "derived_from_stated_totals",
            "operation": "gross_minus_explicit_vat",
            "sources": field_sources["gross_amount"] + field_sources["vat_amount"],
        }]
    if (is_receipt and fields.get("net_amount") is None
            and fields.get("gross_amount") is not None and fields.get("vat_amount") is not None
            and field_sources.get("gross_amount") and field_sources.get("vat_amount")):
        fields["net_amount"] = decimal_text(Decimal(fields["gross_amount"]) - Decimal(fields["vat_amount"]))
        field_sources["net_amount"] = [{"kind": "derived_from_stated_totals", "operation": "gross_minus_vat",
                                        "sources": field_sources["gross_amount"] + field_sources["vat_amount"]}]
    if not candidates["net_amount"] and fields.get("net_amount") is None:
        gross, vat = (parse_decimal(fields.get(key)) for key in ("gross_amount", "vat_amount"))
        summaries = [source for source in field_sources.get("gross_amount", [])
                     if source.get("kind") == "payment_slip_summary"
                     and dict(source, caption="Varav moms") in field_sources.get("vat_amount", [])]
        if summaries and gross is not None and vat is not None and 0 <= vat <= gross:
            fields["net_amount"] = decimal_text(gross - vat)
            field_sources["net_amount"] = [{"kind": "derived_from_stated_totals", "operation": "gross_minus_vat",
                                            "sources": summaries}]
    fields["rounding_amount"] = fields.get("rounding_amount")
    net_value, vat_value = (parse_decimal(fields.get(key)) for key in ("net_amount", "vat_amount"))
    gross_value = parse_decimal(fields.get("gross_amount"))
    if net_value is not None and vat_value is not None:
        expected_gross = net_value + vat_value
        if gross_value is None:
            fields["gross_amount"] = decimal_text(expected_gross)
            gross_value = expected_gross
            field_sources["gross_amount"] = [{
                "kind": "derived_from_stated_totals", "operation": "net_plus_vat",
                "sources": field_sources.get("net_amount", []) + field_sources.get("vat_amount", []),
            }]
        elif abs(expected_gross - gross_value) > Decimal("0.02"):
            diagnostics.append("Сумма без НДС + НДС не совпадает с итогом до округления.")
    if (fields.get("document_type") == "receipt" and gross_value is not None
            and fields.get("currency_code") == "USD"):
        line_total = _receipt_line_amount_total(text, fields.get("currency_code"))
        if line_total is not None and abs(line_total - gross_value) > Decimal("0.02"):
            diagnostics.append("Сумма позиций чека не совпадает с итогом документа.")
    fields["field_sources"] = field_sources
    due_matches = candidates["due_date"]
    explicit_due_caption = due_caption_seen or any(re.search(rf"(?:{labels['due_date']})", str(page.get("text") or ""), re.IGNORECASE)
                               for page in pages)
    if due_matches:
        fields["due_date_kind"] = "explicit" if fields.get("due_date") else "ambiguous"
    elif explicit_due_caption:
        fields["due_date_kind"] = "ambiguous"
    else:
        fields["due_date_kind"] = "absent"
        terms = re.findall(r"Betalningsvillkor\s*:?\s*(\d{1,3})\s*(?:dagar|days)(?:\s+netto)?\b", text, re.IGNORECASE)
        if len(set(terms)) == 1 and fields.get("document_date") and 0 <= int(terms[0]) <= 365:
            fields["due_date"] = (datetime.strptime(fields["document_date"], "%Y-%m-%d") + timedelta(days=int(terms[0]))).strftime("%Y-%m-%d")
            fields["due_date_kind"] = "calculated"
            field_sources["due_date"] = [{"kind": "payment_terms", "days": int(terms[0]),
                                          "base_date": fields["document_date"], "text": "Betalningsvillkor: " + terms[0] + " dagar"}]
        elif terms:
            fields["due_date_kind"] = "ambiguous"
    fields["due_date_review_required"] = fields["due_date_kind"] in {"ambiguous", "calculated"}
    fields["due_date_reviewed"] = False
    fields["due_date_evidence"] = field_sources.get("due_date", [source for _, source in due_matches])
    if fields["due_date_review_required"]:
        diagnostics.append("Срок оплаты рассчитан по условиям или неоднозначен; требуется явная сверка, это не распознанная дата документа.")
    fields["allocation_basis"] = "net"
    fields["raw_text"] = raw_text
    fields.update(invoice_context(text))
    if is_receipt and paid_order:
        fields["prepaid"] = True
        # The VAT number printed under the purchaser's order is not the store's ID.
        fields["supplier_org_number"] = fields["supplier_vat_number"] = None
    fields["document_total"] = fields.get("gross_amount")
    if non_invoice_type:
        fields.update(
            supplier_name=None, supplier_org_number=None, supplier_vat_number=None,
            invoice_number=None, document_date=None, due_date=None, payment_reference=None,
        )
        if non_invoice_type == "order_confirmation":
            diagnostics.append(
                "Распознано уведомление о заказе; суммы из него не являются подтверждёнными суммами фактуры.")
        elif fields.get("document_subtype") == "infrastructure_fee_decision":
            diagnostics.append(
                "Распознано решение об инфраструктурном сборе, а не фактура; эмитент и получатель разделены.")
        else:
            diagnostics.append(
                "Распознано решение о транспортном налоге, а не фактура; данные получателя не являются данными поставщика.")
    fields["review_reasons"] = diagnostics
    from document_costs import extract_cost_fields
    fields["object_cost_fields"] = extract_cost_fields(pages, fields)
    if fields.get("document_type") == "tax_decision":
        object_fields = fields["object_cost_fields"]
        object_sources = object_fields.get("field_sources") or {}
        for key in ("supplier_name", "recipient_name", "document_date", "due_date", "payment_reference",
                    "currency_code", "gross_amount"):
            fields[key] = object_fields.get(key)
            if key in object_sources:
                field_sources[key] = object_sources[key]
            else:
                field_sources.pop(key, None)
        fields["recipient_name"] = object_fields.get("recipient_name")
        fields["due_date_kind"] = "explicit" if fields.get("due_date") else "absent"
        fields["due_date_review_required"] = False
        fields["due_date_reviewed"] = False
        fields["review_reasons"] = [
            reason for reason in fields["review_reasons"]
            if not reason.startswith("Срок оплаты рассчитан по условиям или неоднозначен;")
        ]
        fields["document_total"] = fields.get("gross_amount")
    for key in required_document_fields(fields.get("document_type")):
        if fields.get(key) in (None, "", "UNKNOWN"):
            fields["review_reasons"].append(f"Не подтверждено поле {key}; проверьте оригинал.")
    if fields.get("document_type") == "receipt" and fields.get("vat_amount") is None:
        fields["review_reasons"].append("Отдельная сумма НДС не указана; значение оставлено неизвестным.")
    net = parse_decimal(fields.get("net_amount"))
    vat = parse_decimal(fields.get("vat_amount"))
    due = parse_decimal(fields.get("amount_due"))
    rounding = parse_decimal(fields.get("rounding_amount")) if fields.get("rounding_amount") is not None else Decimal(0)
    if not fields.get("prepaid") and None not in (net, vat, due, rounding) and net + vat + rounding != due:
        fields["review_reasons"].append("Сумма без НДС + НДС + округление не совпадает с суммой к оплате.")
    proposal = parse_project_order_allocations(order_pages)
    if not proposal["orders"] and fields.get("net_amount") is not None:
        markers = []
        order_ids = set()
        for page in order_pages:
            for index, line in enumerate(page["text"].splitlines()):
                marker = re.fullmatch(r"Proj\.nr\.:\s*(.+)", line, re.IGNORECASE)
                order = re.fullmatch(
                    r"(?:Order nr|Sälj\.ordnr\.)\s*:\s*(\S+)", line, re.IGNORECASE)
                if marker:
                    markers.append((marker.group(1), page, page["line_sources"][index]))
                if order:
                    order_ids.add(order.group(1))
        if len({marker[0] for marker in markers}) == 1 and len(order_ids) == 1:
            marker, page, source = markers[0]
            proposal["orders"].append({
                "project_code": marker if re.fullmatch(r"[A-Za-z]*\d[\w./-]*", marker) else None,
                "original_marker": marker, "order_id": next(iter(order_ids)),
                "net_amount": fields["net_amount"], "vat_amount": None, "ambiguous": False,
                "sources": [{**source, "source": page.get("source"), "page": page.get("page", 1),
                             "attachment_index": page.get("attachment_index", 0)}],
            })
    fields["order_proposals"] = proposal["orders"]
    fields["suggested_verification_status"] = "requires_review"
    return fields


def due_date_edit(fields, value, reviewed):
    original = str(fields.get("due_date") or "").strip()
    raw = str(value or "").strip()
    origin = fields.get("due_date_kind") or ("manual" if original else "absent")
    changed = raw != original
    kind = ("manual" if raw else "ambiguous") if changed else origin
    evidence = list(fields.get("due_date_evidence") or [])
    if changed:
        evidence.append({"kind": "manual", "previous_due_date": original or None, "previous_kind": origin})
    return {"due_date": raw or None, "due_date_kind": kind,
            "due_date_review_required": kind in {"calculated", "ambiguous"} or not changed and fields.get("due_date_review_required") is True,
            "due_date_reviewed": bool(raw) if changed else reviewed is True, "due_date_evidence": evidence}


def due_date_issues(fields):
    raw = str(fields.get("due_date") or "").strip()
    if raw:
        try:
            datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            return ["Срок оплаты должен быть корректной датой ГГГГ-ММ-ДД."]
    kind = fields.get("due_date_kind") or ("manual" if raw else "absent")
    if kind == "ambiguous" and not raw:
        return ["Неоднозначный срок оплаты: выберите и укажите проверенную дату, не оставляйте догадку."]
    if (fields.get("due_date_review_required") or kind in {"calculated", "ambiguous"}) and fields.get("due_date_reviewed") is not True:
        return ["Сверьте срок оплаты и подтвердите его источник: рассчитанная дата не является явно указанной."]
    return []


def parse_project_order_allocations(pages: list[dict[str, Any]]) -> dict[str, Any]:
    money_token = r"-?\d[\d.,' \u00a0]*"

    def parse_order_amount(raw):
        raw = raw.strip()
        valid_formats = (
            r"-?(?:\d+(?:[,.]\d{1,2})?"
            r"|\d{1,3}(?:[ '\u00a0]\d{3})+(?:[,.]\d{1,2})?"
            r"|\d{1,3}(?:\.\d{3})+,\d{1,2}"
            r"|\d{1,3}(?:,\d{3})+\.\d{1,2})"
        )
        return parse_decimal(raw) if re.fullmatch(valid_formats, raw) else None

    project_pattern = re.compile(
        r"^\s*Proj\s*\.\s*nr\s*\.?(?:\s*[:#]\s*|\s+)(\S.*?)\s*$",
        re.IGNORECASE,
    )
    order_pattern = re.compile(
        r"^\s*(?:Order\s*(?:nr\.?|no\.?|number|#)|Ordernummer|Sälj\s*\.\s*ordnr\s*\.?)\s*[:#]?\s*([\w./-]+)",
        re.IGNORECASE,
    )
    total_pattern = re.compile(
        r"^\s*Summa\s+order\s*(?:exkl\.?\s*moms)?\s*[:=]?\s*"
        rf"({money_token})",
        re.IGNORECASE,
    )
    vat_pattern = re.compile(
        r"^\s*(?:Moms(?:belopp)?\s+(?:på\s+)?order|Ordermoms|VAT\s+order(?:\s+amount)?)"
        r"\s*(?:(?P<rate>\d+(?:[,.]\d+)?)\s*%)?\s*[:=]\s*"
        rf"(?P<amount>{money_token})",
        re.IGNORECASE,
    )

    current_project = None
    current_order = None
    last_order_key = None
    orders_by_key = {}
    warnings = []
    project_since_total = False
    attachment = None
    for page in pages:
        if page.get("elements") and not page.get("line_sources"):
            rows = invoice_layout_rows(page["elements"])
            if _legacy_beijer_number(rows):
                lines, sources = _legacy_beijer_order_lines(rows)
                page = {**page, "text": "\n".join(lines), "line_sources": sources}
        source_name = str(page.get("source") or page.get("name") or "PDF")
        page_attachment = (page.get("attachment_index", 0), source_name)
        if attachment != page_attachment:
            current_project = current_order = last_order_key = None
            project_since_total = False
            attachment = page_attachment
        page_number = int(page.get("page") or 1)
        for line_number, line in enumerate(str(page.get("text") or "").splitlines(), 1):
            project_match = project_pattern.search(line)
            if project_match:
                new_project = project_match.group(1).strip()
                if current_project and normalize_object_marking(new_project) != normalize_object_marking(current_project):
                    if last_order_key is not None:
                        current_order = None
                    last_order_key = None
                current_project = new_project
                project_since_total = True
            order_match = order_pattern.search(line)
            if order_match:
                new_order = order_match.group(1).strip()
                if current_order is None or new_order.casefold() != current_order.casefold():
                    if not project_since_total:
                        current_project = None
                    last_order_key = None
                current_order = new_order
            vat_match = vat_pattern.search(line)
            if vat_match:
                vat_amount = parse_order_amount(vat_match.group("amount"))
                target = orders_by_key.get(last_order_key)
                if vat_amount is not None and target is not None:
                    components = target.setdefault("vat_components", {})
                    vat_value = Decimal(decimal_text(vat_amount))
                    component_key = decimal_text(parse_decimal(vat_match.group("rate"))) or "total"
                    if (
                        component_key in components and components[component_key] != vat_value
                        or component_key == "total" and any(key != "total" for key in components)
                        or component_key != "total" and "total" in components
                    ):
                        target["ambiguous"] = True
                        target["vat_ambiguous"] = True
                        warnings.append(f"Неоднозначный VAT заказа {current_order or current_project}: {source_name}, стр. {page_number}.")
                    else:
                        components[component_key] = vat_value
                    target["sources"].append({
                        "source": source_name, "page": page_number,
                        "line": line_number, "text": line.strip(),
                        "attachment_index": int(page.get("attachment_index") or 0),
                    })
                elif vat_amount is not None:
                    warnings.append(f"Moms order utan найденного Summa order: {source_name}, стр. {page_number}.")
                else:
                    warnings.append(f"Неоднозначный формат VAT заказа: {source_name}, стр. {page_number}.")
                continue
            total_match = total_pattern.search(line)
            if not total_match:
                continue
            amount = parse_order_amount(total_match.group(1))
            if amount is None:
                warnings.append(f"Не удалось прочитать Summa order: {source_name}, стр. {page_number}.")
                continue
            amount = Decimal(decimal_text(amount))
            source = {
                "source": source_name,
                "page": page_number,
                "line": line_number,
                "text": line.strip(),
                "attachment_index": int(page.get("attachment_index") or 0),
            }
            if page.get("line_sources"):
                source.update(page["line_sources"][line_number - 1])
            project_since_total = False
            if current_order:
                key = (attachment, "order", current_order.casefold(), normalize_object_marking(current_project))
            else:
                key = (attachment, "project-total", normalize_object_marking(current_project), decimal_text(amount))
            existing = orders_by_key.get(key)
            if existing is not None:
                if existing["net_amount"] != decimal_text(amount):
                    existing["ambiguous"] = True
                    warnings.append(
                        f"Повторный Order/Summa order имеет разные суммы: {source_name}, стр. {page_number}."
                    )
                elif not current_order:
                    existing["ambiguous"] = True
                    warnings.append(
                        f"Повторный итог без номера заказа неоднозначен и не просуммирован повторно: "
                        f"{current_project or 'код не найден'}, {source_name}, стр. {page_number}."
                    )
                existing["sources"].append(source)
                last_order_key = key
                continue
            orders_by_key[key] = {
                "order_id": current_order,
                "project_code": current_project if current_project and re.fullmatch(r"[A-Za-z]*\s*\d[A-Za-z0-9 -]*", current_project) else None,
                "original_marker": current_project,
                "net_amount": decimal_text(amount),
                "vat_amount": None,
                "sources": [source],
                "ambiguous": current_project is None and current_order is None,
                "vat_components": {},
            }
            last_order_key = key
            if current_project is None and current_order is None:
                warnings.append(f"Summa order без Proj.nr: {source_name}, стр. {page_number}.")

    orders = list(orders_by_key.values())
    for order in orders:
        components = order.pop("vat_components", {})
        if components and not order.pop("vat_ambiguous", False):
            vat_amount = sum(components.values(), Decimal(0))
            order["vat_amount"] = decimal_text(vat_amount)
            order["gross_amount"] = decimal_text(Decimal(order["net_amount"]) + vat_amount)
        else:
            warnings.append(
                f"НДС для заказа {order.get('order_id') or order.get('project_code') or 'без кода'} "
                "не распознан; распределение требует ручной сверки."
            )
    total_net = sum((Decimal(item["net_amount"]) for item in orders), Decimal(0))
    return {
        "orders": orders,
        "net_total": decimal_text(total_net),
        "warnings": list(dict.fromkeys(warnings)),
        "requires_review": bool(warnings) or any(item["ambiguous"] or not item["project_code"] for item in orders),
    }


def build_project_order_allocations(orders, net_amount, vat_amount, gross_amount):
    totals = [parse_decimal(value) for value in (net_amount, vat_amount, gross_amount)]
    if any(value is None for value in totals):
        raise ValueError("Для сверки заказов укажите net, VAT и gross фактуры.")
    expected = [Decimal(decimal_text(value)) for value in totals]
    if expected[0] + expected[1] != expected[2]:
        raise ValueError("Net плюс VAT должны равняться gross фактуры.")
    actual = [Decimal(0), Decimal(0), Decimal(0)]
    grouped = {}
    project_objects = {}
    for order in orders:
        if order.get("ambiguous") or not str(order.get("project_code") or "").strip():
            raise ValueError("Исправьте и сверьте неоднозначные строки заказов по оригиналу.")
        if order.get("object_id") is None:
            raise ValueError("Выберите существующий объект для каждого заказа.")
        net_value = parse_decimal(order.get("net_amount"))
        vat_value = parse_decimal(order.get("vat_amount"))
        if net_value is None or vat_value is None:
            raise ValueError("Для каждого заказа нужны явные net и VAT; пропорциональный расчёт запрещён.")
        net_value = Decimal(decimal_text(net_value))
        vat_value = Decimal(decimal_text(vat_value))
        gross_value = net_value + vat_value
        object_id = int(order["object_id"])
        project_key = str(order["project_code"]).strip().casefold()
        if project_key in project_objects and project_objects[project_key] != object_id:
            raise ValueError("Один код проекта не может обозначать разные объекты одного поставщика.")
        project_objects[project_key] = object_id
        category, category_source = confirmed_expense_category(
            order.get("expense_category"), order.get("expense_category_source"),
        )
        group_key = (object_id, category)
        if group_key not in grouped:
            grouped[group_key] = {
                "object_id": object_id, "expense_category": category,
                "expense_category_source": category_source,
                "expense_category_evidence": order.get("expense_category_evidence") or "",
                "net_amount": Decimal(0), "vat_amount": Decimal(0),
                "gross_amount": Decimal(0), "notes": [],
            }
        allocation = grouped[group_key]
        for index, (key, value) in enumerate((
            ("net_amount", net_value), ("vat_amount", vat_value), ("gross_amount", gross_value),
        )):
            allocation[key] += value
            actual[index] += value
        pages = ",".join(str(source.get("page")) for source in order.get("sources") or [])
        source_note = (
            f"Proj.nr. {order['project_code']}; Order {order.get('order_id') or '—'}; стр. {pages}"
        )
        allocation["notes"].append(
            "; ".join(filter(None, (str(order.get("note") or "").strip(), source_note)))
        )
    if actual != expected:
        raise ValueError("Суммы заказов должны точно совпасть с net, VAT и gross фактуры.")
    return [{
        "object_id": item["object_id"],
        "expense_category": item["expense_category"],
        "expense_category_source": item["expense_category_source"],
        "expense_category_evidence": item["expense_category_evidence"],
        "net_amount": decimal_text(item["net_amount"]),
        "vat_amount": decimal_text(item["vat_amount"]),
        "gross_amount": decimal_text(item["gross_amount"]),
        "note": "; ".join(item["notes"])[:500],
    } for item in grouped.values()]


def invoice_net_schema_ready(connection):
    document_columns = {row[1] for row in connection.execute("PRAGMA table_info(expense_documents)")}
    allocation_columns = {row[1]: row for row in connection.execute("PRAGMA table_info(expense_allocations)")}
    return (
        {"rounding_amount", "amount_due", "allocation_basis"}.issubset(document_columns)
        and {"destination", "expense_category"}.issubset(allocation_columns)
        and not allocation_columns["allocated_gross"][3]
    )


def migrate_invoice_net_schema(connection):
    if invoice_net_schema_ready(connection):
        return ensure_expense_allocation_category_schema(connection)
    if connection.in_transaction:
        raise ValueError("Миграция требует отдельной транзакции и предварительной резервной копии.")
    try:
        connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(expense_documents)")}
        for name, definition in (("rounding_amount", "TEXT"), ("amount_due", "TEXT"),
                                 ("allocation_basis", "TEXT NOT NULL DEFAULT 'gross'")):
            if name not in columns:
                connection.execute(f"ALTER TABLE expense_documents ADD COLUMN {name} {definition}")
        connection.execute("ALTER TABLE expense_allocations RENAME TO expense_allocations_before_net")
        connection.execute("""
            CREATE TABLE expense_allocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL REFERENCES expense_documents(id) ON DELETE CASCADE,
                object_id INTEGER REFERENCES meta_objects(id) ON DELETE RESTRICT,
                allocated_gross TEXT,
                allocated_net TEXT,
                allocated_vat TEXT,
                allocation_note TEXT NOT NULL DEFAULT '',
                destination TEXT NOT NULL DEFAULT 'object',
                expense_category TEXT NOT NULL DEFAULT '',
                expense_category_source TEXT NOT NULL DEFAULT 'unclassified',
                expense_category_evidence TEXT NOT NULL DEFAULT ''
            )
        """)
        connection.execute("""
            INSERT INTO expense_allocations (
                id, document_id, object_id, allocated_gross, allocated_net, allocated_vat,
                allocation_note, destination
            ) SELECT id, document_id, object_id, allocated_gross, allocated_net, allocated_vat,
                     allocation_note, CASE WHEN object_id IS NULL THEN 'company' ELSE 'object' END
              FROM expense_allocations_before_net
        """)
        connection.execute("DROP TABLE expense_allocations_before_net")
        connection.execute("CREATE INDEX idx_expense_allocations_object ON expense_allocations(object_id)")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError("Нарушены внешние ключи после миграции распределений.")
        connection.commit()
        return ensure_expense_allocation_category_schema(connection)
    except Exception:
        connection.rollback()
        raise


def ensure_expense_allocation_category_schema(connection):
    if not invoice_net_schema_ready(connection):
        return False
    if connection.in_transaction:
        raise ValueError("Добавление категорий требует отдельной транзакции.")
    try:
        connection.execute("BEGIN IMMEDIATE")
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(expense_allocations)")
        }
        for name, definition in (
            ("expense_category_source", "TEXT NOT NULL DEFAULT 'unclassified'"),
            ("expense_category_evidence", "TEXT NOT NULL DEFAULT ''"),
            ("company_article", "TEXT NOT NULL DEFAULT ''"),
            ("company_article_evidence", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in columns:
                connection.execute(
                    f"ALTER TABLE expense_allocations ADD COLUMN {name} {definition}"
                )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS expense_allocation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL REFERENCES expense_documents(id) ON DELETE CASCADE,
                changed_at TEXT NOT NULL,
                old_allocations_json TEXT NOT NULL,
                new_allocations_json TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_expense_allocation_history_document
            ON expense_allocation_history(document_id, id)
        """)
        connection.commit()
        return True
    except Exception:
        connection.rollback()
        raise


def net_invoice_issues(fields, allocations):
    issues = due_date_issues(fields)
    non_invoice_type = fields.get("non_invoice_document_type") or non_invoice_document_type(
        str(fields.get("raw_text") or fields.get("recognized_text") or "")
    )
    if non_invoice_type == "order_confirmation":
        issues.append("Подтверждение заказа нельзя подтверждать как расход; загрузите фактуру или чек.")
    elif non_invoice_type == "tax_decision":
        issues.append("Решение о транспортном налоге нельзя подтверждать как фактуру.")
    context = invoice_context(str(fields.get("raw_text") or fields.get("recognized_text") or ""))
    context["prepaid"] = context["prepaid"] or fields.get("prepaid") is True
    context["reverse_charge"] = context["reverse_charge"] or fields.get("reverse_charge") is True
    if context["prepaid"]:
        issues.append("Предоплаченный чек или остаток после оплаты: подтверждение этого сценария пока не поддерживается; сохраните черновик. Итог документа и остаток к оплате не взаимозаменяемы.")
    if context["reverse_charge"] and fields.get("tax_reviewed") is not True:
        issues.append("Обратное начисление НДС: сверьте налоговый режим с оригиналом и отметьте проверку; неизвестный НДС не вычисляется.")
    values = {key: parse_invoice_money(fields.get(key)) for key in
              ("net_amount", "vat_amount", "rounding_amount", "amount_due")}
    if fields.get("rounding_amount") in (None, ""):
        values["rounding_amount"] = Decimal(0)
    for key, label in (("net_amount", "сумму без НДС"), ("vat_amount", "НДС фактуры"),
                       ("rounding_amount", "округление"), ("amount_due", "сумму к оплате")):
        if values[key] is None:
            issues.append(f"Укажите {label}.")
    if all(value is not None for value in values.values()) and not context["prepaid"]:
        if values["net_amount"] + values["vat_amount"] + values["rounding_amount"] != values["amount_due"]:
            issues.append("Сумма без НДС + НДС + округление не равна сумме к оплате.")
    allocated = Decimal(0)
    for index, row in enumerate(allocations, 1):
        amount = parse_invoice_money(row.get("net_amount"))
        if amount is None:
            issues.append(f"Строка {index}: укажите сумму без НДС.")
        else:
            allocated += amount
            total = values["net_amount"]
            if total is not None and amount and total and (amount > 0) != (total > 0):
                issues.append(f"Строка {index}: знак суммы не соответствует фактуре.")
        destination = row.get("destination") or (
            "object" if row.get("object_id") is not None else "company")
        if destination not in {"object", "company"} or destination == "object" and row.get("object_id") is None:
            issues.append(f"Строка {index}: выберите назначение расходов.")
        if row.get("ambiguous"):
            issues.append(f"Строка {index}: сверьте неоднозначный итог заказа с оригиналом.")
    if values["net_amount"] is not None and allocated != values["net_amount"]:
        issues.append("Распределено без НДС не совпадает с суммой без НДС фактуры.")
    part_vat = [parse_invoice_money(row.get("vat_amount")) for row in allocations]
    if allocations and values["vat_amount"] is not None and all(value is not None for value in part_vat):
        if sum(part_vat, Decimal(0)) != values["vat_amount"]:
            issues.append("НДС распределённых частей не совпадает с НДС фактуры.")
    return issues


def _invoice_order_events(rows):
    lines, sources = invoice_order_lines(rows)
    events = []
    for line, source in zip(lines, sources):
        match = re.match(r"^(?:Sälj\s*\.\s*ordnr\s*\.?|Order\s*(?:nr\.?|no\.?|number|#)|Ordernummer):\s*(\S+)",
                         line, re.IGNORECASE)
        if match:
            events.append((source["box"][1], match.group(1)))
        elif re.match(r"Summa\s+order", line, re.IGNORECASE):
            events.append((source["box"][1], None))
    return sorted(events, key=lambda event: event[0])


def _add_invoice_vat_item(bucket, page, item, description, net, rate, *, product="", quantity=""):
    vat = (net * rate / Decimal(100)).quantize(CENT, rounding=ROUND_HALF_UP)
    bucket["net"] += net
    bucket["vat"] += vat
    bucket["items"].append({
        "page": page.get("page", 1), "item": item, "description": description,
        "net_amount": decimal_text(net), "vat_rate": decimal_text(rate),
        "vat_amount": decimal_text(vat),
        **({"product": product} if product else {}),
        **({"quantity": quantity} if quantity else {}),
    })


def _legacy_beijer_vat_items(page_rows, totals, invoice_net, invoice_vat):
    summaries = [summary for _, rows in page_rows if (summary := _legacy_beijer_totals(rows))]
    totals_and_rates = {(summary["net_amount"][0], summary["vat_amount"][0], summary["vat_rate"][0])
                        for summary in summaries}
    if len(totals_and_rates) != 1:
        raise ValueError("В итогах Beijer не подтверждена единая ставка НДС для накладных.")
    net_total, vat_total, rate = totals_and_rates.pop()
    if (net_total, vat_total) != (parse_invoice_money(invoice_net), parse_invoice_money(invoice_vat)):
        raise ValueError("Итог НДС накладных Beijer не совпадает с суммой фактуры.")
    order = article = None
    description = []
    for page, rows in page_rows:
        events = iter(_invoice_order_events(rows))
        event = next(events, None)
        amount_left = None
        for row in rows:
            while event and event[0] <= min(cell["y0"] for cell in row) + 2:
                order = event[1]
                article = None
                event = next(events, None)
            if tuple(cell["text"].strip().casefold() for cell in row) == (
                "art.nr / benämning", "antal", "enhet", "á-pris", "belopp",
            ):
                amount_left = (row[-2]["x1"] + row[-1]["x0"]) / 2
                quantity_left = row[1]["x0"]
                continue
            if amount_left is None or order is None:
                continue
            heading = re.fullmatch(r"[A-Z]\s+\d+\s+(\d{5,14})",
                                   " ".join(cell["text"] for cell in row), re.IGNORECASE)
            if heading:
                article = heading[1]
                description = []
                continue
            if not article:
                continue
            amounts = [value for cell in row if cell["x0"] >= amount_left
                       if (value := parse_invoice_money(cell["text"])) is not None]
            description.extend(cell["text"] for cell in row if cell["x1"] < quantity_left)
            if len(amounts) > 1 or order not in totals:
                raise ValueError("Накладная Beijer содержит неоднозначную сумму позиции.")
            if amounts:
                _add_invoice_vat_item(totals[order], page, article, " ".join(description), amounts[0], rate)
                article = None


def allocation_vat_from_items(pages, orders, invoice_net, invoice_vat, *, report_details=False):
    expected = {str(row.get("order_id") or ""): row for row in orders}
    if not orders or "" in expected or len(expected) != len(orders):
        raise ValueError("Для расчёта НДС нужны однозначные номера исходных заказов.")
    totals = {key: {"net": Decimal(0), "vat": Decimal(0), "items": []} for key in expected}
    page_rows = [(page, invoice_layout_rows(page.get("elements") or [])) for page in pages]
    legacy_pages = [rows for _, rows in page_rows if _legacy_beijer_number(rows)]
    if legacy_pages:
        if len(legacy_pages) != len(page_rows) or len({page.get("attachment_index", 0) for page in pages}) != 1:
            raise ValueError("Для разбивки НДС накладных Beijer нужен один оригинал фактуры.")
        _legacy_beijer_vat_items(page_rows, totals, invoice_net, invoice_vat)
    else:
        _accumulate_invoice_vat_items(page_rows, totals, report_details=report_details)
    for identifier, row in expected.items():
        if not totals[identifier]["items"] or totals[identifier]["net"] != parse_invoice_money(row.get("net_amount")):
            raise ValueError("Позиции не сходятся с net исходного заказа; требуется проверка НДС частей.")
    if (sum((row["net"] for row in totals.values()), Decimal(0)) != parse_invoice_money(invoice_net)
            or sum((row["vat"] for row in totals.values()), Decimal(0)) != parse_invoice_money(invoice_vat)):
        raise ValueError("Построчный НДС или net не совпадает с итогом фактуры; автоматическое распределение отклонено.")
    return [{**row, "vat_amount": decimal_text(totals[str(row["order_id"])]["vat"]),
             "gross_amount": decimal_text(totals[str(row["order_id"])]["net"] + totals[str(row["order_id"])]["vat"]),
             "vat_items": totals[str(row["order_id"])]["items"]} for row in orders]


def _accumulate_invoice_vat_items(page_rows, totals, *, report_details=False):
    current_order = None
    for page, rows in page_rows:
        events = _invoice_order_events(rows)
        event_index = 0
        columns = None
        description_only = None
        for row in rows:
            top = min(cell["y0"] for cell in row)
            while event_index < len(events) and events[event_index][0] <= top + 2:
                current_order = events[event_index][1]
                event_index += 1
            vat_headers = [index for index, cell in enumerate(row)
                           if re.fullmatch(r"(?:Moms|VAT)\s*%", cell["text"], re.IGNORECASE)]
            sum_headers = [index for index, cell in enumerate(row)
                           if re.fullmatch(r"Summa|Amount|Belopp", cell["text"], re.IGNORECASE)]
            if vat_headers and sum_headers and len(row) > 2:
                vat_column, sum_column = vat_headers[0], sum_headers[-1]

                def bounds(index):
                    left = (row[index - 1]["x0"] + row[index]["x0"]) / 2 if index else row[index]["x0"] - 20
                    right = (row[index]["x0"] + row[index + 1]["x0"]) / 2 if index + 1 < len(row) else float("inf")
                    return left, right

                columns = (bounds(0), bounds(vat_column), bounds(sum_column))
                headings = {cell["text"].strip().casefold(): cell["x0"] for cell in row}
                description_only = ((headings["beskrivning"] - 4, headings["antal"])
                                    if "beskrivning" in headings and "antal" in headings else None)
                continue
            if columns is None or current_order is None:
                continue
            item_cells = [cell for cell in row if columns[0][0] <= cell["x0"] < columns[0][1]
                          and re.fullmatch(r"\d+", cell["text"])]
            if not item_cells:
                continue
            rates = [cell for cell in row if columns[1][0] <= cell["x0"] < columns[1][1]]
            amounts = [cell for cell in row if columns[2][0] <= cell["x0"] < columns[2][1]]
            if not rates and not amounts and description_only and len(row) > 1 and all(
                    cell is item_cells[0] or description_only[0] <= cell["x0"] < cell["x1"] <= description_only[1]
                    for cell in row):
                continue
            if current_order not in totals or len(rates) != 1 or len(amounts) != 1:
                raise ValueError("Не все позиции имеют однозначный заказ, ставку и сумму; НДС частей не вычислен.")
            rate = parse_invoice_money(re.sub(r"\s*%$", "", rates[0]["text"]))
            net = parse_invoice_money(amounts[0]["text"])
            if rate is None or not Decimal(0) <= rate <= Decimal(100) or net is None:
                raise ValueError("Не удалось достоверно прочитать ставку или net позиции.")
            description = " ".join(cell["text"] for cell in row
                                   if columns[0][1] <= cell["x0"] < columns[1][0])
            product = quantity = ""
            if report_details and description_only:
                product = " ".join(cell["text"] for cell in row
                                   if description_only[0] <= cell["x0"] and cell["x1"] <= description_only[1])
                if "enhet" in headings:
                    counts = [cell["text"] for cell in row
                              if headings["antal"] - 4 <= cell["x0"] < headings["enhet"] - 4
                              and re.fullmatch(r"-?\d+(?:[.,]\d+)?", cell["text"])]
                    units = [cell["text"] for cell in row if abs(cell["x0"] - headings["enhet"]) <= 8
                             and re.fullmatch(r"[a-zA-ZåäöÅÄÖ²³]{1,6}", cell["text"])]
                    if len(counts) == len(units) == 1:
                        quantity = counts[0] + " " + units[0]
            _add_invoice_vat_item(totals[current_order], page, item_cells[0]["text"], description, net, rate,
                                  product=product, quantity=quantity)


def normalize_net_allocations(allocations, *, keep_company_shares=False):
    grouped = {}
    for index, row in enumerate(allocations):
        destination = row.get("destination") or (
            "object" if row.get("object_id") is not None else "company")
        object_id = row.get("object_id") if destination == "object" else None
        category, category_source = confirmed_expense_category(
            row.get("expense_category"), row.get("expense_category_source"),
        )
        key = (destination, object_id, category, index if keep_company_shares and destination == "company" else None)
        net = parse_invoice_money(row.get("net_amount"))
        vat = parse_invoice_money(row.get("vat_amount"))
        if key not in grouped:
            grouped[key] = {"object_id": object_id, "destination": destination, "expense_category": category,
                            "expense_category_source": category_source,
                            "expense_category_evidence": "",
                            "net_amount": Decimal(0), "vat_amount": Decimal(0), "note": "",
                            "net_known": True, "vat_known": True}
        item = grouped[key]
        item["net_known"] &= net is not None
        item["vat_known"] &= vat is not None
        item["net_amount"] += net or Decimal(0)
        item["vat_amount"] += vat or Decimal(0)
        evidence = str(row.get("expense_category_evidence") or "").strip()[:500]
        if evidence and evidence not in item["expense_category_evidence"]:
            item["expense_category_evidence"] = (
                item["expense_category_evidence"] + ("; " if item["expense_category_evidence"] else "")
                + evidence
            )[:500]
        note = str(row.get("note") or "").strip()
        marker = str(row.get("original_marker") or row.get("project_code") or row.get("order_id") or "")
        details = "; ".join(value for value in (note, marker) if value)
        if details and details not in item["note"]:
            item["note"] = (item["note"] + "; " + details).strip("; ")[:500]
    result = []
    for item in grouped.values():
        net = item.pop("net_amount") if item.pop("net_known") else None
        vat = item.pop("vat_amount") if item.pop("vat_known") else None
        result.append({**item, "net_amount": decimal_text(net), "vat_amount": decimal_text(vat),
                       "gross_amount": decimal_text(net + vat) if net is not None and vat is not None else None})
    return result


def find_document_duplicates(
    conn: sqlite3.Connection,
    fields: dict[str, Any],
    file_sha256: str | None = None,
    exclude_document_id: int | None = None,
) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    clauses = []
    params: list[Any] = []
    if file_sha256:
        clauses.append("d.file_sha256 = ?")
        params.append(file_sha256)
    if fields.get("invoice_number") and fields.get("document_date") and fields.get("gross_amount"):
        clauses.append("(lower(COALESCE(s.name, d.supplier_name, '')) = lower(?) AND d.invoice_number = ? AND d.document_date = ? AND d.gross_amount = ? AND d.currency_code = ?)")
        params.extend((
            str(fields.get("supplier_name") or ""), fields["invoice_number"],
            fields["document_date"], decimal_text(fields["gross_amount"]),
            str(fields.get("currency_code") or "UNKNOWN").upper(),
        ))
    if not clauses:
        return []
    where = " OR ".join(clauses)
    query = """
        SELECT d.id, d.invoice_number, d.document_date, d.gross_amount, d.currency_code,
               COALESCE(s.name, d.supplier_name, '') AS supplier_name
        FROM supplier_documents d
        LEFT JOIN expense_suppliers s ON s.id = d.supplier_id
        WHERE (""" + where + ")"
    if exclude_document_id is not None:
        query += " AND d.id <> ?"
        params.append(int(exclude_document_id))
    query += " ORDER BY d.id"
    return [dict(row) for row in conn.execute(query, params).fetchall()]


def save_supplier_document(
    conn: sqlite3.Connection,
    storage_root: str | Path,
    fields: dict[str, Any],
    allocations: list[dict[str, Any]],
    source_path: str | Path | None = None,
    verification_status: str = "draft",
    allow_duplicate: bool = False,
) -> int:
    if verification_status not in VALID_REVIEW_STATUSES:
        raise ValueError("Недопустимый статус проверки документа.")
    document_type = str(fields.get("document_type") or "invoice")
    if document_type not in VALID_DOCUMENT_TYPES:
        raise ValueError("Недопустимый тип документа.")
    if verification_status == "confirmed":
        missing = [
            label for key, label in (
                ("supplier_name", "поставщик"), ("document_date", "дата документа"),
                ("currency_code", "валюта"), ("net_amount", "сумма без НДС"),
                ("vat_amount", "НДС (укажите сумму, в том числе 0)"),
                ("gross_amount", "итоговая сумма"),
            ) if fields.get(key) in (None, "", "UNKNOWN")
        ]
        if missing:
            raise ValueError("Для подтверждения заполните: " + ", ".join(missing) + ".")
        if fields.get("currency_code") == "UNKNOWN":
            raise ValueError("Для подтверждения выберите валюту вручную.")
        net = parse_decimal(fields["net_amount"])
        vat = parse_decimal(fields["vat_amount"])
        gross = parse_decimal(fields["gross_amount"])
        if net is None or vat is None or gross is None:
            raise ValueError("Суммы должны быть корректными десятичными значениями.")
        if abs(net + vat - gross) > Decimal("0.02"):
            raise ValueError("Нетто + НДС не сходятся с итоговой суммой; исправьте документ перед подтверждением.")
        if allocations:
            valid, message = validate_allocations(gross, allocations)
            if not valid:
                raise ValueError(message)

    file_hash = sha256_file(source_path) if source_path else None
    duplicates = find_document_duplicates(conn, fields, file_hash)
    if duplicates and not allow_duplicate:
        raise DuplicateDocumentError(duplicates)

    timestamp = datetime.now(timezone.utc).isoformat()
    supplier_id = None
    supplier_name = str(fields.get("supplier_name") or "").strip()
    supplier_org = str(fields.get("supplier_org_number") or "").strip() or None
    supplier_vat = str(fields.get("supplier_vat_number") or "").strip() or None
    object_ids = [int(item["object_id"]) for item in allocations if item.get("object_id") is not None]
    object_names: list[str] = []
    if object_ids:
        placeholders = ",".join("?" for _ in object_ids)
        object_names = [row[0] for row in conn.execute(
            f"SELECT name FROM objects WHERE id IN ({placeholders}) ORDER BY name", object_ids
        ).fetchall()]

    destination: Path | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not allow_duplicate:
            concurrent_duplicates = find_document_duplicates(conn, fields, file_hash)
            if concurrent_duplicates:
                raise DuplicateDocumentError(concurrent_duplicates)
        if supplier_name:
            row = conn.execute(
                "SELECT id FROM expense_suppliers WHERE name = ? COLLATE NOCASE AND COALESCE(org_number, '') = COALESCE(?, '') ORDER BY id LIMIT 1",
                (supplier_name, supplier_org),
            ).fetchone()
            if row:
                supplier_id = int(row[0])
                conn.execute(
                    "UPDATE expense_suppliers SET vat_number = COALESCE(?, vat_number) WHERE id = ?",
                    (supplier_vat, supplier_id),
                )
            else:
                cursor = conn.execute(
                    "INSERT INTO expense_suppliers (name, org_number, vat_number, created_at) VALUES (?, ?, ?, ?)",
                    (supplier_name, supplier_org, supplier_vat, timestamp),
                )
                supplier_id = int(cursor.lastrowid)

        cursor = conn.execute("""
            INSERT INTO supplier_documents (
                expense_id, supplier_id, supplier_name, supplier_org_number, supplier_vat_number,
                original_name, file_sha256, document_type, invoice_number, payment_reference,
                document_date, due_date, currency_code, net_amount, vat_amount, gross_amount,
                amount_due, expense_category, document_comment, is_reverse_charge, verification_status,
                payment_status, recognized_text, review_reasons, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            fields.get("expense_id"), supplier_id, supplier_name or None, supplier_org, supplier_vat,
            Path(source_path).name if source_path else None, file_hash, document_type,
            fields.get("invoice_number"), fields.get("payment_reference"),
            fields.get("document_date"), fields.get("due_date"),
            str(fields.get("currency_code") or "UNKNOWN").upper(),
            decimal_text(fields.get("net_amount")), decimal_text(fields.get("vat_amount")),
            decimal_text(fields.get("gross_amount")), decimal_text(fields.get("amount_due")),
            str(fields.get("expense_category") or "Прочее"), str(fields.get("document_comment") or ""),
            int(bool(fields.get("reverse_charge"))),
            verification_status, str(fields.get("payment_status") or "unknown"),
            str(fields.get("raw_text") or ""), "\n".join(fields.get("review_reasons") or []),
            timestamp, timestamp,
        ))
        document_id = int(cursor.lastrowid)
        for vat_line in fields.get("vat_lines") or []:
            conn.execute(
                "INSERT INTO supplier_document_vat_lines (document_id, vat_rate, taxable_base, vat_amount, note) VALUES (?, ?, ?, ?, ?)",
                (document_id, str(vat_line.get("rate") or ""), decimal_text(vat_line.get("taxable_base")), decimal_text(vat_line.get("amount")) or "0.00", str(vat_line.get("note") or "")),
            )
        for allocation in allocations:
            conn.execute(
                "INSERT INTO supplier_document_allocations (document_id, object_id, allocated_net, allocated_vat, allocated_gross, allocation_note) VALUES (?, ?, ?, ?, ?, ?)",
                (document_id, allocation.get("object_id"), decimal_text(allocation.get("net_amount")), decimal_text(allocation.get("vat_amount")), decimal_text(allocation.get("gross_amount")) or "0.00", str(allocation.get("note") or "")),
            )
        if source_path:
            destination, verified_hash = store_original_file(source_path, storage_root, document_id, object_names)
            conn.execute(
                "UPDATE supplier_documents SET stored_path = ?, file_sha256 = ?, updated_at = ? WHERE id = ?",
                (str(destination), verified_hash, datetime.now(timezone.utc).isoformat(), document_id),
            )
        conn.commit()
        return document_id


    except Exception:
        if conn.in_transaction:
            conn.rollback()
        if destination:
            destination.unlink(missing_ok=True)
        raise


def record_document_payment(
    conn: sqlite3.Connection,
    document_id: int,
    paid_at: str,
    amount: Decimal | str,
    reference: str = "",
) -> str:
    payment_amount = parse_decimal(amount)
    if payment_amount is None or payment_amount <= 0:
        raise ValueError("Сумма оплаты должна быть больше нуля.")
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN IMMEDIATE")
    try:
        document = conn.execute(
            "SELECT currency_code, amount_due, gross_amount FROM supplier_documents WHERE id = ?",
            (int(document_id),),
        ).fetchone()
        if document is None:
            raise ValueError("Документ не найден.")
        paid_before = sum((parse_decimal(row[0]) or Decimal(0) for row in conn.execute(
            "SELECT amount FROM supplier_document_payments WHERE document_id = ?", (int(document_id),)
        )), Decimal(0))
        due = parse_decimal(document["amount_due"]) or parse_decimal(document["gross_amount"])
        paid_total = paid_before + payment_amount
        if due is not None and paid_total - due > Decimal("0.02"):
            raise ValueError("Сумма платежей превысит сумму документа.")
        timestamp = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO supplier_document_payments (document_id, paid_at, amount, currency_code, reference, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (int(document_id), paid_at, decimal_text(payment_amount), document["currency_code"], reference.strip(), timestamp),
        )
        if due is None:
            status = "partially_paid"
        elif paid_total >= due - Decimal("0.02"):
            status = "paid"
        else:
            status = "partially_paid"
        conn.execute(
            "UPDATE supplier_documents SET payment_status = ?, updated_at = ? WHERE id = ?",
            (status, timestamp, int(document_id)),
        )
        conn.commit()
        return status
    except Exception:
        conn.rollback()
        raise


def _normalize_match(value: str | None) -> str:
    value = unicodedata.normalize("NFKD", value or "").casefold()
    value = "".join(char for char in value if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "", value)


def normalize_object_marking(value: str | None) -> str:
    value = unicodedata.normalize("NFKD", value or "").casefold()
    value = "".join(char for char in value if not unicodedata.combining(char))
    normalized = re.sub(r"[^a-z0-9]+", "", value)
    return normalized[1:] if normalized.startswith("p") and normalized[1:].isdigit() else normalized


def is_service_category(item: dict[str, Any]) -> bool:
    if item.get("service_type"):
        return True
    name = str(item.get("name") or "")
    marking = str(item.get("markning") or "")
    return (name, marking) in {
        ("Arbetstidsförkortning", "p1000"), ("Sjuk", "p1001"),
        ("Semestertimmar", "p1002"),
    } or marking == "p1004"


def object_marking_matches(value: str | None, marking: str | None) -> bool:
    if not re.fullmatch(r"\s*[A-Za-z]*\s*\d(?:[A-Za-z0-9 -]*[A-Za-z0-9])?\s*", str(value or "")):
        return False
    normalized = normalize_object_marking(marking)
    if not normalized:
        return False
    alternatives = {normalized}
    if normalized.startswith("p") and normalized[1:].isdigit():
        alternatives.add(normalized[1:])
    elif normalized.isdigit():
        alternatives.add("p" + normalized)
    for candidate in alternatives:
        parts = [re.escape(character) for character in candidate]
        pattern = r"[ -]*".join(parts)
        if candidate.isdigit():
            pattern = rf"(?:p[ -]*)?{pattern}"
        if re.search(rf"(?<!\w){pattern}(?!\w)", str(value or ""), re.IGNORECASE):
            return True
    return False


_OBJECT_CONTEXT_PATTERN = re.compile(
    r"^\s*(?P<label>Märkn(?:ing)?|Markning|Märke/Ordnr\.?|Rekvisitionsnr\.?|"
    r"Projekt(?:namn|\s*(?:nr\.?|nummer|kod|code))?|Proj\s*\.?\s*nr\.?|"
    r"Arbetsplats|"
    r"Project(?:\s*(?:reference|nr\.?|number|code))?|Er\s+referens|Your\s+reference|Kundreferens|"
    r"Referens|Reference(?:\s*(?:nr\.?|no\.?))?|"
    r"Order(?:\s*(?:nr\.?|no\.?|number|id|#))?|Ordernummer|Beställningsnr|Purchase\s+order)"
    r"(?:\s*[:#]\s*|\s+)(?P<value>.*?)\s*$",
    re.IGNORECASE,
)
_REVERSED_PROJECT_CONTEXT_PATTERN = re.compile(
    r"^\s*(?P<value>.+?)\s*(?P<label>Märkn(?:ing)?|Markning|Märke/Ordnr\.?|Projektnamn|"
    r"Rekvisitionsnr\.?|Projekt\s*(?:nr\.?|nummer|kod|code)|Proj\s*\.?\s*nr\.?|"
    r"Project\s*(?:reference|nr\.?|number|code))\s*[:#]?\s*$",
    re.IGNORECASE,
)
_OBJECT_MARKER_CONTEXT_LABELS = {
    "markn", "markning", "markeordnr", "projektnamn", "rekvisitionsnr", "arbetsplats",
    "projektnr", "projektnummer", "projektkod", "projektcode", "projnr",
    "projectreference", "projectnr", "projectnumber", "projectcode",
}
_OBJECT_MARKER_VALUE_PATTERN = re.compile(
    r"\s*[A-Za-z]*\s*\d(?:[A-Za-z0-9 -]*[A-Za-z0-9])?\s*"
)


def _document_contexts(document_text: str | Sequence[str]) -> list[dict[str, Any]]:
    pages = (
        [(None, document_text)]
        if isinstance(document_text, str)
        else list(enumerate(document_text, start=1))
    )
    contexts = []
    for page, page_text in pages:
        for line in page_text.splitlines():
            match = _OBJECT_CONTEXT_PATTERN.match(line)
            if not match:
                match = _REVERSED_PROJECT_CONTEXT_PATTERN.match(line)
                if match:
                    contexts.append({
                        "label": match.group("label"),
                        "value": match.group("value").strip(),
                        "page": page,
                    })
                continue
            contexts.append({
                "label": match.group("label"),
                "value": match.group("value").strip(),
                "page": page,
            })
    return contexts


def pages_with_insufficient_text(page_texts: Sequence[str]) -> list[int]:
    return [
        page_number for page_number, text in enumerate(page_texts, 1)
        if sum(character.isalnum() for character in text) < 12 or len(text.split()) < 3
    ]


def object_marker_evidence(document_text: str | Sequence[str]) -> list[dict[str, Any]]:
    evidence = []
    seen = set()
    for context in _document_contexts(document_text):
        if _normalize_match(context["label"]) not in _OBJECT_MARKER_CONTEXT_LABELS:
            continue
        value = context["value"]
        if not _OBJECT_MARKER_VALUE_PATTERN.fullmatch(value):
            continue
        normalized = normalize_object_marking(value)
        if not normalized:
            continue
        key = normalized, _normalize_match(context["label"]), context["page"]
        if key in seen:
            continue
        seen.add(key)
        evidence.append({
            "label": context["label"],
            "value": value,
            "normalized": normalized,
            "page": context["page"],
        })
    return evidence


def match_objects(
    document_text: str | Sequence[str],
    objects: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    contexts = _document_contexts(document_text)
    matches = []
    for item in objects:
        if is_service_category(item):
            continue
        candidates = []
        marking = str(item.get("markning") or "").strip()
        if marking and marking not in {"*", "**", "***", "****"}:
            evidence = [
                context for context in contexts
                if object_marking_matches(context["value"], marking)
            ]
            if evidence:
                reasons = []
                for context in evidence:
                    page = f", стр. {context['page']}" if context["page"] is not None else ""
                    reason = (
                        f"Найдена маркировка {marking} в поле {context['label']}: "
                        f"{context['value']}{page}"
                    )
                    if reason not in reasons:
                        reasons.append(reason)
                candidates.append((100, "; ".join(reasons), evidence))
        for alias in item.get("aliases", []):
            alias_text = str(alias.get("alias") if isinstance(alias, dict) else alias)
            normalized_alias = _normalize_match(alias_text)
            if len(normalized_alias) >= 4:
                evidence = [
                    context for context in contexts
                    if normalized_alias in _normalize_match(context["value"])
                ]
                if evidence:
                    reasons = []
                    for context in evidence:
                        page = f", поле {context['label']}, стр. {context['page']}" if context["page"] is not None else ""
                        reason = f"Найдена ссылка на объект: {alias_text}{page}"
                        if reason not in reasons:
                            reasons.append(reason)
                    candidates.append((90, "; ".join(reasons), evidence))
        name = str(item.get("name") or "").strip()
        normalized_name = _normalize_match(name)
        if len(normalized_name) >= 6:
            evidence = [
                context for context in contexts
                if normalized_name in _normalize_match(context["value"])
            ]
            if evidence:
                reasons = []
                for context in evidence:
                    page = f", поле {context['label']}, стр. {context['page']}" if context["page"] is not None else ""
                    reason = f"Название объекта указано в ссылке: {name}{page}"
                    if reason not in reasons:
                        reasons.append(reason)
                candidates.append((80, "; ".join(reasons), evidence))
        if candidates:
            best = max(candidates, key=lambda result: result[0])
            matches.append({
                "object_id": item["id"], "name": name, "markning": marking,
                "company": str(item.get("company") or ""),
                "is_active": item.get("is_active", 1),
                "reason": best[1], "score": best[0], "evidence": best[2],
            })
    return sorted(matches, key=lambda item: (-item["score"], item["name"].casefold()))


def validate_allocations(
    total_gross: Decimal | str,
    allocations: list[dict[str, Any]],
    allow_partial: bool = False,
) -> tuple[bool, str]:
    total = parse_decimal(total_gross)
    if total is None:
        return False, "Сначала укажите общую сумму документа."
    if not allocations and not allow_partial:
        return True, "Документ сохранится без объекта и может быть распределён позже."
    total = total.quantize(CENT, rounding=ROUND_HALF_UP)
    allocated = Decimal(0)
    for item in allocations:
        amount = parse_decimal(item.get("gross_amount"))
        if amount is None:
            return False, "У каждой строки распределения должна быть сумма."
        amount = amount.quantize(CENT, rounding=ROUND_HALF_UP)
        if amount and (total == 0 or (amount > 0) != (total > 0)):
            return False, "Сумма распределения должна иметь тот же знак, что и сумма документа."
        allocated += amount
    allocated = allocated.quantize(CENT, rounding=ROUND_HALF_UP)
    if abs(allocated) > abs(total):
        return False, f"Распределено {decimal_text(allocated)}, что больше суммы документа {decimal_text(total)}."
    remaining = (total - allocated).quantize(CENT, rounding=ROUND_HALF_UP)
    if not allow_partial and remaining:
        return False, f"Сумма распределения {decimal_text(allocated)} не совпадает с документом {decimal_text(total)}."
    if remaining:
        return True, f"Не распределено: {decimal_text(remaining)}."
    return True, "Документ распределён полностью."


def allocation_breakdown(
    total_gross: Decimal | str,
    total_net: Decimal | str | None,
    total_vat: Decimal | str | None,
    allocations: list[dict[str, Any]],
) -> dict[str, Any]:
    valid, message = validate_allocations(total_gross, allocations, allow_partial=True)
    if not valid:
        raise ValueError(message)

    gross = (parse_decimal(total_gross) or Decimal(0)).quantize(CENT, rounding=ROUND_HALF_UP)
    net = parse_decimal(total_net)
    vat = parse_decimal(total_vat)
    net = net.quantize(CENT, rounding=ROUND_HALF_UP) if net is not None else None
    vat = vat.quantize(CENT, rounding=ROUND_HALF_UP) if vat is not None else None
    gross_rows = [
        (parse_decimal(item.get("gross_amount")) or Decimal(0)).quantize(CENT, rounding=ROUND_HALF_UP)
        for item in allocations
    ]
    assigned_gross = sum(gross_rows, Decimal(0))
    fully_allocated = assigned_gross == gross
    assigned_net = Decimal(0)
    assigned_vat = Decimal(0)
    rows = []

    for index, (allocation, row_gross) in enumerate(zip(allocations, gross_rows)):
        is_last = index == len(gross_rows) - 1
        if net is None:
            row_net = None
        elif fully_allocated and is_last:
            row_net = net - assigned_net
        elif gross:
            row_net = (net * abs(row_gross / gross)).quantize(CENT, rounding=ROUND_HALF_UP)
            remaining_net = net - assigned_net
            row_net = min(max(row_net, Decimal(0)), max(remaining_net, Decimal(0))) if net >= 0 else max(min(row_net, Decimal(0)), min(remaining_net, Decimal(0)))
        else:
            row_net = Decimal(0)
        if vat is None:
            row_vat = None
        elif fully_allocated and is_last:
            row_vat = vat - assigned_vat
        elif net is not None and net + vat == gross and row_net is not None:
            row_vat = row_gross - row_net
        elif gross:
            row_vat = (vat * abs(row_gross / gross)).quantize(CENT, rounding=ROUND_HALF_UP)
            remaining_vat = vat - assigned_vat
            row_vat = min(max(row_vat, Decimal(0)), max(remaining_vat, Decimal(0))) if vat >= 0 else max(min(row_vat, Decimal(0)), min(remaining_vat, Decimal(0)))
        else:
            row_vat = Decimal(0)

        rows.append({
            **allocation,
            "gross_amount": row_gross,
            "net_amount": row_net,
            "vat_amount": row_vat,
        })
        if row_net is not None:
            assigned_net += row_net
        if row_vat is not None:
            assigned_vat += row_vat

    return {
        "allocations": rows,
        "allocated_gross": assigned_gross,
        "unallocated_gross": gross - assigned_gross,
        "allocated_net": assigned_net if net is not None else None,
        "unallocated_net": net - assigned_net if net is not None else None,
        "allocated_vat": assigned_vat if vat is not None else None,
        "unallocated_vat": vat - assigned_vat if vat is not None else None,
        "fully_allocated": fully_allocated,
    }


def is_material_expense_category(category: str | None) -> bool:
    normalized = unicodedata.normalize("NFKD", category or "").casefold()
    tokens = re.findall(r"[^\W_]+", normalized, flags=re.UNICODE)
    return any(token.startswith(("material", "материал")) for token in tokens)


def get_object_expense_summary(
    conn: sqlite3.Connection,
    object_id: int,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    conn.row_factory = sqlite3.Row
    documents = conn.execute("""
        SELECT DISTINCT d.*
        FROM supplier_documents d
        JOIN supplier_document_allocations a ON a.document_id = d.id
        WHERE a.object_id = ?
        ORDER BY d.document_date, d.id
    """, (int(object_id),)).fetchall()

    def empty_totals() -> dict[str, Any]:
        return {
            "net": Decimal(0), "vat": Decimal(0), "gross": Decimal(0),
            "paid": Decimal(0), "remaining": Decimal(0),
            "materials_gross": Decimal(0), "other_gross": Decimal(0),
            "documents": set(), "unknown_payment_documents": set(),
        }

    lifetime: dict[str, dict[str, Any]] = {}
    period: dict[str, dict[str, Any]] = {}
    draft_lifetime: set[int] = set()
    review_lifetime: set[int] = set()
    draft_period: set[int] = set()
    review_period: set[int] = set()

    for document in documents:
        document_id = int(document["id"])
        document_date = str(document["document_date"] or "")
        in_period = bool(
            date_from and date_to and document_date
            and date_from <= document_date <= date_to
        )
        review_status = str(document["verification_status"])
        if review_status == "draft":
            draft_lifetime.add(document_id)
            if in_period:
                draft_period.add(document_id)
        elif review_status == "requires_review":
            review_lifetime.add(document_id)
            if in_period:
                review_period.add(document_id)
        if review_status != "confirmed":
            continue

        allocations = conn.execute("""
            SELECT id, object_id, allocated_net, allocated_vat, allocated_gross
            FROM supplier_document_allocations
            WHERE document_id = ? ORDER BY id
        """, (document_id,)).fetchall()
        document_gross = parse_decimal(document["gross_amount"])
        document_net = parse_decimal(document["net_amount"])
        document_vat = parse_decimal(document["vat_amount"])
        document_due = parse_decimal(document["amount_due"]) or document_gross
        paid_total = sum((parse_decimal(row[0]) or Decimal(0) for row in conn.execute(
            "SELECT amount FROM supplier_document_payments WHERE document_id = ?", (document_id,)
        ).fetchall()), Decimal(0))
        total_allocated = sum((parse_decimal(item["allocated_gross"]) or Decimal(0) for item in allocations), Decimal(0))
        denominator = document_gross if document_gross not in (None, Decimal(0)) else total_allocated
        if denominator == 0:
            continue

        allocation_breakdown_result = allocation_breakdown(
            document_gross or total_allocated,
            document_net,
            document_vat,
            [
                {
                    "object_id": allocation["object_id"],
                    "gross_amount": allocation["allocated_gross"],
                    "net_amount": allocation["allocated_net"],
                    "vat_amount": allocation["allocated_vat"],
                }
                for allocation in allocations
            ],
        )
        shares: list[dict[str, Any]] = []
        net_assigned = vat_assigned = paid_assigned = due_assigned = Decimal(0)
        for index, allocation in enumerate(allocations):
            breakdown_share = allocation_breakdown_result["allocations"][index]
            allocated_gross = breakdown_share["gross_amount"]
            is_last = index == len(allocations) - 1
            ratio = allocated_gross / denominator
            allocated_net = parse_decimal(allocation["allocated_net"])
            if allocated_net is None:
                allocated_net = breakdown_share["net_amount"]
            allocated_vat = parse_decimal(allocation["allocated_vat"])
            if allocated_vat is None:
                allocated_vat = breakdown_share["vat_amount"]
            paid_share = (
                paid_total - paid_assigned
                if is_last and allocation_breakdown_result["fully_allocated"]
                else (paid_total * ratio).quantize(CENT, rounding=ROUND_HALF_UP)
            )
            due_share = (
                document_due - due_assigned
                if is_last and allocation_breakdown_result["fully_allocated"] and document_due is not None
                else (document_due * ratio).quantize(CENT, rounding=ROUND_HALF_UP)
                if document_due is not None else allocated_gross
            )
            shares.append({
                "object_id": int(allocation["object_id"]) if allocation["object_id"] is not None else None,
                "gross": allocated_gross, "net": allocated_net or Decimal(0),
                "vat": allocated_vat or Decimal(0), "paid": paid_share,
                "remaining": max(Decimal(0), due_share - paid_share),
            })
            net_assigned += allocated_net or Decimal(0)
            vat_assigned += allocated_vat or Decimal(0)
            paid_assigned += paid_share
            due_assigned += due_share

        for share in shares:
            if share["object_id"] != int(object_id):
                continue
            currency = str(document["currency_code"] or "UNKNOWN").upper()
            bucket = lifetime.setdefault(currency, empty_totals())
            bucket["net"] += share["net"]
            bucket["vat"] += share["vat"]
            bucket["gross"] += share["gross"]
            bucket["paid"] += share["paid"]
            bucket["remaining"] += share["remaining"]
            bucket["documents"].add(document_id)
            if str(document["payment_status"]) == "unknown":
                bucket["unknown_payment_documents"].add(document_id)
            if is_material_expense_category(document["expense_category"]):
                bucket["materials_gross"] += share["gross"]
            else:
                bucket["other_gross"] += share["gross"]
            if in_period:
                period_bucket = period.setdefault(currency, empty_totals())
                period_bucket["net"] += share["net"]
                period_bucket["vat"] += share["vat"]
                period_bucket["gross"] += share["gross"]
                period_bucket["paid"] += share["paid"]
                period_bucket["remaining"] += share["remaining"]
                if is_material_expense_category(document["expense_category"]):
                    period_bucket["materials_gross"] += share["gross"]
                else:
                    period_bucket["other_gross"] += share["gross"]
                period_bucket["documents"].add(document_id)
                if str(document["payment_status"]) == "unknown":
                    period_bucket["unknown_payment_documents"].add(document_id)

    return {
        "lifetime": lifetime,
        "period": period,
        "drafts_lifetime": len(draft_lifetime),
        "reviews_lifetime": len(review_lifetime),
        "drafts_period": len(draft_period),
        "reviews_period": len(review_period),
    }


def pdf_display_box(bounds, crop, rotation):
    left, bottom, right, top = bounds
    crop_left, crop_bottom, crop_right, crop_top = crop
    if rotation == 90:
        coordinates = (bottom - crop_bottom, left - crop_left, top - crop_bottom, right - crop_left)
    elif rotation == 180:
        coordinates = (crop_right - right, bottom - crop_bottom, crop_right - left, top - crop_bottom)
    elif rotation == 270:
        coordinates = (crop_top - top, crop_right - right, crop_top - bottom, crop_right - left)
    else:
        coordinates = (left - crop_left, crop_top - top, right - crop_left, crop_top - bottom)
    return dict(zip(("x0", "y0", "x1", "y1"), coordinates))


def pdf_page_elements(page):
    crop = page.get_cropbox()
    rotation = page.get_rotation()
    text_page = page.get_textpage()
    elements = []
    word = None
    try:
        for index in range(text_page.count_chars()):
            character = text_page.get_text_range(index, 1)
            if not character or character.isspace():
                if word:
                    elements.append(word)
                    word = None
                continue
            box = pdf_display_box(text_page.get_charbox(index), crop, rotation)
            if word and (box["y0"] > word["y1"] + 4 or box["y1"] < word["y0"] - 4
                         or box["x0"] - word["x1"] > 12):
                elements.append(word)
                word = None
            if word is None:
                word = {"text": character, **box}
            else:
                word["text"] += character
                word["y0"] = min(word["y0"], box["y0"])
                word["x1"] = max(word["x1"], box["x1"])
                word["y1"] = max(word["y1"], box["y1"])
        if word:
            elements.append(word)
    finally:
        text_page.close()
    return tuple(elements)


def ocr_page_elements(detections):
    return tuple({
        "text": str(detection[1]),
        "x0": min(point[0] for point in detection[0]),
        "y0": min(point[1] for point in detection[0]),
        "x1": max(point[0] for point in detection[0]),
        "y1": max(point[1] for point in detection[0]),
    } for detection in detections or [] if detection[0])


def _create_local_ocr():
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as error:
        raise DocumentExtractionError(f"Локальный OCR недоступен: {error.name}.") from error
    if os.getenv("RENDER") == "true":
        import cv2
        cv2.setNumThreads(1)
        # Bound the detector image and process text lines singly on the 512 MB web instance.
        return RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1, max_side_len=1400,
                        det_limit_type="max", rec_batch_num=1, cls_batch_num=1)
    return RapidOCR()


_desktop_ocr_lock = threading.Lock()
_desktop_ocr = None


def _read_desktop_image(image):
    global _desktop_ocr
    with _desktop_ocr_lock:
        if _desktop_ocr is None:
            _desktop_ocr = _create_local_ocr()
        return _desktop_ocr(image)


def _local_ocr_engine():
    if os.getenv("SMARTREPORT_EXPECTED_DATASET") and os.getenv("RENDER") != "true":
        return _read_desktop_image
    return _create_local_ocr()


def ocr_pdf_heading(path: str | Path, ocr_engine: Any = None) -> str:
    try:
        import numpy as np
        import pypdfium2 as pdfium
    except ImportError as error:
        raise DocumentExtractionError(f"Локальный OCR недоступен: {error.name}.") from error
    engine = ocr_engine or _local_ocr_engine()
    pdf = pdfium.PdfDocument(str(path))
    try:
        if not len(pdf):
            return ""
        image = pdf[0].render(scale=2).to_pil().convert("RGB")
        heading = image.crop((0, 0, image.width, max(1, int(image.height * 0.28))))
        result, _ = engine(np.asarray(heading))
    finally:
        pdf.close()
    return "\n".join(str(detection[1]) for detection in result or [])


def extract_local_document(path: str | Path, ocr_engine: Any = None) -> ExtractionResult:
    source = Path(path)
    suffix = source.suffix.casefold()
    if suffix not in {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}:
        raise DocumentExtractionError("Поддерживаются PDF и распространённые форматы изображений.")

    if suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(source))
        if reader.is_encrypted:
            raise DocumentExtractionError("Зашифрованный PDF нельзя прочитать без пароля.")
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(source))
        try:
            page_elements = [pdf_page_elements(pdf[index]) for index in range(len(pdf))]
        finally:
            pdf.close()
        missing_page_indexes = [index for index, text in enumerate(pages)
                    if len(re.findall(r"\w", text)) < 12 or len(re.findall(r"\w+", text)) < 3
                    or text.count("\ufffd") > len(text) / 10]
        confidence_values = []
        if missing_page_indexes:
            try:
                import numpy as np
                import pypdfium2 as pdfium
            except ImportError as error:
                raise DocumentExtractionError(f"Локальный OCR недоступен: {error.name}.") from error
            engine = ocr_engine or _local_ocr_engine()
            pdf = pdfium.PdfDocument(str(source))
            try:
                for index in missing_page_indexes:
                    image = pdf[index].render(scale=2).to_pil().convert("RGB")
                    result, _ = engine(np.asarray(image))
                    lines = []
                    for detection in result or []:
                        lines.append(str(detection[1]))
                        if len(detection) > 2:
                            confidence_values.append(float(detection[2]))
                    pages[index] = "\n".join(lines)
                    page_elements[index] = ocr_page_elements(result)
            finally:
                pdf.close()
            method = "PDF-текст + локальный OCR" if len(missing_page_indexes) < len(pages) else "локальный OCR"
        else:
            method = "текст PDF"
        text = "\n\n".join(page for page in pages if page)
        confidence = sum(confidence_values) / len(confidence_values) if confidence_values else (1.0 if text else 0.0)
        return ExtractionResult(text=text, method=method, confidence=confidence, pages=tuple(pages),
                                page_elements=tuple(page_elements),
                                ocr_pdf_pages=tuple(i + 1 for i in missing_page_indexes))

    try:
        import numpy as np
        from PIL import Image
    except ImportError as error:
        raise DocumentExtractionError(f"Локальный OCR недоступен: {error.name}.") from error
    engine = ocr_engine or _local_ocr_engine()
    with Image.open(source) as image:
        result, _ = engine(np.asarray(image.convert("RGB")))
    lines = []
    confidences = []
    for detection in result or []:
        lines.append(str(detection[1]))
        if len(detection) > 2:
            confidences.append(float(detection[2]))
    text = "\n".join(lines)
    confidence = sum(confidences) / len(confidences) if confidences else (0.0 if not text else None)
    return ExtractionResult(text=text, method="локальный OCR", confidence=confidence, pages=(text,), page_elements=(ocr_page_elements(result),))


def create_migration_backup(database_path: str | Path, backup_dir: str | Path) -> Path:
    source_path = Path(database_path).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    destination_dir = Path(backup_dir).resolve()
    destination_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    destination_path = destination_dir / f"{source_path.stem}_before_{MIGRATION_ID}_{stamp}.db"
    source = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
    destination = sqlite3.connect(str(destination_path))
    try:
        source.backup(destination)
        result = destination.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise sqlite3.DatabaseError(f"Backup integrity check failed: {result}")
    except Exception:
        destination.close()
        source.close()
        destination_path.unlink(missing_ok=True)
        raise
    destination.close()
    source.close()
    return destination_path


def apply_expense_documents_migration(database_path: str | Path, backup_dir: str | Path) -> Path | None:
    database_path = Path(database_path).resolve()
    conn = sqlite3.connect(str(database_path), timeout=30)
    try:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()
        applied = None
        if table:
            applied = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE migration_id = ?", (MIGRATION_ID,)
            ).fetchone()
        if applied:
            return None
    finally:
        conn.close()

    backup_path = create_migration_backup(database_path, backup_dir)
    conn = sqlite3.connect(str(database_path), timeout=30)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (migration_id TEXT PRIMARY KEY, applied_at TEXT NOT NULL, description TEXT NOT NULL)")
        statements = [
            """CREATE TABLE expense_suppliers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                org_number TEXT,
                vat_number TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(name COLLATE NOCASE, org_number)
            )""",
            """CREATE TABLE supplier_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                expense_id INTEGER UNIQUE REFERENCES company_expenses(id) ON DELETE SET NULL,
                supplier_id INTEGER REFERENCES expense_suppliers(id) ON DELETE SET NULL,
                supplier_name TEXT,
                supplier_org_number TEXT,
                supplier_vat_number TEXT,
                original_name TEXT,
                stored_path TEXT,
                file_sha256 TEXT,
                document_type TEXT NOT NULL CHECK (document_type IN ('invoice','receipt','credit_note','manual')),
                invoice_number TEXT,
                payment_reference TEXT,
                document_date TEXT,
                due_date TEXT,
                currency_code TEXT NOT NULL DEFAULT 'UNKNOWN',
                net_amount TEXT,
                vat_amount TEXT,
                gross_amount TEXT,
                amount_due TEXT,
                expense_category TEXT NOT NULL DEFAULT 'Прочее',
                document_comment TEXT NOT NULL DEFAULT '',
                is_reverse_charge INTEGER NOT NULL DEFAULT 0,
                verification_status TEXT NOT NULL DEFAULT 'draft' CHECK (verification_status IN ('draft','requires_review','confirmed')),
                payment_status TEXT NOT NULL DEFAULT 'unknown' CHECK (payment_status IN ('unknown','unpaid','partially_paid','paid')),
                recognized_text TEXT NOT NULL DEFAULT '',
                review_reasons TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""",
            "CREATE INDEX idx_supplier_documents_date ON supplier_documents(document_date)",
            "CREATE INDEX idx_supplier_documents_hash ON supplier_documents(file_sha256)",
            "CREATE INDEX idx_supplier_documents_invoice ON supplier_documents(supplier_id, invoice_number, document_date, gross_amount)",
            """CREATE TABLE supplier_document_vat_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL REFERENCES supplier_documents(id) ON DELETE CASCADE,
                vat_rate TEXT,
                taxable_base TEXT,
                vat_amount TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            )""",
            """CREATE TABLE supplier_document_allocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL REFERENCES supplier_documents(id) ON DELETE CASCADE,
                object_id INTEGER REFERENCES objects(id) ON DELETE RESTRICT,
                allocated_net TEXT,
                allocated_vat TEXT,
                allocated_gross TEXT NOT NULL,
                allocation_note TEXT NOT NULL DEFAULT ''
            )""",
            "CREATE INDEX idx_supplier_document_allocations_object ON supplier_document_allocations(object_id)",
            """CREATE TABLE supplier_document_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL REFERENCES supplier_documents(id) ON DELETE RESTRICT,
                paid_at TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency_code TEXT NOT NULL,
                reference TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE expense_object_aliases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                object_id INTEGER NOT NULL REFERENCES objects(id) ON DELETE CASCADE,
                alias TEXT NOT NULL,
                alias_type TEXT NOT NULL DEFAULT 'alternate_name',
                UNIQUE(object_id, alias COLLATE NOCASE)
            )""",
        ]
        for statement in statements:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_migrations (migration_id, applied_at, description) VALUES (?, ?, ?)",
            (MIGRATION_ID, datetime.now(timezone.utc).isoformat(), "Local supplier-document register, VAT details, allocations and payments"),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return backup_path


def document_storage_root(configured_root: str | Path | None = None) -> Path:
    if configured_root:
        return Path(configured_root).expanduser().resolve()
    import os
    configured = os.environ.get("SMARTREPORT_DOCUMENTS_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / ".local" / "share"
    return (base / "SmartReport" / "SupplierDocuments").resolve()


def safe_folder_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = "".join(char for char in normalized if not unicodedata.combining(char))
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", ascii_value).strip("._-")
    return safe[:64] or "object"


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def store_original_file(
    source_path: str | Path,
    storage_root: str | Path,
    document_id: int,
    object_names: list[str] | None = None,
) -> tuple[Path, str]:
    source = Path(source_path)
    if not source.is_file():
        raise FileNotFoundError(source)
    objects = object_names or []
    if len(objects) == 1:
        folder = Path(storage_root) / "objects" / safe_folder_name(objects[0])
    elif len(objects) > 1:
        folder = Path(storage_root) / "shared" / "multiple_objects"
    else:
        folder = Path(storage_root) / "shared" / "unallocated"
    folder.mkdir(parents=True, exist_ok=True)
    digest = sha256_file(source)
    destination = folder / f"{int(document_id)}_{safe_folder_name(source.stem)}{source.suffix.casefold()}"
    temporary = destination.with_suffix(destination.suffix + ".part")
    try:
        shutil.copy2(source, temporary)
        if sha256_file(temporary) != digest:
            raise OSError("Проверка контрольной суммы копии документа не прошла.")
        temporary.replace(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return destination, digest
