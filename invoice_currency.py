"""Invoice currency evidence. Never follow QR links or retain payment details."""
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
import hashlib
import io
import json
import logging
from pathlib import Path
import re

from expense_documents import invoice_currency_suggestion, parse_invoice_money, sha256_file


CURRENCIES = frozenset("SEK EUR NOK DKK USD GBP CHF PLN".split())
UNKNOWN_LABEL = "Уточните валюту"


def currency_label(value):
    return value if value and value != "UNKNOWN" else UNKNOWN_LABEL


def _norm(value):
    return " ".join(str(value or "").casefold().split())


def _reference(value):
    return re.sub(r"[\s-]", "", _norm(value))


@dataclass(frozen=True)
class PaymentQR:
    currency: str
    amount: Decimal
    reference: str
    supplier: str
    date: str

    def matches(self, fields):
        amount = parse_invoice_money(fields.get("amount_due"))
        if amount is None:
            amount = parse_invoice_money(fields.get("gross_amount"))
        if self.amount != amount:
            return False
        ref = _reference(fields.get("payment_reference"))
        supplier = _norm(fields.get("supplier_name"))
        date = _reference(fields.get("document_date"))
        if self.date and date and date != self.date:
            return False
        if supplier and self.supplier and supplier != self.supplier:
            return False
        if self.reference and ref:
            return self.reference == ref
        return bool(self.supplier and self.supplier == supplier and self.date and self.date == date)


def _payment(data):
    try:
        qr = json.loads(data, parse_float=Decimal)
        if not isinstance(qr, dict) or str(qr.get("uqr")) != "1" or str(qr.get("tp")) != "1":
            return None
        amount = Decimal(str(qr.get("due")))
        if not amount.is_finite() or amount <= 0:
            return None
        return PaymentQR(str(qr.get("cur") or "").strip().upper(), amount,
                         _reference(qr.get("iref")), _norm(qr.get("nme")), _reference(qr.get("idt")))
    except (ValueError, ArithmeticError, RecursionError):
        return None


def _decode(image):
    import zxingcpp
    for symbol in zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode):
        payment = _payment(symbol.bytes)
        if payment:
            yield payment


@lru_cache(maxsize=256)
def _scan(path, size, modified, expected_hash):
    if expected_hash and sha256_file(path) != expected_hash:
        return ()
    return _read_codes(path, path.suffix)


def _read_codes(source, suffix):
    if suffix.casefold() != ".pdf":
        from PIL import Image
        with Image.open(source) as image:
            image.thumbnail((3600, 3600))
            return tuple(_decode(image.convert("L")))
    import pypdfium2 as pdfium
    payments = []
    pdf = pdfium.PdfDocument(source)
    try:
        for index in range(len(pdf)):
            page = pdf[index]
            try:
                scale = min(3, 3200 / max(page.get_size()))
                bitmap = page.render(scale=scale, grayscale=True)
                try:
                    payments.extend(_decode(bitmap.to_pil()))
                finally:
                    bitmap.close()
            finally:
                page.close()
    finally:
        pdf.close()
    return tuple(payments)


_stored_codes = {}


def scan_stored_original(conn, sha, suffix):
    if sha in _stored_codes:
        return _stored_codes[sha]
    row = conn.execute("SELECT content FROM originals WHERE sha256=?", (sha,)).fetchone()
    if not row or hashlib.sha256(row[0]).hexdigest() != sha:
        return ()
    try:
        codes = _read_codes(io.BytesIO(row[0]), suffix)
    except Exception as error:
        logging.debug("Stored invoice QR unavailable (%s)", type(error).__name__)
        codes = ()
    if len(_stored_codes) >= 256:
        _stored_codes.clear()
    _stored_codes[sha] = codes
    return codes


def scan_invoice_qr(path, expected_hash=None):
    try:
        path = Path(path)
        stat = path.stat()
        return _scan(path, stat.st_size, stat.st_mtime_ns, expected_hash)
    except Exception as error:
        # A corrupt attachment must not block opening the rest of the register.
        logging.debug("Invoice QR unavailable (%s)", type(error).__name__)
        return ()


def _codes(text):
    return set(re.findall(r"\b(?:SEK|EUR|NOK|DKK|USD|GBP|CHF|PLN|ISK|CAD|AUD|JPY|CNY)\b", text.upper()))


def apply_invoice_currency(fields, paths, expected_hash=None, *, payments=None):
    """Reconcile machine evidence only, without modifying amounts or allocations."""
    if fields.get("document_type") != "invoice" or fields.get("non_invoice_document_type"):
        return
    sources = fields.get("field_sources") or {}
    if (fields.get("verification_status") == "confirmed"
            or any(s.get("kind") == "manual" for s in sources.get("currency_code", []))):
        return
    if payments is None:
        payments = {p for path in paths for p in scan_invoice_qr(path, expected_hash)}
    else:
        payments = set(payments)
    # UQR may omit cur. Absence of currency neither confirms nor contradicts
    # the currency printed on the invoice.
    payments = {payment for payment in payments if payment.currency}
    text = fields.get("raw_text") or fields.get("recognized_text") or ""
    codes = _codes(text)
    if payments:
        codes.update(code for sign, code in (("€", "EUR"), ("£", "GBP"), ("$", "USD")) if sign in text)
    current = fields.get("currency_code")
    if current in CURRENCIES:
        codes.add(current)
    if not payments and len(codes) <= 1:
        return
    codes.update(p.currency for p in payments)
    warning = None
    if len(codes) > 1:
        warning = "Разные валюты в документе или QR-кодах. Сверьте оригинал и укажите валюту."
    elif len(payments) != 1 or len(paths) != 1 or not next(iter(payments)).matches(fields):
        warning = "Не удалось сверить платёжный QR-код с этой фактурой. Проверьте сумму, OCR и валюту."
    elif not codes.issubset(CURRENCIES):
        warning = "Валюта QR-кода не поддерживается. Проверьте оригинал."
    previous_warning = fields.pop("currency_warning", None)
    reasons = [s for s in fields.get("review_reasons", [])
               if "Не подтверждено поле currency_code" not in s and s != previous_warning]
    if warning:
        fields["currency_code"] = "UNKNOWN"
        fields["currency_warning"] = warning
        fields["review_reasons"] = [*reasons, warning]
        fields["field_sources"] = {**sources, "currency_code": []}
    else:
        code = next(iter(codes))
        reason = f"{code} из платёжного QR-кода. Сумма и реквизиты фактуры совпали."
        fields["currency_code"] = code
        fields["field_sources"] = {**sources, "currency_code": [{"kind": "invoice_qr", "caption": reason}]}
        fields["review_reasons"] = reasons
    costs = fields.get("object_cost_fields")
    if isinstance(costs, dict):
        costs["currency_code"] = fields["currency_code"]
        costs["field_sources"] = {**(costs.get("field_sources") or {}),
                                  "currency_code": fields["field_sources"]["currency_code"]}


def _history(fields, documents):
    name = _norm(fields.get("supplier_name"))
    org = _reference(fields.get("supplier_org_number"))
    if not name or name == "unknown":
        return set()
    currencies = set()
    for row in documents:
        if (row.get("verification_status") != "confirmed" or row.get("sync_error")
                or row.get("sync_state") in ("pending", "conflict", "unverified")
                or row.get("deleted_at") or row.get("is_deleted") or row.get("local_conflict_payload")
                or row.get("supporting_to_document_id")
                or row.get("document_type") != "invoice" or row.get("usage") == "supporting"
                or _norm(row.get("supplier_name")) != name
                or row.get("currency_code") not in CURRENCIES):
            continue
        other_org = _reference(row.get("supplier_org_number"))
        if org and other_org and other_org != org:
            continue
        currencies.add(row["currency_code"])
    return currencies


def cached_invoices(host):
    return getattr(host, "_expense_read_cache", {}).get((None, None), ())


def review_currency(fields, documents):
    """Return a review-only value and explanation. A blank value requires manual review."""
    if (fields.get("document_type") != "invoice" or fields.get("non_invoice_document_type")
            or fields.get("verification_status") == "confirmed"):
        return None
    if fields.get("currency_warning"):
        return "", fields["currency_warning"]
    sources = (fields.get("field_sources") or {}).get("currency_code") or []
    if any(s.get("kind") == "manual" for s in sources):
        return None
    history = _history(fields, documents)
    current = fields.get("currency_code")
    if current in CURRENCIES:
        note = next((s["caption"] for s in sources if s.get("kind") == "invoice_qr"), "")
        if history and current not in history:
            note += " Валюта отличается от подтверждённых фактур поставщика. Проверьте оригинал."
        return (current, note.strip()) if note else None
    text = fields.get("raw_text") or fields.get("recognized_text") or ""
    if _codes(text) or re.search(r"[€$£¥]", text):
        return "", "Сверьте обозначение валюты в оригинале."
    suggestion = invoice_currency_suggestion({**fields, "raw_text": text})
    if not suggestion and (re.search(r"\b(?:F-skatt|SE\d{12})\b", text, re.I)
                           and re.search(r"\b(?:Fakturanummer|Förfallodatum|att betala)\b", text, re.I)):
        suggestion = "SEK", "Предложено SEK по шведским реквизитам. Проверьте валюту."
    if len(history) > 1 or (history and suggestion and suggestion[0] not in history):
        return "", "Есть разные варианты валюты по истории и реквизитам. Сверьте оригинал."
    if history:
        code = next(iter(history))
        if code not in {"SEK", "NOK", "DKK"} and re.search(r"\b(?:kr|kronor)\b", text, re.I):
            return "", "В итогах указаны кроны, в истории другая валюта. Сверьте оригинал."
        return code, f"Предложено {code} по подтверждённым фактурам этого поставщика. Проверьте валюту."
    return suggestion
