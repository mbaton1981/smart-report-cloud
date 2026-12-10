"""Synchronize user-facing records. Session tokens and outgoing mail queues are device-local."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading

import requests

from company_debts import ledger
from object_records import ObjectRecordStore, FILE_SUFFIXES
from sync_dataset import HEADER, require_response_dataset


CHUNK = 2 * 1024 * 1024
MAX_FILE = 100 * 1024 * 1024
LOCK = threading.RLock()
SQL_DOMAINS = {
    "balance": (
        "company-receivables.sqlite3",
        ("cases", "movements", "mail_read", "expense_links", "accountant_payments"),
    ),
    "decisions": ("payroll-hour-decisions.sqlite3", ("decisions",)),
    "objects": (
        "object_documents/object_records.sqlite3",
        ("objects", "files", "documents", "offer_plans", "agreements"),
    ),
    "accountant-mail": ("accountant_mail.sqlite3", ("mail", "mail_refs", "invoice_pdf")),
    "payroll-mail": ("payroll_mail.sqlite3", ("mail", "mail_refs", "invoice_pdf")),
}
JSON_FILES = {"schedules": "payroll-auto-schedules.json", "norms": "payroll-management-norms.json"}
LABELS = {
    "balance": "Баланс",
    "decisions": "Переносы часов",
    "schedules": "Графики",
    "norms": "Нормы часов",
    "objects": "Документы объектов",
    "reports": "Сохранённые отчёты",
    "accountant-mail": "История отправок бухгалтеру",
    "payroll-mail": "История отправок по зарплате",
}


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha(content):
    return hashlib.sha256(content).hexdigest()


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(data)
            out.flush()
        except BaseException:
            out.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def delta(old, new):
    return {k: new.get(k) for k in old.keys() | new.keys() if old.get(k) != new.get(k)}


def merge(base, local, remote, name):
    result = dict(remote)
    for k, v in delta(base, local).items():
        if remote.get(k) not in (base.get(k), v):
            raise ValueError(
                f"Запись {k} изменена на двух компьютерах. Обе версии сохранены. Сверьте изменения."
            )
        if v is None:
            result.pop(k, None)
        else:
            result[k] = v
    return result


class ProfileSync:
    def __init__(self, directory, reports, url, headers, session=None):
        self.root = Path(directory)
        self.reports = Path(reports)
        self.url = url.rstrip("/") + "/api/sync/profile"
        self.headers = headers
        self.session = session or requests
        self.index = self.root / "shared-profile-index.sqlite3"

    def http(self, method, path, **kwargs):
        response = self.session.request(
            method, self.url + path, headers=self.headers, timeout=(5, 40), allow_redirects=False, **kwargs
        )
        require_response_dataset(response, self.headers.get(HEADER))
        if not 200 <= response.status_code < 300:
            if response.status_code == 409 and path == "/archive":
                raise RuntimeError("Архив обновился или отчёт связан с другим документом (HTTP 409). "
                                   "Сверьте список и повторите выбор.")
            raise RuntimeError(f"Сервер синхронизации профиля вернул HTTP {response.status_code}.")
        return response

    @contextmanager
    def state(self):
        with closing(sqlite3.connect(self.index, timeout=15)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS origin(value TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS state(name TEXT PRIMARY KEY, version INTEGER, records TEXT);
                CREATE TABLE IF NOT EXISTS chunks(hash TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS blocked_reports(key TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS archive_cursor(name TEXT PRIMARY KEY, version INTEGER);
                CREATE TABLE IF NOT EXISTS files(hash TEXT PRIMARY KEY, parts TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS scanned(path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, hash TEXT);
            """)
            origin = compact([self.url, self.headers.get(HEADER)])
            row = db.execute("SELECT value FROM origin").fetchone()
            if row and row[0] != origin:
                raise ValueError("Этот профиль привязан к другому серверу или набору данных.")
            if not row:
                db.execute("INSERT INTO origin VALUES(?)", (origin,))
            yield db

    def encode(self, db, data):
        if len(data) > MAX_FILE:
            raise ValueError("Файл профиля превышает 100 МБ.")
        digest = sha(data)
        parts = []
        for start in range(0, len(data), CHUNK):
            block = data[start : start + CHUNK]
            key = sha(block)
            if not db.execute("SELECT 1 FROM chunks WHERE hash=?", (key,)).fetchone():
                self.http("PUT", "/chunks/" + key, data=block)
                db.execute("INSERT OR IGNORE INTO chunks VALUES(?)", (key,))
            parts.append(key)
        db.execute("INSERT OR REPLACE INTO files VALUES(?,?)", (digest, compact(parts)))
        return [digest, parts]

    def encode_path(self, db, path):
        stat = path.stat()
        row = db.execute(
            "SELECT s.hash,f.parts FROM scanned s JOIN files f ON f.hash=s.hash "
            "WHERE path=? AND size=? AND mtime=?",
            (str(path), stat.st_size, stat.st_mtime_ns),
        ).fetchone()
        if row:
            return [row[0], json.loads(row[1])]
        if stat.st_size > MAX_FILE:
            raise ValueError("Файл профиля превышает 100 МБ.")
        ref = self.encode(db, path.read_bytes())
        after = path.stat()
        if (after.st_mtime_ns, after.st_size) != (stat.st_mtime_ns, stat.st_size):
            raise ValueError("Документ изменён во время чтения. Синхронизация повторится.")
        db.execute(
            "INSERT OR REPLACE INTO scanned VALUES(?,?,?,?)",
            (str(path), stat.st_size, stat.st_mtime_ns, ref[0]),
        )
        return ref

    def download(self, ref):
        digest, parts = ref
        if (
            not isinstance(parts, list)
            or len(parts) > MAX_FILE // CHUNK
            or not re.fullmatch("[a-f0-9]{64}", digest)
        ):
            raise ValueError("Некорректная ссылка на документ.")
        result = bytearray()
        for key in parts:
            if not re.fullmatch("[a-f0-9]{64}", key):
                raise ValueError("Некорректная ссылка на данные.")
            block = self.http("GET", "/chunks/" + key).content
            if len(block) > CHUNK or sha(block) != key:
                raise ValueError("Контрольная сумма части файла не совпала.")
            result.extend(block)
        if sha(result) != digest:
            raise ValueError("Контрольная сумма файла не совпала.")
        return bytes(result)

    def database(self, name):
        filename, tables = SQL_DOMAINS[name]
        path = self.root / filename
        if name == "balance":
            with ledger(path):
                pass
        elif name == "objects":
            ObjectRecordStore(path.parent)
        elif name in ("accountant-mail", "payroll-mail"):
            from accountant_mail import archive

            with archive(path=path):
                pass
        db = sqlite3.connect(path, timeout=10)
        db.execute("PRAGMA foreign_keys=ON")
        if name in ("balance", "accountant-mail", "payroll-mail"):
            db.execute("CREATE TABLE IF NOT EXISTS desktop_shared_ids(enabled INTEGER PRIMARY KEY)")
        if name == "decisions":
            db.execute(
                "CREATE TABLE IF NOT EXISTS decisions(employee TEXT,start TEXT,end TEXT,content TEXT NOT NULL,"
                "PRIMARY KEY(employee,start,end))"
            )
        return db

    def capture_sql(self, db, index, name, encode):
        records = {}
        schemas = {}
        for table in SQL_DOMAINS[name][1]:
            cols = db.execute(f"PRAGMA table_info({table})").fetchall()
            keys = sorted((col[5], i) for i, col in enumerate(cols) if col[5])
            schemas[table] = ([col[1] for col in cols], [i for _, i in keys])
            for entry in db.execute(f'SELECT * FROM "{table}"'):
                row = list(entry)
                key = compact([table, *[row[i] for _, i in keys]])
                for i, value in enumerate(row):
                    if isinstance(value, bytes):
                        digest = sha(value)
                        cached = index.execute("SELECT parts FROM files WHERE hash=?", (digest,)).fetchone()
                        if cached:
                            ref = [digest, json.loads(cached[0])]
                        elif encode:
                            ref = self.encode(index, value)
                        else:
                            raise ValueError("Локальная запись обновлена. Синхронизация повторится.")
                        row[i] = {"binary": ref}
                if table == "files":
                    digest = row[schemas[table][0].index("sha256")]
                    cached = index.execute("SELECT parts FROM files WHERE hash=?", (digest,)).fetchone()
                    if cached:
                        ref = [digest, json.loads(cached[0])]
                    elif encode:
                        folder = (self.root / "object_documents" / "files").resolve()
                        relative = Path(row[schemas[table][0].index("relative_path")])
                        if (
                            relative.drive
                            or relative.root
                            or len(relative.parts) != 2
                            or relative.parts[0] != "files"
                        ):
                            raise ValueError("Некорректный путь к вложению объекта.")
                        path = (folder.parent / relative).resolve()
                        if path.parent != folder or path.stem != digest or path.suffix not in FILE_SUFFIXES:
                            raise ValueError("Некорректный путь к вложению объекта.")
                        ref = self.encode_path(index, path)
                        if ref[0] != digest:
                            raise ValueError("Контрольная сумма вложения объекта не совпала.")
                    else:
                        raise ValueError("Локальные документы обновлены. Синхронизация повторится.")
                    row.append({"attachment": ref})
                records[key] = row
        return records, schemas

    def apply_sql(self, db, index, name, local, target, schemas):
        changes = delta(local, target)
        incoming = {}
        for key, row in changes.items():
            if row is None:
                continue
            table, *pk = json.loads(key)
            cols, keys = schemas[table]
            values = list(row)
            if table == "files":
                ref = values.pop()["attachment"]
                if ref[0] != values[cols.index("sha256")]:
                    raise ValueError("Неверная ссылка на файл объекта.")
                index.execute("INSERT OR REPLACE INTO files VALUES(?,?)", (ref[0], compact(ref[1])))
            if len(values) != len(cols) or pk != [values[i] for i in keys]:
                raise ValueError("Формат записи профиля отличается.")
            for i, value in enumerate(values):
                if isinstance(value, dict):
                    if table not in ("movements", "mail", "invoice_pdf") or cols[i] != "pdf":
                        raise ValueError("Неизвестный тип вложения.")
                    ref = value["binary"]
                    values[i] = self.download(ref)
                    index.execute("INSERT OR REPLACE INTO files VALUES(?,?)", (ref[0], compact(ref[1])))
            incoming[key] = values
        db.execute("BEGIN IMMEDIATE")
        if self.capture_sql(db, index, name, False)[0] != local:
            raise ValueError("Записи изменились во время синхронизации. Повторяем при следующем обмене.")
        db.execute("PRAGMA defer_foreign_keys=ON")
        # Remove deleted children before their parents.
        for table in reversed(SQL_DOMAINS[name][1]):
            cols, keys = schemas[table]
            where = " AND ".join(f'"{cols[i]}"=?' for i in keys)
            for key in changes:
                t, *pk = json.loads(key)
                if t == table and key in local and key not in target:
                    db.execute(f'DELETE FROM "{table}" WHERE {where}', pk)
        for table in SQL_DOMAINS[name][1]:
            cols, keys = schemas[table]
            where = " AND ".join(f'"{cols[i]}"=?' for i in keys)
            entries = [(key, values) for key, values in incoming.items() if json.loads(key)[0] == table]
            if table == "offer_plans":
                entries.sort(key=lambda item: item[1][-1])
            for key, values in entries:
                pk = json.loads(key)[1:]
                if key in local:
                    assignments = ",".join(f'"{c}"=?' for c in cols)
                    db.execute(f'UPDATE "{table}" SET {assignments} WHERE {where}', [*values, *pk])
                else:
                    db.execute(f'INSERT INTO "{table}" VALUES({",".join("?" for _ in cols)})', values)
        if (
            name == "decisions"
            and db.execute(
                "SELECT 1 FROM decisions a JOIN decisions b ON a.employee=b.employee "
                "AND a.rowid<b.rowid AND a.start<=b.end AND b.start<=a.end LIMIT 1"
            ).fetchone()
        ):
            raise ValueError("Периоды переноса часов с двух компьютеров пересекаются.")
        db.commit()

    def json_records(self, name):
        path = self.root / JSON_FILES[name]
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if name == "schedules":
            from payroll_auto import validate_settings

            return {
                compact([e["employee"], e["effective_from"]]): [e]
                for e in validate_settings(data)["schedules"]
            }
        return {key: [v] for key, v in data.items()}

    def sync(self):
        versions = self.http("GET", "").json()
        changed = set()
        errors = []
        with self.state() as index:
            cursor = index.execute("SELECT version FROM archive_cursor WHERE name='purges'").fetchone()
            last_purge = cursor[0] if cursor else 0
            if versions.get("report_purges", 0) > last_purge:
                forgotten = set(self.http("GET", f"/purges/{last_purge}").json())
                index.executemany("DELETE FROM chunks WHERE hash=?", ((key,) for key in forgotten))
                for digest, parts in index.execute("SELECT hash,parts FROM files").fetchall():
                    if forgotten.intersection(json.loads(parts)):
                        index.execute("DELETE FROM files WHERE hash=?", (digest,))
                        index.execute("DELETE FROM scanned WHERE hash=?", (digest,))
                index.execute("INSERT OR REPLACE INTO archive_cursor VALUES('purges',?)", (versions["report_purges"],))
                index.commit()
            for name in LABELS:
                try:
                    if self.sync_domain(index, name, versions.get(name, 0)):
                        changed.add(name)
                    index.commit()
                except (
                    ValueError,
                    KeyError,
                    TypeError,
                    OSError,
                    sqlite3.Error,
                    RuntimeError,
                    requests.RequestException,
                ) as exc:
                    index.rollback()
                    errors.append(f"{LABELS[name]}: {exc}")
        return changed, errors

    def sync_domain(self, index, name, version):
        row = index.execute("SELECT version,records FROM state WHERE name=?", (name,)).fetchone()
        known, base = (row[0], json.loads(row[1])) if row else (0, {})
        remote = base
        needs_blocked = name == "reports" and version and not index.execute(
            "SELECT 1 FROM archive_cursor WHERE name='reports'").fetchone()
        if known != version or needs_blocked:
            response = self.http("GET", "/sets/" + name).json()
            version, remote = response["version"], response["records"]
            if name == "reports":
                index.execute("DELETE FROM blocked_reports")
                index.executemany("INSERT INTO blocked_reports VALUES(?)", ((k,) for k in response.get("blocked", [])))
                if "blocked" in response:
                    index.execute("INSERT OR REPLACE INTO archive_cursor VALUES('reports',?)", (version,))
            if known > version:
                raise ValueError("На сервере более ранняя версия. Локальные данные сохранены.")
        if name in SQL_DOMAINS:
            with closing(self.database(name)) as db:
                db.execute("BEGIN")
                local, schemas = self.capture_sql(db, index, name, True)
                db.rollback()
                target = merge(base, local, remote, name)
                if target != local:
                    self.apply_sql(db, index, name, local, target, schemas)
        elif name in JSON_FILES:
            with LOCK:
                local = self.json_records(name)
                target = merge(base, local, remote, name)
                if local != target:
                    if name == "schedules":
                        from payroll_auto import validate_settings

                        data = validate_settings({"version": 1, "schedules": [v[0] for v in target.values()]})
                    else:
                        data = {key: v[0] for key, v in target.items()}
                    atomic_write(self.root / JSON_FILES[name], compact(data).encode())
        else:
            # Reports are an archive. Removing a local download never deletes a shared report.
            blocked = {r[0] for r in index.execute("SELECT key FROM blocked_reports")}
            local = dict(remote)
            if self.reports.is_dir():
                for path in self.reports.rglob("*"):
                    if (
                        path.is_file()
                        and path.suffix.lower() in (".pdf", ".png")
                        and path.resolve().is_relative_to(self.reports.resolve())
                    ):
                        name_on_disk = path.relative_to(self.reports).as_posix()
                        if blocked:
                            stat = path.stat()
                            cached = index.execute("SELECT hash FROM scanned WHERE path=? AND size=? AND mtime=?",
                                                   (str(path), stat.st_size, stat.st_mtime_ns)).fetchone()
                            digest = cached[0] if cached else sha(path.read_bytes())
                            if compact([name_on_disk, digest]) in blocked:
                                continue
                        ref = self.encode_path(index, path)
                        local[compact([name_on_disk, ref[0]])] = ref
            target = local
        changes = delta(remote, target)
        # Persist the observed remote baseline before publishing. Retrying an accepted
        # request after a lost response converges without adding a second operation.
        if known != version or not row:
            index.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)", (name, version, compact(remote)))
            index.commit()
        if changes:
            version = self.http("PUT", "/sets/" + name, json={"version": version, "changes": changes}).json()[
                "version"
            ]
            index.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)", (name, version, compact(target)))
        return target != local

    def fetch_object(self, path, digest):
        with self.state() as index:
            row = index.execute("SELECT parts FROM files WHERE hash=?", (digest,)).fetchone()
        if row is None:
            raise FileNotFoundError("Вложение ещё не синхронизировано.")
        atomic_write(path, self.download([digest, json.loads(row[0])]))


def bind_new_profile(database, url, headers):
    """Only an empty profile made by the fresh installer may adopt the authenticated server dataset."""
    database = Path(database).resolve()
    marker = database.parent / "fresh_profile.json"
    if database.exists() or not marker.is_file():
        return
    data = json.loads(marker.read_text(encoding="utf-8-sig"))
    if data.get("profile_type") != "fresh" or Path(data["database"]).resolve() != database:
        raise ValueError("Новый профиль не соответствует ярлыку.")
    response = requests.get(
        url.rstrip("/") + "/api/auth/me", headers=headers, timeout=20, allow_redirects=False
    )
    response.raise_for_status()
    if response.json().get("user", {}).get("role") != "admin":
        raise ValueError("Для подключения рабочего профиля нужен администратор.")
    dataset = response.headers.get(HEADER)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE desktop_fresh_profile(id INTEGER PRIMARY KEY)")
        if dataset:
            db.execute("CREATE TABLE sync_dataset(id INTEGER PRIMARY KEY,dataset_id TEXT NOT NULL)")
            db.execute("INSERT INTO sync_dataset VALUES(1,?)", (dataset,))
