import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from flask import Flask, request
from PIL import Image
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from employee_receipts import ensure_receipts_schema, register_receipts
from payroll_ui import write_payroll_package


class EmployeeReceiptTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        path = Path(self.folder.name) / "test.sqlite"
        def connect():
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            return db
        with closing(connect()) as db, db:
            db.execute("CREATE TABLE meta_employees(id INTEGER PRIMARY KEY,name TEXT)")
            db.executemany("INSERT INTO meta_employees VALUES(?,?)", [(1, "Employee One"), (2, "Employee Two")])
            ensure_receipts_schema(db.cursor())
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        app.secret_key = "isolated-test-only"
        register_receipts(app, connect, lambda cursor: None, lambda: request.headers.get("Authorization") == "Bearer test")
        self.worker, self.other, self.admin = (app.test_client() for _ in range(3))
        for client, employee, role in [(self.worker, 1, "user"), (self.other, 2, "user"), (self.admin, None, "admin")]:
            with client.session_transaction() as state:
                state.update(user_id=employee or 3, employee_id=employee, role=role)
        self.token = lambda client: re.search(rb'name="token" value="([^"]+)', client.get("/employee-receipts").data)[1].decode()
        self.api = "/api/employee-outlays/report?start=2026-11-01&end=2026-11-30"

    def upload(self, token, amount="12,34"):
        photo = BytesIO()
        Image.new("RGB", (200, 400), "white").save(photo, "JPEG")
        photo.seek(0)
        return self.worker.post("/employee-receipts", data=dict(image=(photo, "test.jpg"), token=token,
            employee_id="2", amount=amount, date="2026-10-28", description="Тестовая покупка"))

    def test_owner_review_period_package_and_payment(self):
        self.assertEqual(self.upload("invalid").status_code, 403)
        token = self.token(self.worker)
        self.assertEqual(self.upload(token, "-1").status_code, 400)
        self.assertEqual(self.upload(token).status_code, 303)
        self.assertEqual(self.upload(token).status_code, 303)
        self.assertEqual(self.worker.get("/employee-receipts/1/image").mimetype, "image/jpeg")
        self.assertEqual(self.other.get("/employee-receipts/1/image").status_code, 404)
        self.assertEqual(self.worker.get(self.api).status_code, 403)
        self.assertEqual(self.admin.get(self.api).status_code, 204)
        url = "/employee-receipts/1/review"
        decision = dict(action="approved", month="2026-11", token=token)
        self.assertEqual(self.worker.post(url, data=decision).status_code, 403)
        decision["token"] = self.token(self.admin)
        self.assertEqual(self.admin.post(url, data=decision).status_code, 303)
        self.assertEqual(self.admin.post(url, data=decision).status_code, 409)

        self.assertEqual(self.admin.get(self.api+"&employee=Employee+Two").status_code, 204)
        package = self.admin.get(self.api).data
        self.assertEqual(package, self.worker.get(self.api, headers={"Authorization":"Bearer test"}).data)
        self.assertEqual(package, self.admin.get(self.api).data)
        reader = PdfReader(BytesIO(package))
        self.assertEqual(len(reader.pages), 2)
        self.assertIn("12,34", reader.pages[0].extract_text())
        self.assertIn("Veckor 44–49", reader.pages[0].extract_text())
        self.assertIn("Employee One", reader.pages[0].extract_text())
        self.assertIn("Тестовая покупка", reader.pages[1].extract_text())
        target = Path(self.folder.name) / "payroll.pdf"
        from unittest.mock import patch
        def write_base(path, *_):
            pdf = Canvas(path)
            pdf.drawString(40, 100, "Salary")
            pdf.save()
        with patch("payroll_ui.write_pdf", side_effect=write_base):
            write_payroll_package(target, [1], SimpleNamespace(DEFAULT_FONT="", DEFAULT_FONT_BOLD=""), package)
        self.assertEqual(len(PdfReader(target).pages), 3)
        write_payroll_package(target, [], None, package)
        self.assertEqual(target.read_bytes(), package)
        decision["action"] = "paid"
        self.assertEqual(self.admin.post(url, data=decision).status_code, 303)
        self.assertEqual(self.admin.get(self.api).status_code, 204)
        self.assertEqual(self.admin.post(url, data=decision).status_code, 409)

    def test_scanned_pdf_original_and_all_pages(self):
        source = BytesIO()
        pdf = Canvas(source)
        for line in ("First receipt page", "Second receipt page"):
            pdf.drawString(40, 100, line)
            pdf.showPage()
        pdf.save()
        source.seek(0)
        original = source.getvalue()
        result = self.worker.post("/employee-receipts", data=dict(image=(source, "scan.pdf"),
            token=self.token(self.worker), amount="13.58", date="2026-10-28", description="Inköp"))
        self.assertEqual(result.status_code, 303)
        saved = self.worker.get("/employee-receipts/1/image")
        self.assertEqual(saved.data, original)
        self.assertIn("attachment", saved.headers["Content-Disposition"])
        decision = dict(action="approved", month="2026-11", token=self.token(self.admin))
        self.admin.post("/employee-receipts/1/review", data=decision)
        self.assertEqual(len(PdfReader(BytesIO(self.admin.get(self.api).data)).pages), 3)

    def test_submit_with_only_amount_and_photo(self):
        page = self.worker.get("/employee-receipts").get_data(as_text=True)
        form = page.split('enctype="multipart/form-data">')[1].split('</form>')[0]
        self.assertNotIn('name="description"', form)
        self.assertNotIn('name="date"', form)
        self.assertNotIn('name="month"', form)
        token = self.token(self.worker)
        for index, (amount, formatted) in enumerate([("250", "250,00"), ("25,5", "25,50"), ("12.45", "12,45")], 1):
            with self.subTest(amount=amount):
                photo = BytesIO()
                Image.new("RGB", (20 + index, 30)).save(photo, "PNG")
                photo.seek(0)
                response = self.worker.post("/employee-receipts", data=dict(
                    token=token, amount=amount, image=(photo, "receipt.png")))
                self.assertEqual(response.status_code, 303)
                listing = self.worker.get(response.location).get_data(as_text=True)
                self.assertIn(formatted + " SEK", listing)
                submitted = re.search(r"Отправлен (\d{4}-\d{2}-\d{2})", listing)[1]
                month = submitted[:7]
                self.assertTrue(response.location.endswith("month=" + month))
                approved = self.admin.post(f"/employee-receipts/{index}/review", data=dict(
                    action="approved", month=month, token=self.token(self.admin)))
                self.assertEqual(approved.status_code, 303)
                report = self.admin.get("/api/employee-outlays/report", query_string=dict(start=submitted, end=submitted))
                page_text = PdfReader(BytesIO(report.data)).pages[-1].extract_text()
                self.assertIn("Inskickat " + submitted, page_text)
                self.assertNotIn("Inköpsdatum", page_text)
