import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, Mock

from flask import Flask, request

from company_debts import ledger
from object_records import ObjectRecordStore
from profile_cloud import register_profile_cloud
from profile_sync import ProfileSync, bind_new_profile
from sync_dataset import HEADER, file_dataset


class Session:
    def __init__(self, client):
        self.client = client
        self.calls = []

    def request(self, method, url, **kwargs):
        from urllib.parse import urlsplit

        kwargs.pop("timeout")
        kwargs.pop("allow_redirects")
        self.calls.append((method, url))
        response = self.client.open(urlsplit(url).path, method=method, **kwargs)

        class Reply:
            status_code = response.status_code
            headers = response.headers
            content = response.data
            json = response.get_json

        return Reply()


class ProfileTests(unittest.TestCase):
    def test_idle_client_pulls_rate_without_replaying_its_old_snapshot(self):
        import profile_employee_sync as rates
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE employees(name TEXT PRIMARY KEY,salary_rate REAL,is_active INTEGER)")
            db.execute("INSERT INTO employees VALUES('Worker',200,1)")
            local = lambda: [dict(row) for row in db.execute("SELECT * FROM employees")]
            self.assertFalse(rates.pending(db.cursor(), local()))
            rates.reconciled(db.cursor(), local(), str.casefold)
            remote = [dict(local()[0], salary_rate=210)]
            self.assertFalse(rates.pending(db.cursor(), local()))
            rates.reconciled(db.cursor(), remote, str.casefold)
            self.assertEqual(local()[0]["salary_rate"], 210)
            db.execute("UPDATE employees SET salary_rate=220")
            self.assertEqual(rates.pending(db.cursor(), local())[0]["expected_snapshot"], [210, 1])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        app = Flask(__name__)
        register_profile_cloud(
            app,
            lambda: sqlite3.connect(self.root / "server.sqlite3"),
            lambda: request.headers.get("Authorization") == "Bearer test",
        )
        self.session = Session(app.test_client())
        self.work, self.home = [self.client(name) for name in ("work", "home")]

    def client(self, name):
        folder = self.root / name
        folder.mkdir()
        return ProfileSync(
            folder, folder / "reports", "https://example.test", {"Authorization": "Bearer test"}, self.session
        )

    def run_sync(self, client):
        changed, errors = client.sync()
        self.assertEqual(errors, [])
        return changed

    def test_roundtrip_concurrent_payments_deletion_and_conflict(self):
        def db(client):
            return ledger(client.root / "company-receivables.sqlite3")

        with db(self.work) as conn:
            conn.execute("INSERT INTO accountant_payments VALUES(1,'2026-12-10',2000,'old')")
        self.run_sync(self.work)
        self.assertIn("balance", self.run_sync(self.home))
        with db(self.work) as conn:
            conn.execute("INSERT INTO accountant_payments VALUES(2,'2026-12-10',300,'a')")
        with db(self.home) as conn:
            conn.execute("INSERT INTO accountant_payments VALUES(3,'2026-12-10',400,'b')")
        self.run_sync(self.work)
        self.run_sync(self.home)
        self.run_sync(self.work)
        with db(self.work) as conn:
            self.assertEqual(conn.execute("SELECT SUM(amount) FROM accountant_payments").fetchone()[0], 2700)
            conn.execute("DELETE FROM accountant_payments WHERE id=2")
            conn.execute("UPDATE accountant_payments SET memo='work' WHERE id=1")
        self.run_sync(self.work)
        with db(self.home) as conn:
            conn.execute("UPDATE accountant_payments SET memo='home' WHERE id=1")
        self.assertTrue(self.home.sync()[1])
        with db(self.home) as conn:
            self.assertEqual(
                conn.execute("SELECT memo FROM accountant_payments WHERE id=1").fetchone()[0], "home"
            )
            conn.execute("UPDATE accountant_payments SET memo='work' WHERE id=1")
        self.run_sync(self.home)
        with db(self.home) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM accountant_payments").fetchone()[0], 2)

    def test_files_are_deduplicated_and_downloaded_on_open(self):
        data = b"%PDF-1.7 profile"
        store = ObjectRecordStore(self.work.root / "object_documents")
        source = self.work.root / "demo.pdf"
        source.write_bytes(data)
        with store._connection() as db:
            store._ensure_object(db, "sync:123", "Bathroom", "Test")
            store._store_bytes(db, "sync:123", "doc.pdf", data)
        self.work.reports.mkdir()
        (self.work.reports / "one.pdf").write_bytes(data)
        self.run_sync(self.work)
        self.assertEqual(sum(m == "PUT" and "/chunks/" in url for m, url in self.session.calls), 1)
        self.session.calls.clear()
        self.run_sync(self.home)
        self.assertFalse(any("/chunks/" in url for _, url in self.session.calls))
        home_store = ObjectRecordStore(self.home.root / "object_documents", self.home.fetch_object)
        with home_store._connection() as db:
            self.assertEqual(
                home_store.file_path(
                    *db.execute("SELECT relative_path,sha256 FROM files").fetchone()
                ).read_bytes(),
                data,
            )
        self.session.calls.clear()
        self.run_sync(self.home)
        self.assertFalse(any(m == "PUT" for m, _ in self.session.calls))

    def test_report_trash_restore_expiry_and_stale_workstation(self):
        import time
        from report_archive_cloud import RETENTION
        data = b"disposable test report"
        self.work.reports.mkdir()
        (self.work.reports / "one.pdf").write_bytes(data)
        self.run_sync(self.work)
        self.run_sync(self.home)
        def action(name, key):
            view = self.home.http("GET", "/archive").json()
            self.home.http("POST", "/archive", json={"version":view["version"], "action":name, "keys":[key]})
        item, = self.home.http("GET", "/archive").json()["items"]
        action("trash", item["key"])
        self.run_sync(self.work)
        self.assertEqual(self.work.http("GET","/sets/reports").json()["records"], {})
        action("restore", item["key"])
        self.run_sync(self.work)
        self.assertIn(item["key"], self.work.http("GET","/sets/reports").json()["records"])
        action("trash", item["key"])
        with patch("report_archive_cloud.time.time", return_value=time.time()+RETENTION+10):
            self.run_sync(self.work)
            self.assertEqual(self.work.http("GET","/archive").json()["items"], [])
        self.assertFalse((self.root / "desktop-profile-chunks" / item["ref"][0]).exists())
        (self.work.reports / "two.pdf").write_bytes(data)
        self.run_sync(self.work)
        saved, = self.home.http("GET","/archive").json()["items"]
        self.assertEqual(self.home.download(saved["ref"]), data)

    def test_archived_replacement_is_atomic_and_restorable(self):
        from profile_sync import sha
        self.work.reports.mkdir()
        (self.work.reports / "one.pdf").write_bytes(b"first")
        self.run_sync(self.work)
        view = self.home.http("GET", "/archive").json()
        item, = view["items"]
        second = sha(b"second")
        body = dict(version=view["version"], keys=[item["key"]], action="save",
                    name="one.pdf", ref=[second, [second]])
        with self.assertRaises(RuntimeError):
            self.home.http("POST", "/archive", json=body)
        self.assertIsNone(self.home.http("GET", "/archive").json()["items"][0]["removed"])
        self.home.http("PUT", "/chunks/"+second, data=b"second")
        self.home.http("POST", "/archive", json=body)
        self.run_sync(self.work)
        items = self.work.http("GET", "/archive").json()["items"]
        self.assertEqual([x["ref"][0] for x in items if not x["removed"]], [second])
        self.assertEqual([x["key"] for x in items if x["removed"]], [item["key"]])

    def test_shared_document_is_protected_on_server(self):
        data = b"retained original"
        store = ObjectRecordStore(self.work.root / "object_documents")
        with store._connection() as db:
            store._ensure_object(db, "sync:123", "Bathroom", "Test")
            store._store_bytes(db, "sync:123", "doc.pdf", data)
        self.work.reports.mkdir()
        (self.work.reports / "doc.pdf").write_bytes(data)
        self.run_sync(self.work)
        view = self.home.http("GET","/archive").json()
        item, = view["items"]
        self.assertTrue(item["protected"])
        with self.assertRaisesRegex(RuntimeError, "409"):
            self.home.http("POST","/archive",json=dict(version=view["version"], action="trash", keys=[item["key"]]))

    def test_admin_required_and_stale_write_rejected(self):
        self.home.headers = {}
        with self.assertRaisesRegex(RuntimeError, "403"):
            self.home.sync()
        self.work.http("PUT", "/sets/norms", json={"version": 0, "changes": {"employee": [8]}})
        with self.assertRaisesRegex(RuntimeError, "409"):
            self.work.http("PUT", "/sets/norms", json={"version": 0, "changes": {"employee": [6]}})
        self.run_sync(self.work)
        self.assertEqual(
            json.loads((self.work.root / "payroll-management-norms.json").read_text()), {"employee": 8}
        )

    def test_only_new_profile_inherits_authenticated_dataset(self):
        path = self.root / "home" / "smart_report.db"
        marker = path.parent / "fresh_profile.json"
        marker.write_text(json.dumps({"profile_type": "fresh", "database": str(path)}))
        reply = Mock(headers={HEADER: "company-dataset"})
        reply.json.return_value = {"user": {"role": "admin"}}
        with patch("profile_sync.requests.get", return_value=reply) as get:
            bind_new_profile(path, "https://example.test", {})
            self.assertEqual(file_dataset(path), "company-dataset")
            reply.headers = {HEADER: "another"}
            bind_new_profile(path, "https://example.test", {})
            self.assertEqual(file_dataset(path), "company-dataset")
            get.assert_called_once()

    def test_embedded_receipt_and_payroll_return_home(self):
        with ledger(self.work.root / "company-receivables.sqlite3") as conn:
            conn.execute("INSERT INTO cases(id,name,principal,terms) VALUES(2,'Car',20000,'')")
            conn.execute(
                "INSERT INTO movements VALUES(4,2,'2026-12-10','cost',50,'check','posted','bill.pdf',?,NULL)",
                (b"%PDF-1.7 data",),
            )
        self.run_sync(self.work)
        self.run_sync(self.home)
        with ledger(self.home.root / "company-receivables.sqlite3") as conn:
            self.assertEqual(conn.execute("SELECT pdf FROM movements").fetchone()[0], b"%PDF-1.7 data")
        with closing(self.home.database("decisions")) as conn, conn:
            conn.execute("INSERT INTO decisions VALUES('Worker','2026-11-01','2026-11-30','{}')")
        self.run_sync(self.home)
        self.run_sync(self.work)
        with closing(self.work.database("decisions")) as conn:
            self.assertEqual(conn.execute("SELECT employee FROM decisions").fetchone()[0], "Worker")
