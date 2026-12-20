"""Content-addressed administrator profile data, scoped to the current server database."""

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from contextlib import closing

from flask import Response, abort, jsonify, request
import report_archive_cloud
import margin_settings


DRAFTS = "incoming-drafts"
DOMAINS = {
    DRAFTS,
    margin_settings.DOMAIN,
    "balance",
    "decisions",
    "schedules",
    "norms",
    "objects",
    "reports",
    "accountant-mail",
    "payroll-mail",
}
CHUNK = 2 * 1024 * 1024
HASH = re.compile(r"[a-f0-9]{64}")


def verify_reference(db, ref):
    if not isinstance(ref, list) or len(ref) != 2:
        abort(400)
    digest, parts = ref
    if (
        not isinstance(digest, str)
        or not HASH.fullmatch(digest)
        or not isinstance(parts, list)
        or len(parts) > 50
    ):
        abort(400)
    for key in parts:
        if not isinstance(key, str) or not HASH.fullmatch(key):
            abort(400)
        if not db.execute("SELECT 1 FROM desktop_profile_chunks WHERE digest=?", (key,)).fetchone():
            abort(409, "Не все части документа загружены")


def check_draft(db, key, value, previous):
    if (not HASH.fullmatch(key) or not isinstance(value, list) or not value
            or not isinstance(value[0], dict) or len(value) > 2):
        abort(400)
    if previous == [{"state": "registered"}]:
        abort(409, "Документ уже учтён")
    if value == [{"state": "ignore"}]:
        return
    head = value[0]
    if (set(head) != {"state", "token", "binary", "attachment"}
            or head["state"] not in ("draft", "later")
            or not isinstance(head["token"], str) or not HASH.fullmatch(head["token"])):
        abort(400)
    if len(value) == 2 and (not isinstance(value[1], dict) or set(value[1]) != {"attachment"}):
        abort(400)
    for field in value:
        for tag in ("binary", "attachment"):
            if tag in field:
                verify_reference(db, field[tag])
                if not field[tag][1]:
                    abort(400)
    if head["attachment"][0] != key or (len(value) == 2 and value[1]["attachment"][0] == key):
        abort(400)


def retire_draft(db, old):
    for field in old or ():
        for tag in ("attachment", "binary"):
            if tag in field:
                db.executemany("INSERT OR IGNORE INTO report_gc VALUES(?)",
                               [(part,) for part in field[tag][1]])


def registered_drafts(db, records):
    # Only a confirmed ledger entry can close a shared draft. No client can set this flag.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='expense_document_attachments'").fetchone():
        return []
    return [key for key, record in records.items()
            if record != [{"state": "registered"}] and db.execute(
                "SELECT 1 FROM expense_document_attachments a JOIN expense_documents d ON d.id=a.document_id "
                "WHERE a.file_sha256=? AND d.verification_status='confirmed' AND d.is_deleted=0",
                (key,)).fetchone()]


def close_registered(db):
    row = db.execute("SELECT version,content FROM desktop_profile_sets WHERE name=?", (DRAFTS,)).fetchone()
    if not row:
        return
    records = json.loads(row[1])
    keys = registered_drafts(db, records)
    if keys:
        # A concurrent change to the set wins. Recheck on the next poll.
        with db:
            for key in keys:
                retire_draft(db, records[key])
                records[key] = [{"state": "registered"}]
            db.execute("UPDATE desktop_profile_sets SET content=?,version=version+1 WHERE name=? AND version=?",
                       (json.dumps(records), DRAFTS, row[0]))


def register_profile_cloud(app, connect, admin):
    def database():
        if not admin():
            abort(403)
        db = connect()
        db.executescript("""
            CREATE TABLE IF NOT EXISTS desktop_profile_sets(
                name TEXT PRIMARY KEY, version INTEGER NOT NULL, content TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS desktop_profile_chunks(
                digest TEXT PRIMARY KEY, size INTEGER NOT NULL);
        """)
        report_archive_cloud.schema(db)
        return db

    report_archive_cloud.register(app, database, verify_reference)

    @app.get("/api/sync/profile")
    def profile_versions():
        with closing(database()) as db:
            close_registered(db)
            report_archive_cloud.maintenance(db)
            versions = dict(db.execute("SELECT name,version FROM desktop_profile_sets"))
            versions["report_purges"] = db.execute("SELECT coalesce(max(id),0) FROM report_purges").fetchone()[0]
            versions[margin_settings.CAPABILITY] = 1
            versions["incoming_drafts_v1"] = 1
            return jsonify(versions)

    @app.route("/api/sync/profile/sets/<name>", methods=["GET", "PUT"])
    def profile_set(name):
        if name not in DOMAINS:
            abort(404)
        with closing(database()) as db, db:
            if request.method == "PUT":
                body = request.get_json()
                if not isinstance(body, dict) or type(body.get("version")) is not int:
                    abort(400)
                changes = body.get("changes")
                if not isinstance(changes, dict) or not changes or len(changes) > 25000:
                    abort(400)
                db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT version,content FROM desktop_profile_sets WHERE name=?", (name,)
            ).fetchone()
            version, records = (row[0], json.loads(row[1])) if row else (0, {})
            if request.method == "GET":
                blocked = [r[0] for r in db.execute("SELECT key FROM report_trash")] if name == "reports" else []
                return jsonify(version=version, records=records, blocked=blocked)
            if body["version"] != version:
                return jsonify(error="Данные профиля обновлены на другом компьютере"), 409
            if name == DRAFTS:
                for key, value in changes.items():
                    check_draft(db, key, value, records.get(key))
                for key in registered_drafts(db, changes):
                    retire_draft(db, changes[key])
                    changes[key] = [{"state": "registered"}]
            for key, value in changes.items():
                if name == DRAFTS:
                    retire_draft(db, records.get(key))
                    records[key] = value
                    continue
                if len(key) > 2048:
                    abort(400)
                if name == margin_settings.DOMAIN and value is not None:
                    try:
                        margin_settings.validate_record(key, value)
                    except ValueError:
                        abort(400)
                if value is None:
                    records.pop(key, None)
                elif isinstance(value, list):
                    if name == "reports":
                        if db.execute("SELECT 1 FROM report_trash WHERE key=?", (key,)).fetchone():
                            return jsonify(error="Отчёт снят с архива. Обновите SmartReport."), 409
                        verify_reference(db, value)
                    for field in value:
                        if isinstance(field, dict):
                            for tag in ("binary", "attachment"):
                                if tag in field:
                                    verify_reference(db, field[tag])
                    records[key] = value
                else:
                    abort(400)
            db.execute(
                "INSERT INTO desktop_profile_sets VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET "
                "version=excluded.version,content=excluded.content",
                (name, version + 1, json.dumps(records, ensure_ascii=False)),
            )
            if name == DRAFTS:
                return jsonify(version=version + 1, accepted=changes)
            return jsonify(version=version + 1)

    @app.route("/api/sync/profile/chunks/<digest>", methods=["GET", "PUT"])
    def profile_chunk(digest):
        if not HASH.fullmatch(digest):
            abort(404)
        with closing(database()) as db, db:
            root = Path(db.execute("PRAGMA database_list").fetchone()[2]).parent / "desktop-profile-chunks"
            path = root / digest
            if request.method == "PUT":
                if request.content_length is None or request.content_length > CHUNK:
                    abort(413)
                data = request.get_data()
                if hashlib.sha256(data).hexdigest() != digest:
                    abort(400)
                db.execute("BEGIN IMMEDIATE")
                if not path.is_file():
                    root.mkdir(exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=root, delete=False) as out:
                        tmp = Path(out.name)
                        out.write(data)
                        out.flush()
                        os.fsync(out.fileno())
                    try:
                        tmp.replace(path)
                    finally:
                        tmp.unlink(missing_ok=True)
                db.execute("INSERT OR IGNORE INTO desktop_profile_chunks VALUES(?,?)", (digest, len(data)))
                return "", 204
            if request.method == "HEAD":
                if not db.execute(
                    "SELECT 1 FROM desktop_profile_chunks WHERE digest=?", (digest,)
                ).fetchone():
                    abort(404)
                return "", 200
            row = db.execute("SELECT size FROM desktop_profile_chunks WHERE digest=?", (digest,)).fetchone()
            if row is None or not path.is_file():
                abort(404)
            return Response(
                path.read_bytes(), mimetype="application/octet-stream", headers={"Cache-Control": "no-store"}
            )
