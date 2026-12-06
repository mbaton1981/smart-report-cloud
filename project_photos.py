"""Private project albums and explicitly selected website photographs."""
import hashlib
import hmac
import secrets
import shutil
from contextlib import closing
from io import BytesIO
from pathlib import Path

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for
from PIL import Image, ImageOps, UnidentifiedImageError

STAGES = {"before": "До", "during": "В процессе", "after": "После"}
SERVICES = {"badrum": "Ванные комнаты", "kok": "Кухни", "altan": "Террасы", "nybyggnation": "Новое строительство"}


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
            pictures = db.execute("SELECT id,stage,published FROM project_photos WHERE object_id=? ORDER BY id", (object_id,)).fetchall()
            settings = db.execute("SELECT * FROM project_albums WHERE object_id=?", (object_id,)).fetchone()
        return render_template("project_photos.html", item=item, pictures=pictures, settings=settings,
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
            db.execute("DELETE FROM project_photos WHERE object_id=? AND id=?", (object_id, photo_id))
            db.execute("""DELETE FROM photo_files.images WHERE digest=? AND NOT EXISTS
                       (SELECT 1 FROM project_photos WHERE digest=?)""", (photo["digest"], photo["digest"]))
            db.execute("UPDATE project_albums SET revision=revision+1 WHERE object_id=?", (object_id,))
        flash("Фото удалено.")
        return redirect(url_for("photos.album", object_id=object_id, stage=photo["stage"]), 303)

    @bp.post("/<int:object_id>/website")
    def website(object_id):
        selected = set(request.form.getlist("picture"))
        title = request.form.get("title", "").strip()
        service = request.form.get("service", "")
        with closing(connect()) as db, db:
            get_project(db, object_id)
            db.execute("INSERT OR IGNORE INTO project_albums(object_id) VALUES (?)", (object_id,))
            ids = {str(r[0]) for r in db.execute("SELECT id FROM project_photos WHERE object_id=?", (object_id,))}
            if selected - ids or len(title) > 100 or (selected and (not title or service not in SERVICES)):
                abort(400, "Для публикации укажите название и раздел сайта.")
            if not db.execute("""UPDATE project_albums SET title=?,service=?,revision=revision+1
                WHERE object_id=? AND revision=?""", (title, service, object_id, request.form.get("revision"))).rowcount:
                abort(409, "Выбор изменился на другом устройстве. Откройте альбом заново.")
            db.execute("UPDATE project_photos SET published=0 WHERE object_id=? AND published=1", (object_id,))
            db.executemany("UPDATE project_photos SET published=1 WHERE object_id=? AND id=?",
                           [(object_id, key) for key in selected])
        flash(f"Фотографий для сайта: {len(selected)}.")
        return redirect(url_for("photos.album", object_id=object_id, website=1), 303)

    def image_response(photo_id, public):
        column = "thumbnail" if request.args.get("size") == "small" else "image"
        query = f"SELECT {column} FROM project_photos JOIN photo_files.images USING(digest) WHERE id=?"
        if public:
            query += " AND published=1"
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
        if service not in SERVICES:
            abort(404)
        with closing(connect()) as db:
            rows = db.execute("""SELECT a.object_id,a.title,p.id,p.stage FROM project_albums a
                JOIN project_photos p ON p.object_id=a.object_id
                WHERE a.service=? AND p.published=1 ORDER BY a.object_id DESC,p.id""", (service,))
            albums = {}
            for row in rows:
                entry = albums.setdefault(row["object_id"], {"title": row["title"], "photos": []})
                entry["photos"].append({"stage": row["stage"], "url": url_for("photos.public_image", photo_id=row["id"])})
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
        return jsonify(ids=ids[:12], more=len(ids)>12), {"Cache-Control": "no-store"}

    @app.get("/api/project-photos/<int:photo_id>")
    def desktop_project_image(photo_id):
        if not desktop_admin or not desktop_admin():
            abort(403)
        response = image_response(photo_id, False)
        response.headers["Cache-Control"] = "no-store"
        return response
