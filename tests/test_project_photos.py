import re
import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from flask import Flask, request
from PIL import Image

from project_photos import ensure_photo_schema, register_project_photos


class ProjectPhotosTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "albums.db"

        def connect():
            conn = sqlite3.connect(path)
            conn.row_factory = sqlite3.Row
            return conn

        db = connect()
        with db:
            db.execute("CREATE TABLE meta_objects(id INTEGER PRIMARY KEY,name,markning,company,service_type,is_active)")
            db.execute("INSERT INTO meta_objects VALUES (1,'Private address','p123','Customer',NULL,1)")
            db.execute("INSERT INTO meta_objects VALUES (2,'Leave','','','vacation',1)")
            db.execute("ALTER TABLE meta_objects ADD COLUMN sync_id TEXT")
            db.execute("UPDATE meta_objects SET sync_id='project-one' WHERE id=1")
            ensure_photo_schema(db.cursor())
        db.close()
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        app.secret_key = "isolated-album-test"
        register_project_photos(app, connect, lambda name: (name, "", ""), lambda name, mark: None,
                                desktop_admin=lambda: request.headers.get("Authorization") == "Bearer test-admin")
        self.client = app.test_client()
        self.guest = app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id=1, role="admin")
        page = self.client.get("/my-projects/1")
        self.token = re.search(rb'name="token" value="([^"]+)', page.data)[1].decode()

    def upload(self, stage="before", extra=()):
        data = BytesIO()
        Image.new("RGB", (28, 17), "green").save(data, "JPEG")
        data.seek(0)
        return self.client.post("/my-projects/1/upload", data={
            "token": self.token, "stage": stage, "images": [(data, "customer.jpg"), *extra]})

    def select(self, revision, photos):
        return self.client.post("/my-projects/1/website", data={
            "token": self.token, "service": "badrum", "title": "Badrum", "revision": revision, "picture": photos})

    def test_selective_publication_retry_and_withdrawal(self):
        self.assertEqual(self.upload().status_code, 303)
        self.assertEqual(self.upload().status_code, 303)
        self.assertEqual(self.upload("after").status_code, 303)
        page = self.client.get("/my-projects/1?website=1")
        photos = re.findall(rb'name="picture" value="(\d+)"', page.data)
        self.assertEqual(len(photos), 2)
        key = photos[0].decode()
        url = f"/my-projects/gallery/photo/{key}"
        self.assertEqual(self.guest.get("/my-projects/gallery/badrum").json, [])
        self.assertEqual(self.guest.get(url).status_code, 404)
        self.assertEqual(self.select(0, [key]).status_code, 303)
        self.assertEqual(self.select(0, []).status_code, 409)
        result = self.guest.get("/my-projects/gallery/badrum").json
        self.assertEqual(result, [{"title": "Badrum", "photos": [{"stage": "before", "url": url}]}])
        self.assertEqual(self.guest.get(url+"?size=small").mimetype, "image/jpeg")
        self.assertEqual(self.select(1, []).status_code, 303)
        self.assertEqual(self.guest.get(url).status_code, 404)
        self.assertEqual(self.client.get("/my-projects/photo/"+key).status_code, 200)

    def test_desktop_reads_mobile_album_privately_by_object_and_stage(self):
        self.upload()
        self.upload("after")
        headers = {"Authorization": "Bearer test-admin"}
        album = "/api/project-photos?stage=before"
        self.assertEqual(self.client.get(album + "&sync_id=project-one").status_code, 403)
        result = self.guest.get(album + "&sync_id=project-one", headers=headers).json
        self.assertFalse(result["more"])
        self.assertEqual(len(result["ids"]), 1)
        key = result["ids"][0]
        self.assertEqual(self.guest.get(album + "&server_id=1", headers=headers).json, result)
        self.assertEqual(self.guest.get(album + "&sync_id=other&server_id=1", headers=headers).status_code, 409)
        self.assertEqual(self.guest.get(album + "&server_id=2", headers=headers).status_code, 404)
        self.assertEqual(self.guest.get(album + "&sync_id=project-one&offset=12", headers=headers).json["ids"], [])
        for suffix in ("", "?size=small"):
            path = f"/api/project-photos/{key}{suffix}"
            self.assertEqual(self.guest.get(path).status_code, 403)
            image = self.guest.get(path, headers=headers)
            self.assertEqual(image.mimetype, "image/jpeg")
            self.assertEqual(image.headers["Cache-Control"], "no-store")

    def test_access_catalog_and_atomic_invalid_batch(self):
        self.assertEqual(self.guest.get("/my-projects/1").status_code, 302)
        self.assertEqual(self.guest.post("/my-projects/1/upload").status_code, 403)
        self.assertEqual(self.client.post("/my-projects/1/upload").status_code, 403)
        self.assertNotIn(b"Leave", self.client.get("/my-projects/").data)
        self.assertEqual(self.client.get("/my-projects/2").status_code, 404)
        self.upload(extra=[(BytesIO(b"unreadable"), "bad.jpg")])
        self.assertNotIn(b'name="picture"', self.client.get("/my-projects/1?website=1").data)

    def test_delete_only_selected_copy_and_remove_public_access(self):
        self.upload()
        self.upload("after")
        page = self.client.get("/my-projects/1")
        action = re.search(rb'action="(/my-projects/1/photos/(\d+)/delete)"', page.data)
        path, key = action[1].decode(), action[2].decode()
        self.select(0, [key])
        token = {"token": self.token}
        self.assertEqual(self.guest.post(path, data=token).status_code, 403)
        self.assertEqual(self.client.post(path).status_code, 403)
        self.assertEqual(self.client.post(path.replace("/1/photos", "/2/photos"), data=token).status_code, 404)
        public_url = "/my-projects/gallery/photo/" + key
        self.assertEqual(self.guest.get(public_url).status_code, 200)
        self.assertEqual(self.client.post(path, data=token).location, "/my-projects/1?stage=before")
        self.assertEqual(self.guest.get(public_url).status_code, 404)
        self.assertEqual(self.guest.get("/my-projects/gallery/badrum").json, [])
        self.assertEqual(self.client.get("/my-projects/photo/" + key).status_code, 404)
        self.assertEqual(self.client.post(path, data=token).status_code, 404)
        other = self.client.get("/my-projects/1?stage=after")
        image = re.search(rb'href="(/my-projects/photo/\d+)"', other.data)[1].decode()
        self.assertEqual(self.client.get(image).status_code, 200)
