"""Local payroll preparation decisions. All quantities are original worked hours."""
import json
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from uuid import uuid4

from payroll_auto import OVERTIME


KINDS = ("day", "ob1", "ob2", "ob3", "helg", *OVERTIME)


def hours(value):
    return Decimal(str(value)).quantize(Decimal("0.000001"))


def basis(report):
    amounts = {**report["categories"], **report["overtime"]}
    return {k: float(hours(amounts.get(k, 0))) for k in (*KINDS, "unknown")} | {
        "excess": float(hours(report["above_norm"]))}


def load(path):
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return [json.loads(row[0]) for row in db.execute(
            "SELECT content FROM decisions ORDER BY start, employee")]


def bonus_remaining(record):
    bonus = record["bonus"]
    return bonus["cents"] - sum(p["cents"] for p in bonus["payments"])


def bonus_entries(records):
    """Same signed bonus entries for the Balance tab and the desktop assistant."""
    for r in records:
        if "bonus" not in r:
            continue
        period = f"{r['start']} — {r['end']}"
        desc = f"Бонус за {sum(r['moved'].values()):g} ч · {period}"
        yield r["end"], r["employee"], desc, r["bonus"]["cents"], r, None
        for p in r["bonus"]["payments"]:
            yield p["date"], r["employee"], f"Выплата бонуса · {period}", -p["cents"], r, p


def save(path, report, moved, target, previous, *, remove=False, bonus_cents=None):
    employee, start, end = (report[k] for k in ("employee", "date_from", "date_to"))
    source = basis(report)
    if not remove:
        for key, quantity in moved.items():
            if key not in KINDS or not 0 <= hours(quantity) <= hours(source[key]):
                raise ValueError("Перенос превышает часы выбранного вида.")
        if sum(hours(v) for v in moved.values()) > hours(source["excess"]):
            raise ValueError("Перенос превышает часы сверх нормы.")
        if bonus_cents is not None and (not any(moved.values()) or type(bonus_cents) is not int or bonus_cents <= 0):
            raise ValueError("Укажите часы и сумму бонуса больше нуля.")
        if any(moved.values()) and bonus_cents is None and date.fromisoformat(target) <= date.fromisoformat(end):
            raise ValueError("Дата переноса должна быть после конца периода.")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS decisions(employee TEXT, start TEXT, end TEXT,
                      content TEXT NOT NULL, PRIMARY KEY(employee,start,end))""")
        rows = db.execute("SELECT start,end,content FROM decisions WHERE employee=? AND start<=? AND end>=?",
                          (employee, end, start)).fetchall()
        if any((left, right) != (start, end) for left, right, _ in rows):
            raise ValueError("Есть решение за пересекающийся период. Откройте его по исходным датам.")
        if (json.loads(rows[0][2]) if rows else None) != previous:
            raise ValueError("Решение уже изменено. Откройте его заново.")
        if previous and previous.get("bonus", {}).get("payments"):
            raise ValueError("В Балансе уже отмечена выплата этого бонуса. Сначала отмените отметку, если она ошибочна.")
        if remove:
            db.execute("DELETE FROM decisions WHERE employee=? AND start=? AND end=?", (employee, start, end))
        else:
            moved = {k: float(hours(v)) for k, v in moved.items() if hours(v)}
            record = dict(employee=employee, start=start, end=end, basis=source,
                          moved=moved, target=target if moved and bonus_cents is None else None)
            if bonus_cents is not None:
                record["bonus"] = dict(cents=bonus_cents, payments=[])
            db.execute("INSERT OR REPLACE INTO decisions VALUES(?,?,?,?)",
                       (employee, start, end, json.dumps(record, ensure_ascii=False)))


def record_payment(path, previous, *, cents=None, paid_on=None, undo_id=None):
    key = previous["employee"], previous["start"], previous["end"]
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT content FROM decisions WHERE employee=? AND start=? AND end=?", key).fetchone()
        record = json.loads(row[0]) if row else None
        if record != previous or not record or "bonus" not in record:
            raise ValueError("Бонус уже изменён. Проверьте обновлённый остаток.")
        payments = record["bonus"]["payments"]
        if undo_id is not None:
            if not any(p["id"] == undo_id for p in payments):
                raise ValueError("Отметка выплаты уже отменена.")
            payments[:] = [p for p in payments if p["id"] != undo_id]
        else:
            if type(cents) is not int or not 0 < cents <= bonus_remaining(record):
                raise ValueError("Сумма выплаты должна быть больше нуля и не превышать остаток бонуса.")
            payments.append(dict(id=uuid4().hex, date=date.fromisoformat(paid_on).isoformat(), cents=cents))
        db.execute("UPDATE decisions SET content=? WHERE employee=? AND start=? AND end=?",
                   (json.dumps(record, ensure_ascii=False), *key))
