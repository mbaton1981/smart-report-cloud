"""Avoid replaying an idle computer's employee snapshot over newer server values."""

import json


def values(row):
    return [round(float(row["salary_rate"] or 0), 2), int(row["is_active"])]


def pending(cursor, employees):
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS desktop_employee_baseline(name TEXT PRIMARY KEY, snapshot TEXT NOT NULL)"
    )
    baseline = dict(cursor.execute("SELECT name,snapshot FROM desktop_employee_baseline").fetchall())
    return [
        dict(row, expected_snapshot=json.loads(baseline[row["name"]]))
        for row in employees
        if row["name"] in baseline and values(row) != json.loads(baseline[row["name"]])
    ]


def reconciled(cursor, remote, normalize):
    grouped = {}
    for row in remote:
        grouped.setdefault(normalize(row["name"]), []).append(row)
    conflicts = 0
    for local in cursor.execute("SELECT name,salary_rate,is_active FROM employees").fetchall():
        name = local["name"]
        rows = grouped.get(normalize(name), [])
        if len(rows) > 1:
            continue
        remote_values = values(rows[0]) if rows else None
        baseline = cursor.execute(
            "SELECT snapshot FROM desktop_employee_baseline WHERE name=?", (name,)
        ).fetchone()
        if rows and values(local) != remote_values:
            if baseline is None:
                # First reconciliation of an existing workstation: preserve a divergent local rate.
                conflicts += 1
                continue
            if values(local) != json.loads(baseline[0]):
                continue
            cursor.execute(
                "UPDATE employees SET salary_rate=?,is_active=? WHERE name=?", (*remote_values, name)
            )
        payload = json.dumps(remote_values)
        if baseline is None or payload != baseline[0]:
            cursor.execute("INSERT OR REPLACE INTO desktop_employee_baseline VALUES(?,?)", (name, payload))
    return conflicts
