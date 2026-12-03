"""Local payroll preparation decisions. All quantities are original worked hours."""
import json
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal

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


def save(path, report, moved, target, previous, *, remove=False):
    employee, start, end = (report[k] for k in ("employee", "date_from", "date_to"))
    source = basis(report)
    if not remove:
        for key, quantity in moved.items():
            if key not in KINDS or not 0 <= hours(quantity) <= hours(source[key]):
                raise ValueError("Перенос превышает часы выбранного вида.")
        if sum(hours(v) for v in moved.values()) > hours(source["excess"]):
            raise ValueError("Перенос превышает часы сверх нормы.")
        if any(moved.values()) and date.fromisoformat(target) <= date.fromisoformat(end):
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
        if remove:
            db.execute("DELETE FROM decisions WHERE employee=? AND start=? AND end=?", (employee, start, end))
        else:
            moved = {k: float(hours(v)) for k, v in moved.items() if hours(v)}
            record = dict(employee=employee, start=start, end=end, basis=source,
                          moved=moved, target=target if moved else None)
            db.execute("INSERT OR REPLACE INTO decisions VALUES(?,?,?,?)",
                       (employee, start, end, json.dumps(record, ensure_ascii=False)))
