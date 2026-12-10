"""Company receivables in a profile-local ledger. Monetary amounts are integer öre."""
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
import hashlib
import secrets
import re
import sqlite3


def new_record_id(db):
    """Keep local sequential IDs until this database joins multi-computer sync."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_shared_ids'").fetchone():
        return secrets.randbelow(2**52) + 2**52
    return None


@contextmanager
def ledger(path):
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS cases(
                id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, principal INTEGER NOT NULL CHECK(principal>=0),
                terms TEXT NOT NULL, folder TEXT NOT NULL DEFAULT '', pooled INTEGER NOT NULL DEFAULT 0,
                due TEXT);
            CREATE TABLE IF NOT EXISTS movements(
                id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases, day TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('charge','cost','cover','paid','document')),
                amount INTEGER CHECK(amount>=0), memo TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','posted','void')),
                filename TEXT NOT NULL, pdf BLOB, digest TEXT,
                CHECK(status!='posted' OR amount IS NOT NULL));
            CREATE UNIQUE INDEX IF NOT EXISTS active_debt_documents ON movements(case_id,kind,digest)
                WHERE status!='void';
            CREATE TABLE IF NOT EXISTS mail_read(
                case_id INTEGER NOT NULL REFERENCES cases, source TEXT NOT NULL, PRIMARY KEY(case_id,source));
            CREATE TABLE IF NOT EXISTS expense_links(
                case_id INTEGER NOT NULL REFERENCES cases, source TEXT NOT NULL,
                movement_id INTEGER NOT NULL REFERENCES movements, PRIMARY KEY(case_id,source));
            CREATE TABLE IF NOT EXISTS accountant_payments(
                id INTEGER PRIMARY KEY, day TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0), memo TEXT NOT NULL DEFAULT '');
        """)
        with db:
            yield db


def bcm_invoices(case):
    return bool(case and case["pooled"] and case["name"].split("·")[0].strip().casefold() == "bcm car")


def existing_invoice(db, case_id, digest):
    return db.execute("""SELECT 1 FROM movements WHERE case_id=? AND digest=?
        AND status!='void' AND kind IN ('cost','charge')
        UNION ALL SELECT 1 FROM expense_links l JOIN movements m ON m.id=l.movement_id
        WHERE l.case_id=? AND l.source=? AND m.status!='void'""",
        (case_id, digest, case_id, "pdf:" + digest)).fetchone()


def restore_invoice(db, case_id, entry_id):
    db.execute("BEGIN IMMEDIATE")
    case = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
    row = db.execute("SELECT * FROM movements WHERE id=? AND case_id=?", (entry_id, case_id)).fetchone()
    if not (bcm_invoices(case) and row and row["status"] == "void" and row["kind"] in ("cost","charge")
            and row["digest"] and (row["amount"] or 0) > 0):
        raise ValueError("Выберите отменённую фактуру с суммой.")
    if existing_invoice(db, case_id, row["digest"]):
        raise ValueError("Этот PDF уже есть среди действующих записей.")
    db.execute("UPDATE movements SET kind='cost',status='posted' WHERE id=?", (entry_id,))


def add_entry(db, case_id, day, kind, amount, memo, status, filename="", pdf=None):
    date.fromisoformat(day)
    if not memo.strip() or (kind != "document" and amount is not None and amount <= 0):
        raise ValueError("Введите описание и положительную сумму.")
    if kind in ("cover", "cost") and not db.execute("SELECT pooled FROM cases WHERE id=?", (case_id,)).fetchone()[0]:
        raise ValueError("В этой карточке нет отдельной сверки расходов.")
    if pdf is not None and (len(pdf) > 30 * 1024**2 or b"%PDF-" not in pdf[:1024]):
        raise ValueError("Выберите PDF размером до 30 МБ.")
    digest = hashlib.sha256(pdf).hexdigest() if pdf else None
    if digest and kind in ("cost", "charge"):
        case = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        if bcm_invoices(case):
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if existing_invoice(db, case_id, digest):
                return 0
    return db.execute("""INSERT INTO movements(id,case_id,day,kind,amount,memo,status,filename,pdf,digest)
        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(case_id,kind,digest) WHERE status!='void' DO NOTHING""",
        (new_record_id(db), case_id, day, kind, amount, memo, status, filename, pdf, digest)).rowcount


def balance(db, case_id):
    principal = db.execute("SELECT principal FROM cases WHERE id=?", (case_id,)).fetchone()[0]
    totals = dict(db.execute("""SELECT kind,SUM(amount) FROM movements WHERE case_id=? AND status='posted'
                             GROUP BY kind""", (case_id,)))
    cost, cover = totals.get("cost", 0), totals.get("cover", 0)
    return principal + totals.get("charge", 0) + max(cost-cover, 0) - totals.get("paid", 0), cost, cover


def document_text(data):
    import pypdfium2 as pdfium
    try:
        with pdfium.PdfDocument(data) as document:
            return "\n".join(document[index].get_textpage().get_text_range()
                             for index in range(min(len(document), 8)))
    except (ValueError, RuntimeError, pdfium.PdfiumError):
        return ""


def amount_from_text(text):
    matches = re.findall(r"(?im)(?:att betala|belopp att betala)(?:\s*\(kronor\))?[: \t]+(\d(?:[ \xa0]?\d)*(?:,\d{2})?)(?=\s|$)", text)
    amounts = {int(Decimal(re.sub(r"[ \xa0]", "", v).replace(",", ".")) * 100) for v in matches}
    return amounts.pop() if len(amounts) == 1 and 0 not in amounts else None


def proposed_amount(data):
    return amount_from_text(document_text(data))


def import_mail(path, case_id):
    import info_mail
    import bcm_expenses
    saved = info_mail.load_settings()
    if not saved:
        raise ValueError("Сначала подключите рабочий ящик info в настройках почты SmartReport.")
    with ledger(path) as db:
        case = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        folder = case["folder"]
    if not folder:
        raise ValueError("Для этой карточки не указана папка почты.")
    settings, password = saved
    settings = replace(settings, inbox_folder=folder)
    added = 0
    for message in info_mail.list_messages(settings, password, folder, days_back=3650):
        source = "|".join((settings.email_address, folder, message.uidvalidity, message.uid))
        with ledger(path) as db:
            if db.execute("SELECT 1 FROM mail_read WHERE case_id=? AND source=?", (case_id,source)).fetchone():
                continue
        content = info_mail.fetch_message(settings, password, message)
        with ledger(path) as db:
            for item in content.attachments:
                if item.content_type == "application/pdf":
                    digest = hashlib.sha256(item.content).hexdigest()
                    if db.execute("SELECT 1 FROM movements WHERE case_id=? AND digest=?", (case_id,digest)).fetchone():
                        continue
                    day = message.sent_at[:10] or date.today().isoformat()
                    text = document_text(item.content)
                    amount = amount_from_text(text)
                    keys = set()
                    if bcm_invoices(case):
                        keys = bcm_expenses.original_keys(text, item.filename, digest)
                        if not db.in_transaction:
                            db.execute("BEGIN IMMEDIATE")
                        previous = bcm_expenses.matching_movement(db, case_id, keys)
                        if not previous and any(key.startswith("invoice:") for key in keys):
                            bcm_expenses.index_older_invoices(db, case_id)
                            previous = bcm_expenses.matching_movement(db, case_id, keys)
                        if previous:
                            bcm_expenses.remember_sources(db, case_id, keys, previous["id"])
                            continue
                    invoice = (bcm_invoices(case) and amount and re.search(r"(?im)^\s*faktura\s*$", text)
                               and bcm_expenses.vehicle_numbers(text) == {"BCM12S"}
                               and not re.search(r"kreditfaktura|kreditnota|påminnelse|inkassokrav", text, re.I))
                    inserted = add_entry(db, case_id, day, "cost", amount, item.filename,
                                         "posted" if invoice else "pending", item.filename, item.content)
                    if inserted and keys:
                        movement = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                        bcm_expenses.remember_sources(db, case_id, keys, movement)
                    added += inserted
            db.execute("INSERT OR IGNORE INTO mail_read VALUES(?,?)", (case_id,source))
    return added
