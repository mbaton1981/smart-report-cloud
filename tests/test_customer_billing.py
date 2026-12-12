import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from decimal import Decimal
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

import test_incoming_integration as integration
from customer_billing import allocation_fingerprint, expense_member, prepare_next_invoice, shift_member


class AccountantFilenameTests(unittest.TestCase):
    def test_project_and_month_names(self):
        from accountant_report import accountant_pdf_filename
        obj = {"markning": "p1041", "name": "Tillbyggnad Punschvägen 7 på Storholmen (1:184)"}
        base = "Faktureringsunderlag - p1041 - Tillbyggnad Punschvägen 7 på Storholmen (1-184)"
        self.assertEqual(accountant_pdf_filename(obj, "2026-12-12"),
                         base + " - till och med 2026-12-12.pdf")
        self.assertEqual(accountant_pdf_filename(obj, "2026-11-30", period_start="2026-11-01", draft=True),
                         "Utkast - " + base + " - 2026-11-01 till 2026-11-30.pdf")

    def test_long_name_without_project_code(self):
        from accountant_report import accountant_pdf_filename
        name = accountant_pdf_filename({"name": 'ÅÄÖ\nA<>:"/\\|?*\x01B ' + "工" * 300}, "2026-12-12")
        self.assertTrue(name.startswith("Faktureringsunderlag - ÅÄÖ A-B "))
        self.assertTrue(name.endswith(" - till och med 2026-12-12.pdf"))
        self.assertLessEqual(len(name.encode("utf-8")), 255)


class CustomerBillingTests(unittest.TestCase):
    setUpClass = classmethod(integration.IncomingIntegrationTests.setUpClass.__func__)
    tearDownClass = classmethod(integration.IncomingIntegrationTests.tearDownClass.__func__)
    _add_company = integration.IncomingIntegrationTests._add_company
    stage = integration.IncomingIntegrationTests.stage
    approve = integration.IncomingIntegrationTests.approve
    request = integration.IncomingIntegrationTests.request
    sync = integration.IncomingIntegrationTests.sync

    def setUp(self):
        integration.IncomingIntegrationTests.setUp(self)
        self.approve()
        self.store.transfer(1, self.store.latest(1)[0])
        self.assertEqual(self.sync()["synced"], 1)
        self.headers = {"X-Sync-Key": "isolated-sync-test-key"}
        self.document = self.server_client.get("/api/expense-documents", headers=self.headers).get_json()["documents"][0]
        with closing(self.server.get_db_connection()) as connection:
            obj = connection.execute("SELECT * FROM meta_objects WHERE id=?", (self.object_id,)).fetchone()
            quote = {"version": 1, "company": obj["company"], "object_name": obj["name"],
                     "date_from": "2026-11-01", "date_to": "2026-11-01", "source": "Тестовые условия",
                     "base": 450, "travel": 450, "ob": {}}
            connection.execute("""INSERT INTO incoming_submissions
                (request_id,sync_id,submission_type,date,employee,company,object_name,hours,rate,
                 transport,created_at,updated_at,customer_pricing)
                VALUES ('billing-shift','billing-shift','work','2026-11-01','Test employee',?,?,8,450,1,?,?,?)""",
                               (obj["company"], obj["name"], "2026-11-01", "2026-11-01", json.dumps(quote)))
            connection.commit()
            self.shift = dict(connection.execute("SELECT * FROM incoming_submissions WHERE sync_id='billing-shift'").fetchone())
        self.shift["entry_type"] = "work"
        self.payload = {"object_id": self.object_id, "operation_id": "billing-operation",
                        "invoice_number": "CUSTOMER-1", "invoice_date": "2026-11-18",
                        "members": [shift_member(self.shift), expense_member(self.document, 0)]}

    def post(self, payload=None):
        return self.server_client.post("/api/customer-invoices", headers=self.headers,
                                       json=payload or self.payload)

    def test_customer_invoice_requires_the_current_dataset(self):
        with closing(self.server.get_db_connection()) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS sync_dataset (id INTEGER PRIMARY KEY,dataset_id TEXT NOT NULL)")
            connection.execute("INSERT OR REPLACE INTO sync_dataset VALUES (1,'isolated-billing-dataset')")
            connection.commit()
        self.assertEqual(self.post().status_code, 409)
        denied = self.server_client.get("/api/customer-invoices", headers=self.headers,
                                        query_string={"object_id": self.object_id})
        self.assertEqual(denied.status_code, 409)
        self.headers["X-SmartReport-Dataset"] = "isolated-billing-dataset"
        self.assertEqual(self.post().status_code, 200)

    def test_history_of_existing_invoice_and_older_unnumbered_hours(self):
        from types import SimpleNamespace
        from issued_invoice_history import invoice_amounts, open_history
        from PyQt6.QtWidgets import QLabel
        from desktop_ui import ReportTable

        self.assertEqual(self.post().status_code, 200)
        with closing(self.desktop.get_db_connection()) as db:
            obj = db.execute("SELECT * FROM objects WHERE is_active=1 LIMIT 1").fetchone()
            db.execute("UPDATE objects SET server_id=? WHERE id=?", (self.object_id, obj["id"]))
            for key, closed in (("billing-shift", 1), ("earlier", 1), ("pending", 0)):
                db.execute("""INSERT INTO shifts(date,employee,company,object_name,hours,rate,invoiced,sync_id,entry_type)
                              VALUES ('2026-10-16','Worker',?,?,3,0,?,?,'work')""", (obj["company"], obj["name"], closed, key))
            db.commit()
        def api(method, endpoint, params):
            response = self.server_client.get(endpoint, headers=self.headers, query_string=params)
            self.assertEqual(response.status_code, 200)
            return response.get_json()
        response = api("GET", "/api/customer-invoices", {"object_id": self.object_id, "view": "issued_history"})
        batch, = response["history"]
        self.assertEqual(batch["number"], "CUSTOMER-1")
        _, amount, hours, parts = invoice_amounts(batch)
        self.assertEqual((amount, hours), ("Сумма не сохранена", "8 ч"))
        self.assertIn("Работы и поездки · сумма не сохранена", parts)
        self.assertEqual(api("GET", "/api/customer-invoices", {"object_id": self.object_id+1, "view":"issued_history"})["history"], [])
        panel = self.desktop.QMainWindow()
        self.addCleanup(panel.close)
        panel.inv_obj_cb = SimpleNamespace(currentData=lambda: obj["id"])
        seen = []
        def inspect(dialog):
            upper, = dialog.findChildren(ReportTable)
            self.assertEqual(upper.rowCount(), 2)
            self.assertEqual(upper.item(0, 0).text(), "№ CUSTOMER-1")
            def labels():
                return " ".join(w.text() for w in dialog.findChildren(QLabel))
            self.assertIn("✓ Выставлено", labels())
            self.assertIn("8 ч", labels())
            self.assertIn("CUSTOMER-1 от 2026-11-18", labels())
            upper.setCurrentCell(1, 0)
            self.assertEqual(upper.item(1, 0).text(), "Выставлено без номера счёта")
            self.assertIn("3 ч", labels())
            self.assertNotIn("Worker", labels())
            seen.append(True)
        with tempfile.TemporaryDirectory() as folder, \
                patch("accountant_mail.desktop_auth.app_data_dir", return_value=Path(folder)), \
                patch("issued_invoice_history._run_correction", side_effect=lambda _p, _m, fn: fn()), \
                patch.object(self.desktop, "request_expense_api", side_effect=api), \
                patch.object(self.desktop.QDialog, "exec", new=inspect):
            open_history(panel)
        self.assertEqual(seen, [True])

    def test_invoice_summary_keeps_materials_work_markup_and_currencies_distinct(self):
        from issued_invoice_history import invoice_amounts
        row = {"kind": "expense", "key": "e", "fingerprint": "a", "currency": "SEK",
               "material_pricing": {"base": "100", "markup": "12"}}
        batch = {"rows": [shift_member(self.shift), row], "summary": {
            "work_lines": [["Arbete", "8", "h", "3600"], ["Resor", "1", "st", "450"]]}}
        _, total, hours, parts = invoice_amounts(batch)
        self.assertEqual((hours, total), ("8 ч", "4 162,00 SEK"))
        self.assertIn("Материалы и закупки · 100,00 SEK", parts)
        self.assertIn("Наценка · 12,00 SEK", parts)
        batch["rows"].append({"kind": "expense", "key": "u", "currency": "USD", "net_amount": "10"})
        self.assertEqual(invoice_amounts(batch)[1], "4 162,00 SEK + 10,00 USD")
        batch["rows"][-1]["net_amount"] = None
        self.assertEqual(invoice_amounts(batch)[1], "Сумма не сохранена")

    def test_material_markup_uses_selected_net_and_freezes_on_invoice(self):
        from accountant_report import summarize_accountant
        from customer_billing import material_quote, priced_expense_member
        from expense_categories import CATEGORY_MATERIALS
        from object_package_report import collect_object_expenses, write_object_report_package
        from pypdf import PdfReader

        def set_terms(percent, revision):
            return self.server_client.put("/api/customer-invoices", headers=self.headers, json={
                "object_id": self.object_id, "revision": revision, "percent": percent})

        self.assertEqual(set_terms(10, 0).status_code, 200)
        self.assertEqual(set_terms(0, 0).status_code, 409)
        with closing(self.server.get_db_connection()) as connection:
            connection.execute("""UPDATE expense_allocations SET expense_category=?,expense_category_source='user',
                allocated_net='237.00',allocated_gross='296.27' WHERE document_id=?""",
                               (CATEGORY_MATERIALS, self.document["id"]))
            connection.commit()
        doc = self.server_client.get(f"/api/expense-documents/{self.document['id']}", headers=self.headers).get_json()["document"]
        part = doc["allocations"][0]
        member = priced_expense_member(doc, 0, 12, part["net_amount"])
        self.assertEqual(member["material_pricing"], dict(percent=12, base="237.00", markup="28.44", customer_net="265.44"))
        self.assertIsNone(material_quote(dict(part, expense_category_source="suggested"), 12, 237))
        self.assertIsNone(material_quote(dict(part, expense_category="Работы подрядчиков"), 12, 237))
        self.assertIsNone(material_quote(part, 12, None)["markup"])
        self.assertEqual(material_quote(part, 12, "-19.96")["markup"], "-2.40")
        split = copy.deepcopy(doc)
        split["allocations"].append(dict(part, net_amount="4993.36", object_id=self.object_id + 1))
        entries, _ = prepare_next_invoice([], [split], self.object_id, "9999-12-31", {})
        self.assertEqual(summarize_accountant({}, entries, material_percent=12)["total"], Decimal("265.44"))
        payload = dict(self.payload, material_markup_percent=12, material_terms_revision=1, members=[member])
        self.assertEqual(self.post().status_code, 409)
        self.assertEqual(self.post(dict(payload, material_terms_revision=0)).status_code, 409)
        self.assertEqual(self.post(dict(payload, members=[dict(member, material_pricing={})])).status_code, 409)
        result = self.post(payload)
        self.assertEqual(result.status_code, 200, result.get_json())
        self.assertEqual(result.get_json()["material_terms"], dict(percent=10, revision=1))
        for invalid in (-1, 101, True, 1.5):
            self.assertEqual(set_terms(invalid, 1).status_code, 409)
            self.assertEqual(self.post(dict(payload, operation_id="invalid", material_markup_percent=invalid)).status_code, 409)
        saved = self.post(payload).get_json()["members"]
        self.assertEqual(saved[member["key"]]["material_pricing"], member["material_pricing"])
        self.assertEqual(prepare_next_invoice([], [doc], self.object_id, "9999-12-31", saved)[0], [])
        next_doc = dict(doc, id=doc["id"] + 1, client_id="next-material-purchase")
        expenses, _ = collect_object_expenses([doc, next_doc], self.object_id)
        data = dict(object={"id": self.object_id, "name": "Test"}, expenses=expenses, billing_members=saved,
                    language="sv", period_label="2026-11", generated_at="2026-11-26",
                    expense_snapshot_available=True, material_markup_percent=10)
        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "rates.pdf"
            write_object_report_package(pdf, data)
            cover = " ".join(PdfReader(pdf).pages[0].extract_text().split())
        self.assertIn("Materialpåslag 12 % 28,44 SEK 0,00 SEK", cover)
        self.assertIn("Materialpåslag 10 % 0,00 SEK 23,70 SEK", cover)

    def test_subcontract_markup_validated_and_frozen_separately_from_materials(self):
        from customer_billing import expense_quote, priced_expense_member
        from expense_categories import CATEGORY_SUBCONTRACTOR_WORK, CATEGORY_SUBCONTRACTOR_MIXED
        from issued_invoice_history import invoice_amounts
        with closing(self.server.get_db_connection()) as db:
            db.execute("""UPDATE expense_allocations SET expense_category=?,expense_category_source='user',
                       allocated_net='25000',allocated_gross='25000' WHERE document_id=?""",
                       (CATEGORY_SUBCONTRACTOR_WORK, self.document["id"]))
            db.commit()
        doc = self.server_client.get(f"/api/expense-documents/{self.document['id']}", headers=self.headers).get_json()["document"]
        part = doc["allocations"][0]
        member = priced_expense_member(doc, 0, 0, part["net_amount"], 10)
        self.assertEqual(member["subcontract_pricing"], dict(percent=10, base="25000.00", markup="2500.00", customer_net="27500.00"))
        self.assertNotIn("material_pricing", member)
        self.assertIsNone(expense_quote(dict(part, expense_category_source="suggested"), 12, 100, 10))
        self.assertIsNone(expense_quote(dict(part, expense_category=CATEGORY_SUBCONTRACTOR_MIXED), 12, 100, 10))
        self.assertEqual(expense_quote(part, 12, "-19.95", 10)["markup"], "-2.00")
        self.assertIsNone(expense_quote(part, 12, None, 10)["customer_net"])
        payload = dict(self.payload, members=[member], subcontract_markup_percent=10)
        for invalid in (True, 101, -1, 0, 9.5):
            self.assertEqual(self.post(dict(payload, subcontract_markup_percent=invalid)).status_code, 409)
        saved = self.post(payload)
        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.assertEqual(self.post(payload).get_json()["members"][member["key"]], member)
        history = self.server_client.get("/api/customer-invoices", headers=self.headers,
                          query_string=dict(object_id=self.object_id, view="issued_history")).get_json()["history"]
        _, total, _, detail = invoice_amounts(history[0])
        self.assertEqual(total, "27 500,00 SEK")
        self.assertIn("Наценка на субподряд · 2 500,00 SEK", detail)

    def test_material_terms_schema_upgrades_existing_rates_and_revisions(self):
        from customer_billing import ensure_schema, material_terms, update_material_terms
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("CREATE TABLE meta_objects (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO meta_objects VALUES (1),(2)")
            db.execute("""CREATE TABLE object_material_terms (
                object_id INTEGER PRIMARY KEY REFERENCES meta_objects(id),
                percent INTEGER NOT NULL CHECK(percent IN (0,12)), revision INTEGER NOT NULL)""")
            db.execute("INSERT INTO object_material_terms VALUES (1,12,4),(2,0,9)")
            ensure_schema(db)
            self.assertEqual(material_terms(db, 1), dict(percent=12, revision=4))
            update_material_terms(db, dict(object_id=1, percent=10, revision=4))
            ensure_schema(db)
            self.assertEqual(material_terms(db, 1), dict(percent=10, revision=5))
            self.assertEqual(material_terms(db, 2), dict(percent=0, revision=9))

    def test_customer_invoice_is_atomic_and_retry_does_not_duplicate_members(self):
        first = self.post()
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(self.post().status_code, 200)
        state = first.get_json()
        self.assertEqual(len(state["batches"]), 1)
        self.assertEqual(len(state["members"]), 2)
        with closing(self.server.get_db_connection()) as connection:
            row = connection.execute("SELECT invoiced,version FROM incoming_submissions WHERE sync_id='billing-shift'").fetchone()
            self.assertEqual(tuple(row), (1, 2))
        duplicate = {**self.payload, "operation_id": "another-computer", "invoice_number": "CUSTOMER-2"}
        self.assertEqual(self.post(duplicate).status_code, 409)
        self.assertEqual(self.post({**self.payload, "invoice_number": "changed-retry"}).status_code, 409)

    def test_stale_expense_rolls_back_the_entire_invoice_and_shift_status(self):
        stale = copy.deepcopy(self.payload)
        stale["members"][1]["version"] += 1
        self.assertEqual(self.post(stale).status_code, 409)
        with closing(self.server.get_db_connection()) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM customer_invoice_batches").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT invoiced FROM incoming_submissions WHERE sync_id='billing-shift'").fetchone()[0], 0)

    def test_mixed_currencies_are_rejected_without_changing_any_status(self):
        with closing(self.server.get_db_connection()) as connection:
            connection.execute("UPDATE expense_documents SET currency_code='USD' WHERE id=?", (self.document['id'],))
            connection.commit()
        document = self.server_client.get(f"/api/expense-documents/{self.document['id']}", headers=self.headers).get_json()['document']
        payload = {**self.payload, "members": [shift_member(self.shift), expense_member(document, 0)]}
        response = self.post(payload)
        self.assertEqual(response.status_code, 409)
        self.assertIn("одной валюте", response.get_json()['error'])
        with closing(self.server.get_db_connection()) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM customer_invoice_members").fetchone()[0], 0)

    def test_accountant_handoff_accepts_unknown_ob_price_and_net_without_repricing(self):
        with closing(self.desktop.get_db_connection()) as local_connection:
            segment_schema = local_connection.execute("SELECT sql FROM sqlite_master WHERE name='ob_segments'").fetchone()[0]
        with closing(self.server.get_db_connection()) as connection:
            connection.execute(segment_schema)
            quote = json.loads(self.shift["customer_pricing"])
            quote["travel"] = None
            connection.execute("UPDATE incoming_submissions SET submission_type='ob',customer_pricing=? WHERE sync_id='billing-shift'",
                               (json.dumps(quote),))
            connection.execute("UPDATE expense_allocations SET allocated_net=NULL,allocated_vat=NULL WHERE document_id=?", (self.document["id"],))
            connection.commit()
            shift = dict(connection.execute("SELECT * FROM incoming_submissions WHERE sync_id='billing-shift'").fetchone())
        shift["entry_type"] = "ob"
        document = self.server_client.get(f"/api/expense-documents/{self.document['id']}", headers=self.headers).get_json()["document"]
        payload = {**self.payload, "purpose": "accountant", "members": [shift_member(shift), expense_member(document, 0)]}
        response = self.post(payload)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self.post(payload).status_code, 200)
        with closing(self.server.get_db_connection()) as connection:
            actual = dict(connection.execute("SELECT * FROM incoming_submissions WHERE sync_id='billing-shift'").fetchone())
            self.assertEqual(actual["customer_pricing"], shift["customer_pricing"])
            self.assertEqual(actual["invoiced"], 1)
            self.assertEqual(actual["hours"], shift["hours"])
            self.assertEqual(actual["transport"], shift["transport"])
        duplicate = {**payload, "operation_id": "duplicate-accountant", "invoice_number": "OTHER"}
        self.assertEqual(self.post(duplicate).status_code, 409)

    def test_late_invoice_is_in_next_selection_and_billed_members_are_excluded(self):
        entries, warnings = prepare_next_invoice([self.shift], [self.document], self.object_id, "2026-11-18", {})
        self.assertEqual(len(entries), 2)
        self.assertEqual(warnings, [])
        state = self.post().get_json()
        entries, warnings = prepare_next_invoice([self.shift], [self.document], self.object_id, "2026-11-30", state["members"])
        self.assertEqual(entries, [])
        changed = copy.deepcopy(self.document)
        changed["allocations"][0]["net_amount"] = "101.00"
        entries, warnings = prepare_next_invoice([], [changed], self.object_id, "2026-11-30", state["members"])
        self.assertEqual(entries, [])
        self.assertTrue(warnings)
        unchanged = copy.deepcopy(self.document)
        unchanged["allocations"][0]["expense_category"] = "Материалы и закупки"
        self.assertEqual(allocation_fingerprint(unchanged, 0), allocation_fingerprint(self.document, 0))

    def test_invoice_expense_correction_replaces_only_membership_and_rejects_stale_edits(self):
        from api_auth import issue_token

        path = "/api/admin/analytics/billing-correction"
        payload = {**self.payload, "purpose": "accountant"}
        self.assertEqual(self.post(payload).status_code, 200)
        self.assertEqual(self.server_client.get(path).status_code, 403)
        with closing(self.server.get_db_connection()) as connection:
            new_doc = connection.execute("""
                INSERT INTO expense_documents (client_id, supplier_name, invoice_number, document_date,
                    net_amount, vat_amount, gross_amount, verification_status, created_at, updated_at)
                VALUES ('correct-expense','Alternate supplier','NEW-42','2026-11-12',
                    '200','50','250','confirmed','2026-11-12','2026-11-12')
            """).lastrowid
            connection.execute("""
                INSERT INTO expense_allocations (document_id,object_id,allocated_gross,allocated_net,allocated_vat,destination)
                VALUES (?,?,'250','200','50','object')
            """, (new_doc, self.object_id))
            shift_before = tuple(connection.execute("SELECT * FROM incoming_submissions WHERE sync_id='billing-shift'").fetchone())
            connection.commit()
            admin_id = connection.execute("SELECT id FROM users WHERE role='admin' AND is_active=1").fetchone()[0]
            token, _ = issue_token(connection, admin_id)
        params = {"object_id": self.object_id, "invoice_number": payload["invoice_number"]}
        auth = {"Authorization": f"Bearer {token}"}

        def correct(data):
            return self.server_client.post(path, json=data, headers=auth)

        model = self.server_client.get(path, query_string=params, headers=auth).get_json()["correction"]
        self.assertEqual(model["revision"], 0)
        before, available = model["expenses"]
        self.assertTrue(before["included"])
        self.assertFalse(available["included"])
        self.assertEqual(available["snapshot"]["document_id"], new_doc)
        correction = {**params, "correction_id": "swap", "revision": 0,
                      "remove": [before["snapshot"]["key"]], "add": [available["snapshot"]]}
        stale_doc = {**available["snapshot"], "version": available["snapshot"]["version"] + 1}
        self.assertEqual(correct({**correction, "add": [stale_doc]}).status_code, 409)
        self.assertEqual(correct({**correction, "remove": [self.payload["members"][0]["key"]]}).status_code, 409)
        first = correct(correction)
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(correct(correction).get_json(), first.get_json())
        self.assertEqual(correct({**correction, "correction_id": "stale"}).status_code, 409)
        refreshed = self.server_client.get(path, query_string=params, headers=auth).get_json()["correction"]
        self.assertEqual(refreshed["revision"], 1)
        archived, = self.server_client.get("/api/customer-invoices", headers=self.headers,
            query_string=dict(params, view="issued_history")).get_json()["history"]
        self.assertTrue(archived["corrected"])
        self.assertEqual({r["key"] for r in archived["rows"]},
                         {self.payload["members"][0]["key"], available["snapshot"]["key"]})
        self.assertEqual([(item["snapshot"]["document_id"], item["included"]) for item in refreshed["expenses"]],
                         [(new_doc, True), (self.document["id"], False)])
        state = self.server_client.get("/api/customer-invoices", headers=self.headers, query_string=params).get_json()
        self.assertEqual(set(state["members"]), {self.payload["members"][0]["key"], available["snapshot"]["key"]})
        entries, _ = prepare_next_invoice([], [self.document], self.object_id, "2026-11-30", state["members"])
        self.assertEqual([entry["member"]["key"] for entry in entries], [before["snapshot"]["key"]])
        with closing(self.server.get_db_connection()) as connection:
            self.assertEqual(tuple(connection.execute("SELECT * FROM incoming_submissions WHERE sync_id='billing-shift'").fetchone()),
                             shift_before)
            log = connection.execute("SELECT actor,removed_json,added_json FROM customer_invoice_corrections").fetchall()
            self.assertEqual(len(log), 1)
            self.assertEqual(log[0]["actor"], str(admin_id))
            self.assertEqual(json.loads(log[0]["removed_json"]), [before["snapshot"]])
            self.assertEqual(json.loads(log[0]["added_json"]), [available["snapshot"]])

    def test_rebill_edited_expense_and_replay_out_of_order_requests(self):
        from api_auth import issue_token

        with closing(self.server.get_db_connection()) as db:
            admin = db.execute("SELECT id FROM users WHERE role='admin' AND is_active=1").fetchone()[0]
            token, _ = issue_token(db, admin)
        auth = {"Authorization": f"Bearer {token}"}
        doc_path = f"/api/expense-documents/{self.document['id']}"
        invoices = "/api/customer-invoices"
        shift, old_share = self.payload["members"]
        first = self.payload["invoice_number"]
        second = "CUSTOMER-2"
        remove = {"object_id": self.object_id, "invoice_number": first, "revision": 0,
                  "correction_id": "release-expense", "remove": [old_share["key"]], "add": []}

        def correct(body):
            return self.server_client.post("/api/admin/analytics/billing-correction", headers=auth, json=body)

        def check_state(expected_members, available_net):
            params = {"object_id": self.object_id}
            response = self.server_client.get(invoices, headers=self.headers, query_string={**params, "view": "issued_history"})
            history = response.get_json()["history"]
            self.assertCountEqual([batch["number"] for batch in history], expected_members.keys())
            for batch in history:
                self.assertCountEqual([(row["key"], row.get("net_amount")) for row in batch["rows"]],
                                      expected_members[batch["number"]])
            state = self.server_client.get(invoices, headers=self.headers, query_string=params).get_json()
            doc = self.server_client.get(doc_path, headers=self.headers).get_json()["document"]
            entries, warnings = prepare_next_invoice([self.shift], [doc], self.object_id, "2026-11-30", state["members"])
            self.assertEqual(warnings, [])
            self.assertEqual([(entry["member"]["key"], entry["member"]["net_amount"]) for entry in entries],
                             [] if available_net is None else [(old_share["key"], available_net)])
            self.assertEqual(doc["attachments"], self.document["attachments"])
            return doc

        hours_only = {first: [(shift["key"], None)]}
        self.assertEqual(self.post().status_code, 200)
        check_state({first: hours_only[first] + [(old_share["key"], old_share["net_amount"])]}, None)
        self.assertEqual(correct(remove).status_code, 200)
        doc = check_state(hours_only, old_share["net_amount"])
        part, = doc["allocations"]
        amounts = {"net_amount": "120.00", "vat_amount": "30.00", "gross_amount": "150.00"}
        edit = {**doc, **amounts, "expected_version": doc["sync_version"], "amount_due": "150.00",
                "allocations": [{**part, **amounts}]}
        updated = self.server_client.put(doc_path, headers=self.headers, json=edit)
        self.assertEqual(updated.status_code, 200, updated.get_json())
        edited = check_state(hours_only, "120.00")
        self.assertGreater(edited["sync_version"], doc["sync_version"])
        self.assertEqual({key: edited[key] for key in amounts}, amounts)
        self.assertEqual(edited["allocations"][0]["object_id"], self.object_id)
        second_bill = {**self.payload, "operation_id": "rebill-expense", "invoice_number": second,
                       "members": [old_share]}
        self.assertEqual(self.post(second_bill).status_code, 409)
        check_state(hours_only, "120.00")
        second_bill["members"] = [expense_member(edited, 0)]
        self.assertEqual(self.post(second_bill).status_code, 200)
        final = {**hours_only, second: [(old_share["key"], "120.00")]}
        check_state(final, None)

        # Either client can retry any earlier action after losing its response.
        retries = {"first invoice": lambda: self.post(), "release": lambda: correct(remove),
                   "second invoice": lambda: self.post(second_bill)}
        for order in permutations(retries):
            with self.subTest(order=order):
                for action in order:
                    self.assertEqual(retries[action]().status_code, 200)
                    check_state(final, None)
        self.assertEqual(correct({**remove, "revision": 1, "correction_id": "add-back",
                                  "remove": [], "add": second_bill["members"]}).status_code, 409)
        check_state(final, None)
        stale_edit = {**edit, "supplier_name": "Stale edit"}
        self.assertEqual(self.server_client.put(doc_path, headers=self.headers, json=stale_edit).status_code, 409)
        self.assertEqual(check_state(final, None)["supplier_name"], doc["supplier_name"])

    def test_desktop_preview_exports_only_selected_rows_and_records_invoice(self):
        from types import SimpleNamespace
        from next_customer_invoice import open_next_invoice
        from object_package_report import expense_document_key
        from pypdf import PdfReader
        from reportlab.pdfgen.canvas import Canvas
        import swedish_translation

        swedish_translation.clear_cache()
        self.addCleanup(swedish_translation.clear_cache)
        self.shift["comment"] = "Демонтаж стін у підвалі"

        with closing(self.desktop.get_db_connection()) as connection:
            local = dict(connection.execute("SELECT * FROM objects WHERE is_active=1 LIMIT 1").fetchone())
            connection.execute("UPDATE objects SET server_id=? WHERE id=?", (self.object_id, local["id"]))
            connection.commit()
            swedish_translation.save_confirmed_translations(
                connection, [self.shift], {self.shift["sync_id"]: "Demontering av väggar i källaren"},
            )
        incomplete_shift = copy.deepcopy(self.shift)
        incomplete_shift.update(sync_id="incomplete-shift", id=self.shift["id"] + 1000, date="2026-11-02",
                                entry_type="ob", company="Test builder", comment="Демонтаж стен и сортировка отходов")
        quote = json.loads(incomplete_shift["customer_pricing"])
        quote.update(travel=None, date_from="2026-11-02", date_to="2026-11-02", company=incomplete_shift["company"])
        incomplete_shift["customer_pricing"] = json.dumps(quote)
        report = {"journal_rows": [self.shift, incomplete_shift],
                  "journal_segments": {"incomplete-shift": [{"category": "weekday_early_evening", "hours": 8,
                                                              "start_time": "16:00", "end_time": "00:00"}]}, "company": local["company"],
                  "object": local["name"], "object_id": local["id"], "date_from": "1900-01-01", "date_to": "2026-11-18"}
        window = self.desktop.QMainWindow()
        self.addCleanup(window.close)
        window.inv_obj_cb = SimpleNamespace(currentData=lambda: local["id"])
        window.inv_date_to = self.desktop.create_date_field("2026-10-31")
        window.collect_invoice_report = lambda **kwargs: report
        window._collect_journal_translations = self.desktop.SmartReportApp._collect_journal_translations.__get__(window)
        output = Path(self._case.name) / "next-customer-invoice.pdf"
        original = Path(self._case.name) / "vendor-original.pdf"
        canvas = Canvas(str(original))
        canvas.drawString(60, 750, "TEST SUPPLIER ORIGINAL")
        canvas.save()
        window._download_object_report_originals = lambda documents, *_: (
            {expense_document_key(document): [original] for document in documents
             if document["id"] == self.document["id"]}, {},
        )
        self.document["allocations"][0].update(markning=local["markning"],
                                               expense_category="Материалы и закупки", expense_category_source="user")
        unknown = copy.deepcopy(self.document)
        unknown["id"] += 1000
        unknown["client_id"] = "test-unknown-supplier-copy"
        unknown["document_date"] = "2026-11-17"
        unknown["allocations"][0]["net_amount"] = None
        rental = copy.deepcopy(self.document)
        rental.update(id=rental["id"] + 1001, client_id="test-rental", document_date="2026-10-20",
                      invoice_number="RENTAL-1")
        rental["allocations"][0]["expense_category"] = "Аренда оборудования"

        def api(method, endpoint, **kwargs):
            response = self.server_client.open(endpoint, method=method, headers=self.headers,
                                               query_string=kwargs.get("params"), json=kwargs.get("json"))
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        def translate(items, _database):
            self.assertEqual([text for _, text in items], [incomplete_shift["comment"]])
            return {identifier: "Rivning av väggar och sortering av avfall" for identifier, _ in items}

        reviewed_translations = []

        def inspect(dialog):
            from PyQt6.QtWidgets import QAbstractItemView, QCheckBox, QLineEdit, QPushButton, QTableWidget, QTextEdit
            if dialog.windowTitle() == "Отправить бухгалтеру":
                dialog.findChildren(QLineEdit)[0].setText("accountant@example.org")
                next(b for b in dialog.findChildren(QPushButton) if b.text() == "Отправить").click()
                return dialog.result()
            if isinstance(dialog, self.desktop.JournalTranslationDialog):
                self.assertEqual(dialog.table.rowCount(), 1)
                self.assertIn("Документы бухгалтеру", dialog.parentWidget().windowTitle())
                editor = dialog.findChild(QTextEdit, f"journal_translation_{incomplete_shift['id']}")
                reviewed_translations.append(editor.toPlainText())
                if len(reviewed_translations) == 1:
                    dialog.reject()
                elif len(reviewed_translations) == 2:
                    editor.clear()
                    self.assertIn("черновик", dialog.ok_button.text())
                    dialog.ok_button.click()
                else:
                    editor.setPlainText("Demontering av väggar och sortering av rivningsavfall")
                    dialog.accept()
                return dialog.result()
            table = dialog.findChild(QTableWidget)
            self.assertIsNotNone(table, str([(type(widget).__name__, widget.objectName()) for widget in dialog.children()]))
            modes = dialog.findChild(self.desktop.QComboBox, "projectAttachmentMode")
            self.assertEqual(modes.currentData(), "auto")
            self.assertEqual([modes.itemData(i) for i in range(modes.count())],
                             ["auto", "extract", "original", "none"])
            modes.setCurrentIndex(3)
            self.assertTrue(table.isColumnHidden(6))
            modes.setCurrentIndex(0)
            self.assertFalse(table.isColumnHidden(6))
            self.assertEqual(table.rowCount(), 8)
            self.assertEqual(table.verticalScrollMode(), QAbstractItemView.ScrollMode.ScrollPerPixel)
            self.assertEqual(table.horizontalHeaderItem(2).text(), "Категория")
            headings = [(i, table.item(i, 0).text()) for i in range(table.rowCount()) if table.columnSpan(i, 0) > 1]
            self.assertEqual(headings, [
                (0, "Материалы и закупки · 2"),
                (3, "Аренда оборудования · 1"),
                (5, "Наши часы и поездки · 2"),
            ])
            self.assertEqual([table.item(i, 1).text() for i in (1, 2, 4, 6, 7)],
                             ["2026-10-21", "2026-11-17", "2026-10-20", "2026-11-01", "2026-11-02"])
            self.assertFalse(table.item(0, 0).flags() & self.desktop.Qt.ItemFlag.ItemIsUserCheckable)
            jump = dialog.findChild(QPushButton, "accountantInvoiceGroupNavigation")
            sections = jump.menu().actions()
            self.assertEqual([action.text() for action in sections],
                             ["Материалы и закупки", "Аренда оборудования", "Наши часы и поездки"])
            with patch.object(table, "scrollToItem") as scroll:
                sections[1].trigger()
                scroll.assert_called_once_with(table.item(3, 0), QAbstractItemView.ScrollHint.PositionAtTop)
            self.assertEqual(table.item(1, 2).text(), "Материалы и закупки")
            self.assertEqual(table.item(6, 2).text(), "Наши часы и поездки")
            self.assertEqual(table.item(7, 4).text(), "—")
            self.assertNotIn("SEK", table.item(7, 3).text())
            self.assertIn("OB 2", table.item(7, 3).text())
            self.assertIn("Поездки · 1", table.item(7, 3).text())
            self.assertEqual(table.item(7, 5).text(), "К передаче бухгалтеру")
            self.assertEqual(table.item(7, 0).checkState(), self.desktop.Qt.CheckState.Checked)
            self.assertIn("125.00 SEK с НДС", table.item(2, 4).text())
            self.assertEqual(table.item(2, 0).checkState(), self.desktop.Qt.CheckState.Checked)
            buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
            self.assertFalse(buttons["Сохранить как выставленное"].isEnabled())
            self.assertTrue(buttons["За весь проект"].isChecked())
            rows = (1, 2, 4, 6, 7)
            self.assertEqual([row for row in rows if not table.isRowHidden(row)], list(rows))
            reviewed = dialog.findChild(QCheckBox, "accountantInvoiceReviewed")
            reminder = dialog.findChild(self.desktop.QLabel, "invoiceMarkupReminder")
            self.assertFalse(reminder.isHidden())
            self.assertIn("материалы", reminder.text())
            self.assertNotIn("подрядчиков", reminder.text())
            markup_button = buttons["Наценка на материалы · 0%…"]
            def choose_twelve(prompt):
                button = next(b for b in prompt.buttons() if b.text() == "Поставить 12% и проверить итог")
                button.click()
                return prompt.result()
            with patch.object(self.desktop.QMessageBox, "exec", new=choose_twelve):
                buttons["Отправить бухгалтеру…"].click()
            self.assertEqual(markup_button.text(), "Наценка на материалы · 12%…")
            self.assertTrue(reminder.isHidden())
            self.assertEqual(buttons["Наценка на субподряд · 0%…"].text(), "Наценка на субподряд · 0%…")
            with patch("next_customer_invoice.QInputDialog.getInt", return_value=(0, True)):
                markup_button.click()
            reviewed.setChecked(True)
            buttons["Прошлый месяц"].click()
            self.assertFalse(reviewed.isChecked())
            self.assertEqual([row for row in rows if not table.isRowHidden(row)], [1, 4])
            table.item(1, 0).setCheckState(self.desktop.Qt.CheckState.Unchecked)
            buttons["По дату отчёта"].click()
            self.assertTrue(reminder.isHidden())
            self.assertEqual([row for row in rows if not table.isRowHidden(row)], [1, 4])
            buttons["Этот месяц"].click()
            self.assertEqual([row for row in rows if not table.isRowHidden(row)], [2, 6, 7])
            self.assertTrue(table.isRowHidden(3))
            self.assertFalse(sections[1].isVisible())
            self.assertEqual(table.item(0, 0).text(), "Материалы и закупки · 1")
            buttons["За весь проект"].click()
            self.assertEqual(table.item(1, 0).checkState(), self.desktop.Qt.CheckState.Unchecked)
            table.item(1, 0).setCheckState(self.desktop.Qt.CheckState.Checked)
            checks = {field.text(): field for field in dialog.findChildren(QCheckBox)}
            checks["Включить поездки"].setChecked(False)
            table.item(1, 6).setCheckState(self.desktop.Qt.CheckState.Checked)
            table.item(2, 6).setCheckState(self.desktop.Qt.CheckState.Unchecked)
            table.item(4, 0).setCheckState(self.desktop.Qt.CheckState.Unchecked)
            table.item(4, 6).setCheckState(self.desktop.Qt.CheckState.Checked)
            with patch("next_customer_invoice.edit_accountant_rates",
                       return_value=({"ob2": Decimal(720), "trip": Decimal(300)}, False)):
                buttons["Тарифы пакета…"].click()
            def preview(source, suggested, parent, **kwargs):
                self.assertTrue(Path(source).is_file())
                self.assertEqual(Path(source).name, Path(suggested).name)
                self.assertEqual(kwargs['title'], 'Предпросмотр документа бухгалтеру')
                output.write_bytes(Path(source).read_bytes())
            with patch('payroll_preview.open_preview', side_effect=preview) as viewer, \
                    patch.object(self.desktop.QFileDialog, "getSaveFileName", side_effect=AssertionError('Preview must not ask to save')), \
                    patch.object(self.desktop.QMessageBox, "information"), \
                    patch.object(self.desktop.QMessageBox, "warning", side_effect=lambda *args: self.fail(args[2])):
                buttons["Предварительный PDF"].click()
                viewer.assert_not_called()
                buttons["Предварительный PDF"].click()
                viewer.assert_called_once()
                draft_name = viewer.call_args.args[1].name
                self.assertTrue(draft_name.startswith("Utkast - Faktureringsunderlag - "))
                self.assertTrue(draft_name.endswith(" - till och med 2026-11-24.pdf"))
                draft_text = " ".join(page.extract_text() for page in PdfReader(output).pages)
                self.assertIn("UTKAST", draft_text)
                self.assertIn("Svensk översättning saknas", draft_text)
                self.assertIn("Demontering av väggar i källaren", draft_text)
                self.assertNotIn("Демонтаж", draft_text)
                viewer.reset_mock()
                buttons["Предварительный PDF"].click()
                viewer.assert_called_once()
                self.assertEqual(viewer.call_args.args[1].name, draft_name.removeprefix("Utkast - "))
            text = " ".join(page.extract_text() for page in PdfReader(output).pages)
            self.assertNotIn("UTKAST", text)
            self.assertIn("Till och med 2026-11-24", text)
            self.assertIn("100,00 SEK", text)
            self.assertIn("125,00 SEK", text)
            self.assertIn("4 500,00 SEK", text)
            self.assertIn("2 880,00 SEK", text)
            self.assertIn("OB 2", text)
            self.assertIn("Dagbok", text)
            self.assertIn("Demontering av väggar i källaren", text)
            self.assertIn("Demontering av väggar och sortering av rivningsavfall", text)
            self.assertNotIn("Демонтаж", text)
            self.assertNotIn("RENTAL-1", text)
            self.assertIn("Totalt exkl. moms: att kontrollera", " ".join(text.split()))
            self.assertNotIn("Resor", text)
            self.assertEqual(text.count("TEST SUPPLIER ORIGINAL"), 1)
            checks["Включить поездки"].setChecked(True)
            checks["Включить Dagbok"].setChecked(False)
            table.item(1, 6).setCheckState(self.desktop.Qt.CheckState.Unchecked)
            markup_button = buttons["Наценка на материалы · 0%…"]
            with patch("next_customer_invoice.QInputDialog.getInt", return_value=(10, True)):
                markup_button.click()
            self.assertEqual(markup_button.text(), "Наценка на материалы · 10%…")
            with patch("next_customer_invoice.QInputDialog.getInt", return_value=(8, True)):
                buttons["Наценка на субподряд · 0%…"].click()
            self.assertEqual(markup_button.text(), "Наценка на материалы · 10%…")
            self.assertEqual(buttons["Наценка на субподряд · 0%…"].text(), "Наценка на субподряд · 8%…")
            with patch('payroll_preview.open_preview', side_effect=preview):
                buttons["Предварительный PDF"].click()
            without_attachments = " ".join(page.extract_text() for page in PdfReader(output).pages)
            self.assertNotIn("Dagbok", without_attachments)
            self.assertNotIn("TEST SUPPLIER ORIGINAL", without_attachments)
            self.assertIn("Resor: 2", without_attachments)
            self.assertIn("600,00 SEK", without_attachments)
            self.assertIn("Materialpåslag 10 %", without_attachments)
            self.assertIn("110,00 SEK", without_attachments)
            from info_mail import MailboxSettings
            mailbox = MailboxSettings("info@example.org", "mailcluster.loopia.se", 993, "SSL/TLS", "INBOX", "Sent")
            with patch("info_mail.load_settings", return_value=(mailbox, "test")), \
                    patch("accountant_mail.desktop_auth.app_data_dir", return_value=output.parent), \
                    patch("accountant_mail.smtplib.SMTP_SSL") as smtp, \
                    patch.object(self.desktop.QMessageBox, "information"):
                buttons["Отправить бухгалтеру…"].click()
            message, = smtp.return_value.send_message.call_args.args
            attachment, = message.iter_attachments()
            output.write_bytes(attachment.get_payload(decode=True))
            self.assertEqual(without_attachments, " ".join(page.extract_text() for page in PdfReader(output).pages))
            self.assertEqual(str(message["To"]), "accountant@example.org")
            self.assertFalse(buttons["Сохранить как выставленное"].isEnabled())
            with patch("next_customer_invoice.QInputDialog.getInt", return_value=(0, True)):
                markup_button.click()
            buttons["Этот месяц"].click()
            with patch('payroll_preview.open_preview', side_effect=preview) as viewer:
                buttons["Предварительный PDF"].click()
                self.assertTrue(viewer.call_args.args[1].name.endswith(" - 2026-11-01 till 2026-11-30.pdf"))
            month_pdf = " ".join(page.extract_text() for page in PdfReader(output).pages)
            self.assertIn("2026-11-01 - 2026-11-30", month_pdf)
            self.assertNotIn("2026-10-21", month_pdf)
            buttons["За весь проект"].click()
            for field in dialog.findChildren(QLineEdit):
                if "Номер фактуры" in field.placeholderText():
                    field.setText("UI-INVOICE-1")
            dialog.findChild(QCheckBox, "accountantInvoiceReviewed").setChecked(True)
            self.assertTrue(buttons["Сохранить как выставленное"].isEnabled())
            table.item(7, 0).setCheckState(self.desktop.Qt.CheckState.Unchecked)
            table.item(2, 0).setCheckState(self.desktop.Qt.CheckState.Unchecked)
            self.assertTrue(buttons["Сохранить как выставленное"].isEnabled())
            with patch.object(self.desktop.QMessageBox, "question", return_value=self.desktop.QMessageBox.StandardButton.Yes), \
                    patch.object(self.desktop.QMessageBox, "information"):
                buttons["Сохранить как выставленное"].click()
            return dialog.result()

        with patch.object(self.desktop, "request_expense_api", side_effect=api), \
                patch.object(self.desktop, "stockholm_today", return_value=date(2026, 11, 24)), \
                patch.object(self.desktop, "fetch_all_expense_documents", return_value=[self.document, unknown, rental]) as fetch, \
                patch.object(swedish_translation, "_request", side_effect=translate) as translator, \
                patch.object(self.desktop.QDialog, "exec", new=inspect):
            open_next_invoice(window)
        fetch.assert_called_once_with(object_id=self.object_id)
        translator.assert_called_once()
        self.assertEqual(reviewed_translations, ["Rivning av väggar och sortering av avfall"] * 3)
        with closing(self.desktop.get_db_connection()) as connection:
            self.assertEqual(swedish_translation.load_confirmed_translations(connection, [incomplete_shift]),
                             {incomplete_shift["sync_id"]: "Demontering av väggar och sortering av rivningsavfall"})
        state = api("GET", "/api/customer-invoices", params={"object_id": self.object_id})
        self.assertEqual(len(state["members"]), 2)
        archived, = api("GET", "/api/customer-invoices", params=dict(object_id=self.object_id, view="issued_history"))["history"]
        self.assertEqual(archived["summary"]["end"], "2026-11-24")
        self.assertTrue(archived["summary"]["include_trips"])
        self.assertIsNotNone(archived["summary"]["total_sek"])
