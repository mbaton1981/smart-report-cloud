"""Private project albums and explicitly selected website photographs."""
import hashlib
import hmac
import re
import secrets
import shutil
from contextlib import closing
from io import BytesIO
from pathlib import Path

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for
from PIL import Image, ImageOps, UnidentifiedImageError

STAGES = {"before": "До", "during": "В процессе", "after": "После"}
SERVICES = {
    "badrum": "Ванные комнаты", "kok": "Кухни", "altan": "Террасы",
    "tillbyggnad": "Пристройки", "nybyggnation": "Новое строительство и дома",
    "totalrenovering": "Комплексный ремонт", "ovrigt": "Другие проекты",
}
# Suggestions are based on the private name only. Never copy it into a public field.
KEYWORDS = {
    "badrum": r"badrum\w*|bathrooms?|våtrum\w*|ванн\w*|сануз\w*",
    "kok": r"kök\w*|koksrenovering|kitchen\w*|кухн\w*",
    "altan": r"altan\w*|terrass\w*|terrace\w*|террас\w*",
    "tillbyggnad": r"tillbygg\w*|utbygg\w*|extension|ext|пристрой\w*",
    "nybyggnation": r"nybygg\w*|nytt hus|ny villa|husbygge|new build|new house|строительство дома|новый дом",
    "totalrenovering": r"totalrenov\w*|helrenov\w*|full renovation|комплексный ремонт",
}
SWEDISH = {
    "badrum": "badrumsrenoveringen", "kok": "köksrenoveringen", "altan": "altanprojektet",
    "tillbyggnad": "tillbyggnaden", "nybyggnation": "nybyggnationen",
    "totalrenovering": "totalrenoveringen", "ovrigt": "projektet",
}


def category_suggestion(name):
    matches = [key for key, pattern in KEYWORDS.items() if re.search(r"\b(?:" + pattern + r")\b", name, re.I)]
    return matches[0] if len(matches) == 1 else ""


def ensure_publications(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS portfolio_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT, object_id INTEGER NOT NULL REFERENCES meta_objects(id),
        title TEXT NOT NULL, service TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', cover_id INTEGER)""")
    cursor.execute("CREATE INDEX IF NOT EXISTS portfolio_object ON portfolio_entries(object_id)")
    cursor.execute("""CREATE TABLE IF NOT EXISTS portfolio_pictures (
        entry_id INTEGER NOT NULL REFERENCES portfolio_entries(id) ON DELETE CASCADE,
        photo_id INTEGER NOT NULL REFERENCES project_photos(id) ON DELETE CASCADE,
        PRIMARY KEY(entry_id,photo_id))""")
    cursor.execute("CREATE INDEX IF NOT EXISTS portfolio_photo ON portfolio_pictures(photo_id)")
    # Migrate only the previous explicit selection. Do not copy images, or mix entries on restart.
    legacy = cursor.execute("""SELECT object_id, title, service FROM project_albums a
        WHERE title<>'' AND NOT EXISTS (SELECT 1 FROM portfolio_entries e WHERE e.object_id=a.object_id)
        AND EXISTS (SELECT 1 FROM project_photos p WHERE p.object_id=a.object_id AND p.published=1)""").fetchall()
    for object_id, title, service in legacy:
        if service not in SERVICES:
            continue
        key = cursor.execute("INSERT INTO portfolio_entries(object_id,title,service) VALUES (?,?,?)",
                             (object_id, title, service)).lastrowid
        cursor.execute("""INSERT INTO portfolio_pictures(entry_id,photo_id)
                          SELECT ?,id FROM project_photos WHERE object_id=? AND published=1""", (key, object_id))


def visible_cards_sql(services):
    placeholders = ",".join("?" for _ in services)
    return f"""WITH visible AS (
        SELECT e.id,e.object_id,e.service,e.title,e.description,e.cover_id,p.id AS photo,p.stage
        FROM portfolio_entries e JOIN portfolio_pictures m ON e.id=m.entry_id
        JOIN project_photos p ON p.id=m.photo_id AND p.object_id=e.object_id
        WHERE e.service IN ({placeholders}) AND p.published=1
    ), homepage AS (
        SELECT MAX(id) AS id FROM visible GROUP BY service ORDER BY MAX(id) DESC LIMIT 3
    ) """


def publication_summary(db, oid):
    # Rank across the whole site first, then return only this object's cards.
    sql = visible_cards_sql(SERVICES) + """
        SELECT DISTINCT id, title, service, id IN (SELECT id FROM homepage) AS featured
        FROM visible WHERE object_id=? ORDER BY featured DESC, id DESC"""
    return [dict(id=r["id"], title=r["title"], category=SERVICES[r["service"]],
                 on_homepage=bool(r["featured"])) for r in db.execute(sql, (*SERVICES, oid))]


def portfolio_state(db, item):
    oid = item["id"]
    row = db.execute("SELECT revision FROM project_albums WHERE object_id=?", (oid,)).fetchone()
    entries = {}
    for entry in db.execute("""SELECT e.id,e.title,e.service,e.description,e.cover_id,p.id AS photo
        FROM portfolio_entries e JOIN portfolio_pictures m ON e.id=m.entry_id
        JOIN project_photos p ON p.id=m.photo_id AND p.object_id=e.object_id
        WHERE e.object_id=? ORDER BY e.id,p.id""", (oid,)):
        card = entries.setdefault(entry["id"], dict(id=entry["id"], title=entry["title"], service=entry["service"],
                                                      description=entry["description"], cover=entry["cover_id"], photos=[]))
        card["photos"].append(entry["photo"])
    placement = {entry["id"]: entry["on_homepage"] for entry in publication_summary(db, oid)}
    for key, card in entries.items():
        card["on_homepage"] = placement.get(key, False)
    return dict(revision=row[0] if row else 0, entries=list(entries.values()),
                photos=[dict(r) for r in db.execute("SELECT id,stage FROM project_photos WHERE object_id=? ORDER BY id", (oid,))],
                suggestion=category_suggestion(item["name"]), services=SERVICES,
                descriptions={key: f"Bilder från {noun}." for key, noun in SWEDISH.items()})


def save_publication(db, oid, values, photo_ids):
    """Update one card and the union of public image permissions in the same transaction."""
    selected = {str(key) for key in photo_ids}
    key = values.get("publication")
    title = values.get("title", "").strip()
    description = values.get("description", "").strip()
    service = values.get("service", "")
    cover = values.get("cover", "")
    action = values.get("action", "publish")
    existing = [str(r[0]) for r in db.execute("SELECT id FROM portfolio_entries WHERE object_id=?", (oid,))]
    if key is None:  # Pre-upgrade web form, valid only for a single legacy card.
        if len(existing) > 1:
            abort(409)
        key = existing[0] if existing else "new"
        if not selected:
            action = "withdraw"
    if key != "new" and key not in existing:
        abort(409)
    if action not in ("publish", "withdraw") or (action == "withdraw" and key == "new"):
        abort(400)
    if action == "publish":
        allowed = {str(r[0]) for r in db.execute("SELECT id FROM project_photos WHERE object_id=?", (oid,))}
        if (not selected or selected - allowed or not title or len(title) > 100 or
                len(description) > 600 or service not in SERVICES or (cover and cover not in selected)):
            abort(400, "Проверьте название, раздел, обложку и выбранные фотографии.")
    db.execute("INSERT OR IGNORE INTO project_albums(object_id) VALUES (?)", (oid,))
    if not db.execute("UPDATE project_albums SET revision=revision+1 WHERE object_id=? AND revision=?",
                      (oid, values.get("revision"))).rowcount:
        abort(409, "Выбор изменился на другом устройстве. Откройте альбом заново.")
    if key != "new":
        db.execute("DELETE FROM portfolio_pictures WHERE entry_id=?", (key,))
    if action == "withdraw":
        db.execute("DELETE FROM portfolio_entries WHERE object_id=? AND id=?", (oid, key))
        key = None
    else:
        fields = (title, service, description, cover or None, oid)
        if key == "new":
            key = db.execute("""INSERT INTO portfolio_entries(title,service,description,cover_id,object_id)
                                VALUES (?,?,?,?,?)""", fields).lastrowid
        else:
            db.execute("""UPDATE portfolio_entries SET title=?,service=?,description=?,cover_id=?
                          WHERE object_id=? AND id=?""", (*fields, key))
        db.executemany("INSERT INTO portfolio_pictures(entry_id,photo_id) VALUES (?,?)",
                       [(key, photo_id) for photo_id in selected])
    db.execute("""UPDATE project_photos SET published=EXISTS(
        SELECT 1 FROM portfolio_pictures m JOIN portfolio_entries e ON e.id=m.entry_id
        WHERE m.photo_id=project_photos.id AND e.object_id=project_photos.object_id)
        WHERE object_id=?""", (oid,))
    return key


def attach_photo_files(cursor):
    database = next(row[2] for row in cursor.execute("PRAGMA database_list") if row[1] == "main")
    media = str(Path(database).with_suffix(".project-photos.sqlite3")) if database else ":memory:"
    cursor.execute("ATTACH DATABASE ? AS photo_files", (media,))
    return Path(database).parent


def ensure_photo_schema(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS project_albums (
        object_id INTEGER PRIMARY KEY REFERENCES meta_objects(id),
        title TEXT NOT NULL DEFAULT '', service TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 0)""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS project_photos (
        id INTEGER PRIMARY KEY AUTOINCREMENT, object_id INTEGER NOT NULL REFERENCES meta_objects(id),
        stage TEXT NOT NULL CHECK(stage IN ('before','during','after')), digest TEXT NOT NULL,
        published INTEGER NOT NULL DEFAULT 0,
        UNIQUE(object_id,stage,digest))""")
    ensure_publications(cursor)
    attach_photo_files(cursor)
    cursor.execute("""CREATE TABLE IF NOT EXISTS photo_files.images (
        digest TEXT PRIMARY KEY, image BLOB NOT NULL, thumbnail BLOB NOT NULL)""")


def prepare_photo(file):
    try:
        with Image.open(file.stream, formats=("JPEG", "PNG", "WEBP")) as original:
            if original.width * original.height > 55_000_000 or getattr(original, "is_animated", False):
                raise ValueError
            original.draft("RGB", (2400, 2400))
            original.thumbnail((2200, 2200))
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.info.clear()
            large = BytesIO()
            image.save(large, "JPEG", quality=86, optimize=True)
            image.thumbnail((480, 480))
            small = BytesIO()
            image.save(small, "JPEG", quality=78)
            return large.getvalue(), small.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, UnidentifiedImageError):
        raise ValueError("Выберите фотографию JPEG, PNG или WebP до 55 мегапикселей.") from None


def register_project_photos(app, connect, parse_object, legacy_service_type, desktop_admin=None):
    bp = Blueprint("photos", __name__, url_prefix="/my-projects")

    @bp.before_request
    def authorize():
        if request.endpoint in {"photos.public_gallery", "photos.public_image"}:
            return
        if not session.get("user_id") or session.get("role") != "admin":
            return redirect("/?open=photos") if request.method == "GET" else abort(403)
        if request.method == "POST":
            if request.content_length and request.content_length > 24 * 1024 * 1024:
                abort(413, "Слишком много фотографий за раз. Загрузите их небольшими группами.")
            token = session.get("photo_token")
            if not token or not hmac.compare_digest(token.encode(), request.form.get("token", "").encode()):
                abort(403)

    @bp.after_request
    def cache_policy(response):
        if request.endpoint in {"photos.public_gallery", "photos.public_image"}:
            response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Cache-Control"] = "no-store"
        return response

    def project(row):
        name, mark, company = parse_object(row["name"])
        mark = row["markning"] or mark
        if row["service_type"] or legacy_service_type(name, mark):
            return None
        return dict(id=row["id"], name=name, mark=mark, company=row["company"] or company, active=row["is_active"])

    def get_project(db, object_id):
        row = db.execute("SELECT * FROM meta_objects WHERE id=?", (object_id,)).fetchone()
        return (row and project(row)) or abort(404)

    @bp.get("/")
    def projects():
        with closing(connect()) as db:
            rows = db.execute("""SELECT o.* FROM meta_objects o WHERE o.is_active=1
                OR EXISTS (SELECT 1 FROM project_photos p WHERE p.object_id=o.id)
                ORDER BY o.is_active DESC, o.company COLLATE NOCASE, o.name COLLATE NOCASE""")
            items = [item for row in rows if (item := project(row))]
        return render_template("project_photos.html", projects=items)

    @bp.get("/<int:object_id>")
    def album(object_id):
        stage = request.args.get("stage", "before")
        if stage not in STAGES:
            abort(404)
        with closing(connect()) as db:
            item = get_project(db, object_id)
            db.execute("BEGIN")
            pictures = db.execute("SELECT id,stage,published FROM project_photos WHERE object_id=? ORDER BY id", (object_id,)).fetchall()
            state = portfolio_state(db, item)
        entries = state["entries"]
        target = request.args.get("publication")
        if target is None:
            current = entries[0] if entries else None
        else:
            current = next((e for e in entries if str(e["id"]) == target), None)
            if not current and target != "new":
                abort(404)
        return render_template("project_photos.html", item=item, pictures=pictures, state=state, current=current,
                               stages=STAGES, services=SERVICES, stage=stage, manage=request.args.get("website")=="1",
                               token=session.setdefault("photo_token", secrets.token_hex(24)))

    @bp.post("/<int:object_id>/upload")
    def upload(object_id):
        stage = request.form.get("stage")
        if stage not in STAGES:
            abort(400)
        files = [file for file in request.files.getlist("images") if file.filename]
        with closing(connect()) as db:
            if not get_project(db, object_id)["active"]:
                abort(409)
            try:
                if not 1 <= len(files) <= 8:
                    raise ValueError("Выберите от одной до восьми фотографий.")
                prepared = [prepare_photo(file) for file in files]
                count = 0
                directory = attach_photo_files(db.cursor())
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    upload_bytes = sum(len(image) + len(thumb) for image, thumb in prepared)
                    if shutil.disk_usage(directory).free < 64 * 1024**2 + 2 * upload_bytes:
                        raise ValueError("На сервере мало свободного места для фотографий.")
                    for image, thumb in prepared:
                        digest = hashlib.sha256(image).hexdigest()
                        db.execute("INSERT OR IGNORE INTO photo_files.images VALUES (?,?,?)", (digest, image, thumb))
                        count += db.execute("""INSERT INTO project_photos(object_id,stage,digest)
                            VALUES (?,?,?) ON CONFLICT(object_id,stage,digest) DO NOTHING""",
                            (object_id, stage, digest)).rowcount
                flash(f"Добавлено фотографий: {count}.")
            except ValueError as error:
                flash(str(error))
        return redirect(url_for("photos.album", object_id=object_id, stage=stage), 303)

    @bp.post("/<int:object_id>/photos/<int:photo_id>/delete")
    def delete_photo(object_id, photo_id):
        with closing(connect()) as db, db:
            attach_photo_files(db.cursor())
            db.execute("BEGIN IMMEDIATE")
            get_project(db, object_id)
            photo = db.execute("SELECT digest,stage FROM project_photos WHERE object_id=? AND id=?",
                               (object_id, photo_id)).fetchone()
            if photo is None:
                abort(404)
            db.execute("DELETE FROM portfolio_pictures WHERE photo_id=?", (photo_id,))
            db.execute("UPDATE portfolio_entries SET cover_id=NULL WHERE object_id=? AND cover_id=?", (object_id, photo_id))
            db.execute("""DELETE FROM portfolio_entries WHERE object_id=? AND NOT EXISTS
                          (SELECT 1 FROM portfolio_pictures WHERE entry_id=portfolio_entries.id)""", (object_id,))
            db.execute("DELETE FROM project_photos WHERE object_id=? AND id=?", (object_id, photo_id))
            db.execute("""DELETE FROM photo_files.images WHERE digest=? AND NOT EXISTS
                       (SELECT 1 FROM project_photos WHERE digest=?)""", (photo["digest"], photo["digest"]))
            db.execute("UPDATE project_albums SET revision=revision+1 WHERE object_id=?", (object_id,))
        flash("Фото удалено.")
        return redirect(url_for("photos.album", object_id=object_id, stage=photo["stage"]), 303)

    @bp.post("/<int:object_id>/website")
    def website(object_id):
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            get_project(db, object_id)
            key = save_publication(db, object_id, request.form, request.form.getlist("picture"))
        flash("Карточка сохранена для сайта." if key else "Карточка снята с публикации. Фото остались в альбоме.")
        return redirect(url_for("photos.album", object_id=object_id, website=1, publication=key), 303)

    @app.route("/api/project-photos/website", methods=["GET", "POST"])
    def desktop_website():
        if not desktop_admin or not desktop_admin():
            abort(403)
        sync_id = request.args.get("sync_id")
        server_id = request.args.get("server_id", type=int)
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if request.method == "POST" else "BEGIN")
            row = db.execute("SELECT * FROM meta_objects WHERE sync_id=?", (sync_id,)).fetchone() if sync_id else None
            if row is None and server_id:
                row = db.execute("SELECT * FROM meta_objects WHERE id=?", (server_id,)).fetchone()
            if not row or not (item := project(row)):
                abort(404)
            if (server_id and server_id != item["id"]) or (sync_id and row["sync_id"] and sync_id != row["sync_id"]):
                abort(409)
            if request.method == "POST":
                values = request.get_json()
                if (not isinstance(values, dict) or not isinstance(values.get("photos"), list)
                        or any(type(i) is not int for i in values["photos"])
                        or type(values.get("revision")) is not int
                        or not all(isinstance(values.get(k, ""), str) for k in
                                   ("title", "description", "service", "cover", "publication", "action"))
                        or not values.get("publication") or not values.get("action")):
                    abort(400)
                key = save_publication(db, item["id"], values, values["photos"])
                return jsonify(saved=key, ok=True), {"Cache-Control": "no-store"}
            return jsonify(portfolio_state(db, item)), {"Cache-Control": "no-store"}

    def image_response(photo_id, public):
        column = "thumbnail" if request.args.get("size") == "small" else "image"
        query = f"SELECT {column} FROM project_photos JOIN photo_files.images USING(digest) WHERE id=?"
        if public:
            query += """ AND published=1 AND EXISTS(SELECT 1 FROM portfolio_pictures m
                JOIN portfolio_entries e ON e.id=m.entry_id WHERE m.photo_id=project_photos.id
                AND e.object_id=project_photos.object_id)"""
        with closing(connect()) as db:
            attach_photo_files(db.cursor())
            row = db.execute(query, (photo_id,)).fetchone()
        return Response(row[0], mimetype="image/jpeg") if row else abort(404)

    @bp.get("/photo/<int:photo_id>")
    def private_image(photo_id):
        return image_response(photo_id, False)

    @bp.get("/gallery/photo/<int:photo_id>")
    def public_image(photo_id):
        return image_response(photo_id, True)

    @bp.get("/gallery/<service>")
    def public_gallery(service):
        latest = service == "latest"
        if not latest and service not in SERVICES:
            abort(404)
        services = tuple(SERVICES) if latest else (service,)
        query = visible_cards_sql(services) + "SELECT * FROM visible"
        if latest:
            # Entry IDs follow publication order. Edits keep their place. Limit cards, not photos.
            query += " WHERE id IN (SELECT id FROM homepage) ORDER BY id DESC,photo"
        else:
            query += " ORDER BY object_id DESC,id,photo"
        with closing(connect()) as db:
            albums = {}
            for row in db.execute(query, services):
                entry = albums.setdefault(row["id"], {"title": row["title"], "photos": []})
                if latest:
                    entry["service"] = row["service"]
                path = url_for("photos.public_image", photo_id=row["photo"])
                entry["photos"].append({"stage": row["stage"], "url": path})
                if row["description"]:
                    entry["description"] = row["description"]
                if row["photo"] == row["cover_id"]:
                    entry["cover"] = path
        return jsonify(list(albums.values()))

    app.register_blueprint(bp)

    @app.get("/api/project-photos")
    def desktop_project_album():
        if not desktop_admin or not desktop_admin():
            abort(403)
        sync_id = request.args.get("sync_id")
        object_id = request.args.get("server_id", type=int)
        stage = request.args.get("stage")
        offset = request.args.get("offset", default=0, type=int)
        if stage not in STAGES or offset < 0:
            abort(400)
        with closing(connect()) as db:
            row = db.execute("SELECT * FROM meta_objects WHERE sync_id=?", (sync_id,)).fetchone() if sync_id else None
            if row is None and object_id:
                row = db.execute("SELECT * FROM meta_objects WHERE id=?", (object_id,)).fetchone()
                if row and sync_id and row["sync_id"] and row["sync_id"] != sync_id:
                    abort(409)
            if not row or not project(row):
                abort(404)
            ids = [r[0] for r in db.execute("""SELECT id FROM project_photos WHERE object_id=? AND stage=?
                ORDER BY id LIMIT 13 OFFSET ?""", (row["id"], stage, offset))]
            result = dict(ids=ids[:12], more=len(ids)>12)
            if request.args.get("publications") == "1":
                result["publications"] = publication_summary(db, row["id"])
        return jsonify(result), {"Cache-Control": "no-store"}

    @app.get("/api/project-photos/<int:photo_id>")
    def desktop_project_image(photo_id):
        if not desktop_admin or not desktop_admin():
            abort(403)
        response = image_response(photo_id, False)
        response.headers["Cache-Control"] = "no-store"
        return response
