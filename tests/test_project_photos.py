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
            conn.execute("PRAGMA foreign_keys=ON")
            return conn

        self.connect = connect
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

    api = "/api/project-photos/website?sync_id=project-one&server_id=1"
    auth = {"Authorization": "Bearer test-admin"}

    def publish(self, revision, photos, **options):
        body = dict(title="Nytt hus", description="Ett nytt hus.", service="nybyggnation",
                    publication="new", action="publish", revision=revision, photos=photos)
        body.update(options)
        return self.guest.post(self.api, json=body, headers=self.auth)

    def test_multiple_publications_share_pictures_but_not_approvals_or_titles(self):
        self.upload()
        self.upload("after")
        state = self.guest.get(self.api, headers=self.auth).json
        self.assertEqual(len(state["services"]), 7)
        self.assertEqual(state["entries"], [])
        a, b = [item["id"] for item in state["photos"]]
        key = str(self.publish(0, [a, b], cover=str(b)).json["saved"])
        second = str(self.publish(1, [a], title="Tillbyggnad", service="tillbyggnad").json["saved"])
        self.assertNotEqual(key, second)
        self.assertEqual(self.publish(1, [b], publication=key).status_code, 409)
        gallery = "/my-projects/gallery/"
        house = self.guest.get(gallery + "nybyggnation").json[0]
        self.assertEqual(house["title"], "Nytt hus")
        self.assertEqual(house["description"], "Ett nytt hus.")
        self.assertEqual(house["cover"], house["photos"][1]["url"])
        self.assertNotIn("Private address", str(house))
        self.assertNotIn("Customer", str(house))
        extension = self.guest.get(gallery + "tillbyggnad").json[0]
        self.assertEqual(extension["photos"], house["photos"][:1])
        self.assertEqual(self.select(2, []).status_code, 409)
        self.assertEqual(self.publish(2, [], publication=key, action="withdraw").status_code, 200)
        self.assertEqual(self.guest.get(gallery + "nybyggnation").json, [])
        self.assertEqual(self.guest.get(house["cover"]).status_code, 404)
        public = extension["photos"][0]["url"]
        self.assertEqual(self.guest.get(public).status_code, 200)
        self.assertEqual(self.publish(3, [], publication=second, action="withdraw").status_code, 200)
        self.assertEqual(self.guest.get(public).status_code, 404)
        self.assertEqual(len(self.guest.get(self.api, headers=self.auth).json["photos"]), 2)

    def test_latest_uses_newest_card_per_service_and_preserves_complete_albums(self):
        gallery = "/my-projects/gallery/"
        latest = gallery + "latest"
        for stage in ("before", "during", "after"):
            self.upload(stage)
        a, b, c = [p["id"] for p in self.guest.get(self.api, headers=self.auth).json["photos"]]
        self.assertEqual(self.guest.get(latest).json, [])
        self.assertEqual(self.guest.get(gallery + "unknown").status_code, 404)
        self.assertEqual(self.publish(0, [a], service="latest").status_code, 400)
        # A single object can supply several services, even with shared pictures.
        first = str(self.publish(0, [c]).json["saved"])
        self.publish(1, [b], service="kok", title="Kök")
        self.publish(2, [c], service="badrum", title="Badrum")
        self.publish(3, [a, b], service="tillbyggnad", title="Tillbyggnad")
        last = str(self.publish(4, [a, b, c], service="kok", title="Nytt kök", cover=str(c)).json["saved"])
        self.assertEqual(self.publish(5, [a], publication=first, title="Ändrad").status_code, 200)

        response = self.guest.get(latest)
        self.assertEqual(response.headers["Access-Control-Allow-Origin"], "*")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        cards = response.json
        self.assertEqual([card["service"] for card in cards], ["kok", "tillbyggnad", "badrum"])
        self.assertEqual([card["title"] for card in cards], ["Nytt kök", "Tillbyggnad", "Badrum"])
        self.assertEqual([len(card["photos"]) for card in cards], [3, 2, 1])
        self.assertEqual(cards[0]["cover"], cards[0]["photos"][-1]["url"])
        self.assertEqual(cards[0], dict(self.guest.get(gallery + "kok").json[1], service="kok"))
        self.assertEqual(self.publish(6, [], publication=last, action="withdraw").status_code, 200)
        self.assertEqual([card["title"] for card in self.guest.get(latest).json],
                         ["Tillbyggnad", "Badrum", "Kök"])

    def test_desktop_placement_follows_public_selection_and_is_admin_only(self):
        self.upload("after")
        key = self.guest.get(self.api, headers=self.auth).json["photos"][0]["id"]
        url = "/api/project-photos?stage=before&server_id=1&publications=1"
        self.assertEqual(self.guest.get(url).status_code, 403)
        def summaries():
            return self.guest.get(url, headers=self.auth).json["publications"]
        self.assertEqual(summaries(), [])
        for rev, service in enumerate(("badrum", "kok", "altan", "tillbyggnad", "altan")):
            last = self.publish(rev, [key], title=f"Test {rev}", service=service).json["saved"]
        state = self.guest.get(self.api, headers=self.auth).json
        public = self.guest.get("/my-projects/gallery/latest").json
        self.assertEqual([x["title"] for x in summaries() if x["on_homepage"]],
                         [x["title"] for x in public])
        self.assertEqual([x["title"] for x in state["entries"] if x["on_homepage"]],
                         ["Test 1", "Test 3", "Test 4"])
        self.assertEqual(summaries()[0]["category"], state["services"]["altan"])
        self.assertEqual(len(summaries()), 5)
        self.assertTrue(all("on_homepage" not in album and "id" not in album for album in public))
        self.publish(5, [], publication=str(last), action="withdraw")
        self.assertEqual([x["title"] for x in summaries() if x["on_homepage"]],
                         ["Test 3", "Test 2", "Test 1"])

    def test_latest_filters_nonpublic_photos_before_ranking(self):
        self.upload()
        self.upload("after")
        a, b = [p["id"] for p in self.guest.get(self.api, headers=self.auth).json["photos"]]
        self.publish(0, [a], title="Hus")
        self.publish(1, [b], title="Dolt hus")
        with self.connect() as db:
            db.execute("UPDATE project_photos SET published=0 WHERE id=?", (b,))
            db.execute("INSERT INTO meta_objects VALUES (3,'Other','','',NULL,1,'other')")
            # A stale link must not expose another object's publication or a retired service.
            for oid, service in [(3, "badrum"), (1, "retired")]:
                key = db.execute("INSERT INTO portfolio_entries(object_id,title,service) VALUES (?,'Private',?)",
                                 (oid, service)).lastrowid
                db.execute("INSERT INTO portfolio_pictures VALUES (?,?)", (key, a))
        db.close()
        self.assertEqual(self.guest.get("/my-projects/gallery/latest").json, [{
            "title": "Hus", "description": "Ett nytt hus.", "service": "nybyggnation",
            "photos": [{"stage": "before", "url": f"/my-projects/gallery/photo/{a}"}],
        }])

    def test_legacy_gallery_migrates_once_without_adding_unchecked_pictures(self):
        self.upload()
        self.upload("after")
        with self.connect() as db:
            db.execute("INSERT INTO project_albums VALUES (1,'Badrum','badrum',7)")
            db.execute("UPDATE project_photos SET published=1 WHERE stage='after'")
        db.close()
        for _ in range(2):
            with self.connect() as db:
                ensure_photo_schema(db.cursor())
            db.close()
        state = self.guest.get(self.api, headers=self.auth).json
        self.assertEqual(state["revision"], 7)
        self.assertEqual(len(state["entries"]), 1)
        self.assertEqual(state["entries"][0]["photos"], [state["photos"][1]["id"]])
        self.assertEqual(len(self.guest.get("/my-projects/gallery/badrum").json[0]["photos"]), 1)
        self.assertEqual(self.select(7, []).status_code, 303)
        with self.connect() as db:
            ensure_photo_schema(db.cursor())
        db.close()
        self.assertEqual(self.guest.get("/my-projects/gallery/badrum").json, [])

    def test_web_and_desktop_edit_only_their_own_card_and_handle_deleted_cover(self):
        self.upload()
        self.upload("during")
        a, b = [p["id"] for p in self.guest.get(self.api, headers=self.auth).json["photos"]]
        key = str(self.publish(0, [a, b], cover=str(b)).json["saved"])
        self.assertEqual(self.publish(1, [b], service="ovrigt").status_code, 200)
        web = self.client.get("/my-projects/1?website=1&publication=" + key)
        self.assertIn(b"Nytt hus", web.data)
        self.assertIn(b'name="cover"', web.data)
        self.assertEqual(self.client.post("/my-projects/1/website", data={
            "token": self.token, "service": "totalrenovering", "title": "Hela huset", "picture": [a, b],
            "action": "publish", "description": "Ny text", "revision": 2, "publication": key, "cover": b,
        }).status_code, 303)
        self.assertEqual(len(self.guest.get("/my-projects/gallery/ovrigt").json), 1)
        self.assertEqual(self.client.post(f"/my-projects/1/photos/{b}/delete",
                                          data={"token": self.token}).status_code, 303)
        self.assertEqual(self.guest.get("/my-projects/gallery/ovrigt").json, [])
        report = self.guest.get("/my-projects/gallery/totalrenovering").json[0]
        self.assertNotIn("cover", report)
        self.assertEqual(report["description"], "Ny text")
        self.assertEqual(len(report["photos"]), 1)
        self.assertEqual(self.publish(3, [a], publication=key).status_code, 409)

    def test_prevent_cross_project_selection_and_unauthorised_or_invalid_requests(self):
        self.upload()
        self.upload("after")
        self.assertEqual(self.guest.get(self.api).status_code, 403)
        self.assertEqual(self.client.post(self.api, json={}).status_code, 403)
        self.assertEqual(self.guest.get(self.api.replace("server_id=1", "server_id=2"), headers=self.auth).status_code, 409)
        self.assertEqual(self.publish(0, [1], cover="2").status_code, 400)
        self.assertEqual(self.publish(0, [1], description="a" * 601).status_code, 400)
        self.assertEqual(self.publish(0, [1], service="not-an-option").status_code, 400)
        self.assertEqual(self.publish(0, []).status_code, 400)
        with self.connect() as db:
            db.execute("INSERT INTO meta_objects VALUES (3,'Other','','',NULL,1,'other')")
            db.execute("INSERT INTO project_photos(object_id,stage,digest) VALUES (3,'after','other')")
            db.execute("INSERT INTO portfolio_entries(object_id,title,service) VALUES (3,'Other','kok')")
        db.close()
        self.assertEqual(self.publish(0, [3]).status_code, 400)
        self.assertEqual(self.publish(0, [1], publication="1").status_code, 409)
        self.assertEqual(self.guest.get(self.api, headers=self.auth).json["revision"], 0)

    def test_suggest_category_without_disclosing_private_names(self):
        from project_photos import category_suggestion
        self.assertEqual(category_suggestion("Tillbyggnad privata gatan 4"), "tillbyggnad")
        self.assertEqual(category_suggestion("Nybyggnation av villa"), "nybyggnation")
        self.assertEqual(category_suggestion("Staffan Bathroom"), "badrum")
        self.assertEqual(category_suggestion("Kök och badrum"), "")
        self.assertEqual(category_suggestion("Private address"), "")
