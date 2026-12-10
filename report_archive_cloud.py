"""Shared report archive, recoverable removals and reference-aware storage cleanup."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from flask import abort, jsonify, request


RETENTION = 30 * 24 * 3600


def schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS report_trash(
            key TEXT PRIMARY KEY, removed INTEGER NOT NULL, ref TEXT);
        CREATE INDEX IF NOT EXISTS report_trash_expiry ON report_trash(removed) WHERE ref IS NOT NULL;
        CREATE TABLE IF NOT EXISTS report_gc(digest TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS report_purges(id INTEGER PRIMARY KEY AUTOINCREMENT, digest TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS report_gc_check(next_run INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS report_dates(key TEXT PRIMARY KEY, saved INTEGER NOT NULL);
    """)


def snapshot(db):
    row = db.execute("SELECT version,content FROM desktop_profile_sets WHERE name='reports'").fetchone()
    return (row[0], json.loads(row[1])) if row else (0, {})


def write_snapshot(db, version, records):
    db.execute("INSERT OR REPLACE INTO desktop_profile_sets VALUES('reports',?,?)",
               (version + 1, json.dumps(records, ensure_ascii=False)))


def references(db):
    """Files linked from any shared domain also retain every one of their chunks."""
    for name, content in db.execute("SELECT name,content FROM desktop_profile_sets"):
        for row in json.loads(content).values():
            if name == "reports":
                yield name, row
            else:
                for field in row:
                    if isinstance(field, dict):
                        for tag in ("attachment", "binary"):
                            if tag in field:
                                yield name, field[tag]


def retained_parts(db):
    keys = {key for _, ref in references(db) for key in ref[1]}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='report_trash'").fetchone():
        for (ref,) in db.execute("SELECT ref FROM report_trash WHERE ref IS NOT NULL"):
            keys.update(json.loads(ref)[1])
    return keys


def maintenance(db):
    cutoff = int(time.time()) - RETENTION
    due = db.execute("SELECT 1 FROM report_trash WHERE ref IS NOT NULL AND removed<=? LIMIT 1", (cutoff,)).fetchone()
    retry = db.execute("SELECT 1 FROM report_gc WHERE NOT EXISTS "
                       "(SELECT 1 FROM report_gc_check WHERE next_run>?) LIMIT 1", (int(time.time()),)).fetchone()
    if not due and not retry:
        return
    root = Path(db.execute("PRAGMA database_list").fetchone()[2]).parent
    db.execute("BEGIN IMMEDIATE")
    for (ref,) in db.execute("SELECT ref FROM report_trash WHERE ref IS NOT NULL AND removed<=?", (cutoff,)):
        db.executemany("INSERT OR IGNORE INTO report_gc VALUES(?)", ((p,) for p in json.loads(ref)[1]))
    db.execute("UPDATE report_trash SET ref=NULL WHERE removed<=? AND ref IS NOT NULL", (cutoff,))
    live = retained_parts(db)
    db.executemany("DELETE FROM report_gc WHERE digest=?", ((p,) for p in live))
    # Older database snapshots can still be restored while their files are retained.
    for path in (root / "backups").glob("backup_*.db"):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as backup:
            if backup.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_profile_sets'").fetchone():
                live.update(retained_parts(backup))
    for (digest,) in db.execute("SELECT digest FROM report_gc").fetchall():
        if digest in live:
            continue
        if db.execute("SELECT 1 FROM desktop_profile_chunks WHERE digest=?", (digest,)).fetchone():
            db.execute("INSERT INTO report_purges(digest) VALUES(?)", (digest,))
        db.execute("DELETE FROM desktop_profile_chunks WHERE digest=?", (digest,))
    db.commit()
    # Commit the reference removals before unlinking, serialize against chunk uploads.
    db.execute("BEGIN IMMEDIATE")
    for (digest,) in db.execute("SELECT digest FROM report_gc").fetchall():
        if db.execute("SELECT 1 FROM desktop_profile_chunks WHERE digest=?", (digest,)).fetchone():
            continue
        (root / "desktop-profile-chunks" / digest).unlink(missing_ok=True)
        db.execute("DELETE FROM report_gc WHERE digest=?", (digest,))
    db.execute("DELETE FROM report_gc_check")
    db.execute("INSERT INTO report_gc_check VALUES(?)", (int(time.time()) + 3600,))
    db.commit()


def register(app, database, verify_reference):
    @app.get("/api/sync/profile/purges/<int:since>")
    def purged(since):
        with closing(database()) as db:
            return jsonify([r[0] for r in db.execute("SELECT digest FROM report_purges WHERE id>?", (since,))])

    @app.route("/api/sync/profile/archive", methods=["GET", "POST"])
    def report_archive():
        with closing(database()) as db, db:
            maintenance(db)
            db.execute("BEGIN IMMEDIATE" if request.method == "POST" else "BEGIN")
            version, records = snapshot(db)
            protected = {ref[0] for domain, ref in references(db) if domain != "reports"}
            if request.method == "GET":
                sizes = dict(db.execute("SELECT digest,size FROM desktop_profile_chunks"))
                dates = dict(db.execute("SELECT key,saved FROM report_dates"))
                def item(key, ref, removed=None):
                    return dict(key=key, ref=ref, size=sum(sizes[p] for p in ref[1]), saved=dates.get(key),
                                protected=ref[0] in protected, removed=removed)
                items = [item(k, ref) for k, ref in records.items()]
                items.extend(item(k, json.loads(ref), removed) for k, removed, ref in db.execute(
                    "SELECT key,removed,ref FROM report_trash WHERE ref IS NOT NULL"))
                return jsonify(version=version, items=items)
            body = request.get_json()
            if not isinstance(body, dict) or type(body.get("version")) is not int:
                abort(400)
            if body["version"] != version:
                abort(409)
            action = body.get("action")
            keys = body.get("keys", [])
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                abort(400)
            now = int(time.time())
            if action in ("trash", "save"):
                for key in set(keys):
                    if key not in records or records[key][0] in protected:
                        abort(409)
                    ref = records.pop(key)
                    db.execute("INSERT OR REPLACE INTO report_trash VALUES(?,?,?)",
                               (key, now, json.dumps(ref)))
                if action == "save":
                    ref, name = body.get("ref"), body.get("name")
                    if not isinstance(name, str) or not name or len(name)>240 or any(c in name for c in '/\\:') or not name.lower().endswith(".pdf"):
                        abort(400)
                    verify_reference(db, ref)
                    key = json.dumps([name, ref[0]], separators=(",", ":"), ensure_ascii=False)
                    db.execute("DELETE FROM report_trash WHERE key=?", (key,))
                    records[key] = ref
                    db.execute("INSERT OR REPLACE INTO report_dates VALUES(?,?)", (key, now))
            elif action == "restore":
                for key in set(keys):
                    row = db.execute("SELECT ref FROM report_trash WHERE key=?", (key,)).fetchone()
                    if not row or not row[0]:
                        abort(409)
                    records[key] = json.loads(row[0])
                    db.execute("DELETE FROM report_trash WHERE key=?", (key,))
            else:
                abort(400)
            write_snapshot(db, version, records)
            return jsonify(version=version + 1)
