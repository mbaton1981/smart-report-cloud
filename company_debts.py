"""Company receivables in a profile-local ledger. Monetary amounts are integer öre."""
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
import hashlib
import re
import sqlite3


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
            CREATE TABLE IF NOT EXISTS accountant_payments(
                id INTEGER PRIMARY KEY, day TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0), memo TEXT NOT NULL DEFAULT '');
        """)
        with db:
            yield db


def add_entry(db, case_id, day, kind, amount, memo, status, filename="", pdf=None):
    date.fromisoformat(day)
    if not memo.strip() or (kind != "document" and amount is not None and amount <= 0):
        raise ValueError("Введите описание и положительную сумму.")
    if kind in ("cover", "cost") and not db.execute("SELECT pooled FROM cases WHERE id=?", (case_id,)).fetchone()[0]:
        raise ValueError("В этой карточке нет отдельной сверки расходов.")
    if pdf is not None and (len(pdf) > 30 * 1024**2 or b"%PDF-" not in pdf[:1024]):
        raise ValueError("Выберите PDF размером до 30 МБ.")
    digest = hashlib.sha256(pdf).hexdigest() if pdf else None
    return db.execute("""INSERT INTO movements(case_id,day,kind,amount,memo,status,filename,pdf,digest)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(case_id,kind,digest) WHERE status!='void' DO NOTHING""",
        (case_id, day, kind, amount, memo, status, filename, pdf, digest)).rowcount


def balance(db, case_id):
    principal = db.execute("SELECT principal FROM cases WHERE id=?", (case_id,)).fetchone()[0]
    totals = dict(db.execute("""SELECT kind,SUM(amount) FROM movements WHERE case_id=? AND status='posted'
                             GROUP BY kind""", (case_id,)))
    cost, cover = totals.get("cost", 0), totals.get("cover", 0)
    return principal + totals.get("charge", 0) + max(cost-cover, 0) - totals.get("paid", 0), cost, cover


def proposed_amount(data):
    import pypdfium2 as pdfium
    try:
        with pdfium.PdfDocument(data) as document:
            text = "\n".join(document[index].get_textpage().get_text_range()
                             for index in range(min(len(document), 8)))
    except (ValueError, RuntimeError, pdfium.PdfiumError):
        return None
    matches = re.findall(r"(?im)(?:att betala|belopp att betala)(?:\s*\(kronor\))?[: \t]+(\d(?:[ \xa0]?\d)*(?:,\d{2})?)(?=\s|$)", text)
    amounts = {int(Decimal(re.sub(r"[ \xa0]", "", v).replace(",", ".")) * 100) for v in matches}
    return amounts.pop() if len(amounts) == 1 and 0 not in amounts else None


def import_mail(path, case_id):
    import info_mail
    saved = info_mail.load_settings()
    if not saved:
        raise ValueError("Сначала подключите рабочий ящик info в настройках почты SmartReport.")
    with ledger(path) as db:
        folder = db.execute("SELECT folder FROM cases WHERE id=?", (case_id,)).fetchone()[0]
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
                    added += add_entry(db, case_id, day, "cost", proposed_amount(item.content),
                                       item.filename, "pending", item.filename, item.content)
            db.execute("INSERT OR IGNORE INTO mail_read VALUES(?,?)", (case_id,source))
    return added
