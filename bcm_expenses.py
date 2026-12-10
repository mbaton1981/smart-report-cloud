"""Link a reviewed vehicle invoice to its movement in the profile's receivables ledger."""
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import re

from company_debts import add_entry, bcm_invoices


PLATE = re.compile(r"\bBCM[\s-]*12S\b", re.I)
SUPPLIERS = (
    ("Santander", re.compile(r"\bsantander\b", re.I)),
    ("Transportstyrelsen", re.compile(r"\btransportstyrelsen\b", re.I)),
    ("If", re.compile(r"^if(?:\s|$)|\bif\s+(?:skadeförsäkring|försäkring|insurance)\b|\bif\.se\b", re.I)),
)


def supplier(document):
    name = str(document.get("supplier_name") or "").strip()
    text = str(document.get("recognized_text") or document.get("raw_text") or "")
    for label, pattern in SUPPLIERS:
        if pattern.search(name) or (not name and pattern.search(text.strip())):
            return label
    return ""


def is_candidate(document):
    if (not document or document.get("incoming_action") == "ignore"
            or document.get("verification_status") in ("ignored", "not_to_account")):
        return False
    kind = document.get("confirmed_type") or document.get("document_type")
    if kind not in (None, "", "invoice", "manual", "unclassified", "tax_decision"):
        return False
    return bool(supplier(document) or PLATE.search(str(document.get("recognized_text") or document.get("raw_text") or "")))


def vehicle_numbers(text):
    # Swedish registration numbers have three letters and three further characters.
    # Ignore ordinary headings such as "OCR 123" when scanning tabular invoices.
    return {letters.upper() + digits.upper()
            for letters, digits in re.findall(r"(?i)\b([A-Z]{3})[ -]?(\d{2}[A-Z0-9])\b", text)
            if letters.upper() not in ("OCR", "SEK", "TEL", "BOX", "VAT", "ORG", "BIC")}


def invoice_cents(document):
    if str(document.get("currency_code") or "").upper() != "SEK":
        raise ValueError("Сначала укажите валюту фактуры в расходах. Для BCM Car нужна сумма в SEK.")
    try:
        due = document.get("amount_due")
        amount = Decimal(str(document.get("gross_amount") if due in (None, "") else due)) * 100
        if amount.is_finite() and 0 < amount <= 99999999999 and amount == amount.to_integral_value():
            return int(amount)
    except InvalidOperation:
        pass
    raise ValueError("Сначала проверьте итоговую сумму фактуры в расходах.")


def case_id(db):
    cases = [row["id"] for row in db.execute("SELECT id,name,pooled FROM cases WHERE pooled=1") if bcm_invoices(row)]
    if len(cases) != 1:
        raise ValueError("Для учёта нужна одна карточка BCM Car во вкладке «Баланс → Нам должны».")
    return cases[0]


def source_keys(document, identity, digest=None):
    keys = set()
    if identity:
        keys.add(":".join(map(str, identity)))
    attachments = document.get("attachments") or []
    known_hash = digest or document.get("original_sha256")
    if not known_hash and len(attachments) == 1:
        known_hash = attachments[0].get("sha256")
    if known_hash:
        keys.add("pdf:" + known_hash)
    number = str(document.get("invoice_number") or "").strip().casefold()
    day = document.get("document_date")
    vendor = supplier(document)
    if vendor and day and number and any(c.isdigit() for c in number):
        keys.add(f"invoice:{vendor}:{day}:{number}")
    return keys


def matching_movement(db, case, keys):
    if not keys:
        return None
    hashes = [key[4:] for key in keys if key.startswith("pdf:")]
    placeholders = ",".join("?" for _ in keys)
    query = f"""SELECT id,kind,status,amount FROM movements WHERE case_id=? AND kind IN ('cost','charge')
        AND (id IN (SELECT movement_id FROM expense_links WHERE case_id=? AND source IN ({placeholders}))"""
    args = [case, case, *keys]
    if hashes:
        query += " OR digest IN (" + ",".join("?" for _ in hashes) + ")"
        args.extend(hashes)
    rows = db.execute(query + ") ORDER BY id DESC", args).fetchall()
    active = [row for row in rows if row["status"] != "void"]
    if len(active) > 1:
        raise ValueError("В BCM Car найдено несколько записей этой фактуры. Сверьте их во вкладке «Баланс».")
    return next(iter(active or rows), None)


def remember_sources(db, case, keys, movement):
    for key in keys:
        db.execute("""INSERT INTO expense_links VALUES(?,?,?) ON CONFLICT(case_id,source)
            DO UPDATE SET movement_id=excluded.movement_id""", (case, key, movement))


def original_keys(text, filename, digest):
    from expense_documents import parse_invoice_pages
    fields = parse_invoice_pages([{"text": text, "source": filename, "page": 1}])
    fields["raw_text"] = text
    return source_keys(fields, None, digest)


def index_older_invoices(db, case):
    """Index original PDFs from older app versions once, inside the posting transaction."""
    from company_debts import document_text
    rows = db.execute("""SELECT id,pdf,filename,digest FROM movements m WHERE case_id=?
        AND kind IN ('cost','charge') AND pdf IS NOT NULL AND digest IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM expense_links l
            WHERE l.case_id=m.case_id AND l.source='pdf:' || m.digest)
        ORDER BY (status='posted') DESC,(status='pending') DESC,id DESC""", (case,))
    for row in rows:
        keys = original_keys(document_text(row["pdf"]), row["filename"], row["digest"])
        for key in keys:
            db.execute("INSERT OR IGNORE INTO expense_links VALUES(?,?,?)", (case,key,row["id"]))


def post_invoice(db, document, identity, filename, pdf, cents):
    if not is_candidate(document) or not 0 < cents <= invoice_cents(document):
        raise ValueError("Проверьте документ и сумму по автомобилю BCM12S.")
    try:
        day = date.fromisoformat(str(document.get("document_date"))).isoformat()
    except ValueError:
        raise ValueError("Сначала укажите дату фактуры в расходах.") from None
    if not pdf or len(pdf) > 30 * 1024**2 or b"%PDF-" not in pdf[:1024]:
        raise ValueError("Нужен оригинал фактуры в PDF размером до 30 МБ.")
    digest = hashlib.sha256(pdf).hexdigest()
    keys = source_keys(document, identity, digest)
    db.execute("BEGIN IMMEDIATE")
    case = case_id(db)
    row = matching_movement(db, case, keys)
    if not row and any(key.startswith("invoice:") for key in keys):
        index_older_invoices(db, case)
        row = matching_movement(db, case, keys)
    if row:
        movement = row["id"]
        if row["status"] == "posted" and row["amount"] != cents:
            raise ValueError("Эта фактура уже учтена с другой суммой. Проверьте запись BCM Car.")
        if row["status"] != "posted":
            db.execute("UPDATE movements SET kind='cost',status='posted',amount=? WHERE id=?", (cents, movement))
    else:
        memo = " · ".join(str(s) for s in (supplier(document) or document.get("supplier_name"), "BCM12S",
                                         document.get("invoice_number") or filename) if s)
        if not add_entry(db, case, day, "cost", cents, memo, "posted", filename, pdf):
            raise ValueError("Список фактур изменился. Откройте фактуру ещё раз.")
        movement = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    remember_sources(db, case, keys, movement)
    return movement
