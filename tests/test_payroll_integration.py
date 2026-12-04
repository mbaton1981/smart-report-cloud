from io import BytesIO
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

from pypdf import PdfReader
import payroll_history as history
import payroll_ui
import payroll_preview
import test_catalog_sync as catalog
from test_payroll_history import PARAMS


class PayrollIntegrationTests(unittest.TestCase):
    setUpClass = classmethod(catalog.CatalogSyncTests.setUpClass.__func__)
    tearDownClass = classmethod(catalog.CatalogSyncTests.tearDownClass.__func__)
    setUp = catalog.CatalogSyncTests.setUp
    def tearDown(self):
        if hasattr(self, "management_connection"):
            self.management_connection.close()
        catalog.CatalogSyncTests.tearDown(self)
    _add_company = catalog.CatalogSyncTests._add_company
    _worker = catalog.CatalogSyncTests._worker
    _confirm_fixture_customer_prices = catalog.CatalogSyncTests._confirm_fixture_customer_prices

    def test_partial_carry_and_future_period_without_shifts(self):
        conn = self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        first = payroll_ui.selected_reports(window, self.desktop)[0]
        payroll_ui.norm_path(self.desktop).write_text(json.dumps({
            payroll_ui.norm_key(first["employee"], first["date_from"], first["date_to"]): 1
        }), encoding="utf-8")
        report = payroll_ui.selected_reports(window, self.desktop)[0]
        path = payroll_ui.decision_path(self.desktop)
        carry = payroll_ui.carry
        target = "2026-11-02"
        moved = {"day": 0.5, "ob2": 1}
        carry.save(path, report, moved, target, None)
        saved = carry.load(path)[0]
        carry.save(path, report, moved, target, saved)
        self.assertEqual(len(carry.load(path)), 1)
        for invalid, day in (({"ob2": 3}, target), ({"day": 2, "ob2": 2}, target), (moved, report["date_to"])):
            with self.assertRaises(ValueError):
                carry.save(path, report, invalid, day, saved)
        with self.assertRaises(ValueError):
            carry.save(path, dict(report, date_from=report["date_to"]), moved, target, None)
        with self.assertRaises(ValueError):
            carry.save(path, report, moved, target, None)
        original = payroll_ui.selected_reports(window, self.desktop)[0]
        self.assertIn("К подготовке за период: 2.5 ч.", payroll_ui.decision_lines(original))
        following = payroll_ui.prepared_reports(conn.cursor(), target, target, self.desktop)[0]
        self.assertEqual(following["worked"], 0)
        self.assertIn("К подготовке за период: 1.5 ч.", payroll_ui.decision_lines(following))
        window.load_salary_table_template()
        self.assertEqual(window.table_salary.item(0, 2).text(), "2.5")
        self.assertEqual(window.table_salary.item(0, 9).text(), "290.00")
        projected = payroll_ui.payable_report(following)
        self.assertEqual((projected["categories"]["day"], projected["categories"]["ob2"]), (0.5, 1))
        self.assertEqual(projected["total"], 190)
        pdf = BytesIO()
        payroll_ui.write_pdf(pdf, [following], self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        content = " ".join(page.extract_text() for page in PdfReader(pdf).pages)
        for value in ("Övertid C", "19:00–22:00", "07:00–16:00", "Из периода", "OB2 +40% 1 ч"):
            self.assertIn(value, content)
        conn.execute("DELETE FROM shifts WHERE sync_id='management-one'")
        stale = payroll_ui.prepared_reports(conn.cursor(), target, target, self.desktop)[0]
        self.assertTrue(stale["decision_warnings"])
        self.assertEqual(payroll_ui.summary_values(payroll_ui.payable_report(stale))[2], "—")
        carry.save(path, report, {}, target, saved, remove=True)
        self.assertEqual(carry.load(path), [])

    def test_ordinary_transfer_undo_and_save_again_in_payroll_summary(self):
        self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        fixture = payroll_ui.selected_reports(window, self.desktop)[0]
        path = payroll_ui.decision_path(self.desktop)
        carry = payroll_ui.carry
        for worked, moved, rate, salary in [(174, 6, 220, 36960), (175, 7, 245.8, 41294.40)]:
            report = dict(fixture, employee=f"Worker {worked}", worked=worked, above_norm=moved,
                          categories=dict.fromkeys(fixture["categories"], 0) | {"day": worked},
                          rate=rate, total=worked*rate)
            for attempt in range(2):
                carry.save(path, report, {"day": moved}, "2026-12-01", None)
                saved, = [d for d in carry.load(path) if d["employee"] == report["employee"]]
                source = dict(report, decision=saved)
                with patch.object(payroll_ui, "selected_reports", return_value=[source]):
                    payroll_ui.render_management(window, self.desktop)
                for row in (0, 1):
                    self.assertEqual(window.table_salary.item(row, 2).text(), "168")
                    self.assertEqual(window.table_salary.item(row, 3).text(), "168")
                    self.assertEqual(window.table_salary.item(row, 9).text(), f"{salary:,.2f}")
                if attempt == 0:
                    carry.save(path, report, {}, None, saved, remove=True)
                    self.assertFalse(any(d["employee"] == report["employee"] for d in carry.load(path)))
                    with patch.object(payroll_ui, "selected_reports", return_value=[report]):
                        payroll_ui.render_management(window, self.desktop)
                    self.assertEqual(window.table_salary.item(0, 3).text(), str(worked))
            pdf = BytesIO()
            payroll_ui.write_pdf(pdf, [source], self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
            content = " ".join(page.extract_text() for page in PdfReader(pdf).pages)
            self.assertIn(f"{salary:,.2f}", content)
            self.assertIn(f"Отработано {worked} ч", content)

    def test_select_partial_transfer_in_payroll_dialog(self):
        self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        report = payroll_ui.selected_reports(window, self.desktop)[0]
        payroll_ui.norm_path(self.desktop).write_text(json.dumps({
            payroll_ui.norm_key(report["employee"], report["date_from"], report["date_to"]): 2
        }), encoding="utf-8")
        window.load_salary_table_template()
        def choose(dialog):
            table = dialog.findChild(payroll_ui.QTableWidget)
            table.cellWidget(0, 2).setValue(1.5)
            button = next(b for b in dialog.findChildren(payroll_ui.QPushButton) if b.text() == "Сохранить решение")
            self.assertTrue(button.isEnabled())
            button.click()
            return dialog.result()
        with patch.object(payroll_ui.QDialog, "exec", choose):
            window.sal_excess_button.click()
        self.assertIn("решение", window.table_salary.item(0, 10).text())
        saved = payroll_ui.selected_reports(window, self.desktop)[0]["decision"]
        self.assertEqual(saved["moved"], {"day": 1.5})

    def test_bonus_entered_by_hand_appears_once_in_balance_and_accepts_partial_payment(self):
        conn = self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        window.tab_balance = self.desktop.QWidget(window)
        window.setup_balance_tab()
        r = payroll_ui.selected_reports(window, self.desktop)[0]
        payroll_ui.norm_path(self.desktop).write_text(json.dumps({
            payroll_ui.norm_key(r["employee"], r["date_from"], r["date_to"]): 2
        }), encoding="utf-8")
        window.load_salary_table_template()
        def choose(dialog):
            dialog.findChild(payroll_ui.QTableWidget).cellWidget(0, 2).setValue(1.5)
            route = next(c for c in dialog.findChildren(payroll_ui.QComboBox) if c.findText("В будущую зарплату") >= 0)
            route.setCurrentIndex(1)
            btn = next(b for b in dialog.findChildren(payroll_ui.QPushButton) if b.text() == "Сохранить решение")
            value = next(v for v in dialog.findChildren(payroll_ui.QDoubleSpinBox) if v.suffix() == " SEK")
            self.assertEqual(value.value(), 0)
            self.assertFalse(btn.isEnabled())
            value.setValue(345.67)
            btn.click()
            return dialog.result()
        with patch.object(payroll_ui.QDialog, "exec", choose):
            window.sal_excess_button.click()
        r = payroll_ui.selected_reports(window, self.desktop)[0]
        carry, path = payroll_ui.carry, payroll_ui.decision_path(self.desktop)
        first = r["decision"]
        self.assertIn("345.67 SEK", " ".join(payroll_ui.decision_lines(r)))
        self.assertIsNone(first["target"])
        self.assertEqual(payroll_ui.prepared_reports(conn.cursor(), "2026-11-01", "2026-11-30", self.desktop), [])
        carry.save(path, r, first["moved"], None, first, bonus_cents=34567)
        window.load_balance_table()
        self.assertEqual((window.balance_total, window.table_balance.rowCount()), (345.67, 1))
        def pay(dialog):
            dialog.findChild(payroll_ui.QDoubleSpinBox).setValue(100)
            return 1
        with patch.object(payroll_ui.QDialog, "exec", pay):
            window.table_balance.cellWidget(0, 4).click()
        self.assertEqual((window.balance_total, window.table_balance.rowCount()), (245.67, 2))
        with self.assertRaises(ValueError):
            carry.record_payment(path, first, cents=10000, paid_on="2026-11-03")
        current = carry.load(path)[0]
        with self.assertRaises(ValueError):
            carry.save(path, r, {}, None, current, remove=True)
        with self.assertRaises(ValueError):
            carry.record_payment(path, current, cents=30000, paid_on="2026-11-03")
        carry.record_payment(path, current, cents=24567, paid_on="2026-11-03")
        window.load_balance_table()
        self.assertEqual(window.balance_total, 0)
        current = carry.load(path)[0]
        carry.record_payment(path, current, undo_id=current["bonus"]["payments"][-1]["id"])
        window.load_balance_table()
        self.assertEqual(window.balance_total, 245.67)

    def prepare(self):
        conn = self.server.get_db_connection()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO meta_employees(name,salary_rate,is_active) VALUES('Payroll Test',999,1)")
        conn.execute("""INSERT INTO incoming_submissions(sync_id,date,employee,company,object_name,hours,
                      rate,transport,submission_type,is_deleted,request_id,created_at,updated_at)
                      VALUES('payroll-one','2026-10-21','Payroll Test','Renatur','Site',4,520,1,'work',0,
                             'payroll-request','2026-10-21','2026-10-21')""")
        conn.execute("INSERT INTO meta_objects(company,name,markning) VALUES('Renatur','Site','test-site')")
        conn.commit()
        conn.close()

    def request(self, kind, **values):
        headers = {"X-Sync-Key": "isolated-sync-test-key"}
        current = self.server_client.get("/sync/payroll", headers=headers).get_json()
        body = dict(kind=kind, employee="Payroll Test", operation_id=str(uuid.uuid4()),
                    expected_seq=len(current["events"]), **values)
        return self.server_client.post("/sync/payroll", json=body, headers=headers), body

    def test_api_auth_preview_no_migration_backfill_and_retry(self):
        self.prepare()
        response = self.server_client.get("/sync/payroll")
        self.assertEqual(response.status_code, 403)
        preview, _ = self.request("preview", date_from="2026-10-01", date_to="2026-10-31", parameters=PARAMS)
        self.assertEqual(preview.status_code, 200, preview.get_json())
        self.assertIsNone(preview.get_json()["preview"]["amounts"])
        self.assertEqual(preview.get_json()["events"], [])
        with patch.object(history, "WRITES_ENABLED", True):
            rate, _ = self.request("rate", effective_from="2026-10-01", rate=100)
            self.assertEqual(rate.status_code, 200, rate.get_json())
            preview, _ = self.request("preview", date_from="2026-10-01", date_to="2026-10-31", parameters=PARAMS)
            draft = preview.get_json()["preview"]
            closed, body = self.request("close", date_from="2026-10-01", date_to="2026-10-31",
                                        parameters=PARAMS, preview_hash=draft["preview_hash"])
            self.assertEqual(closed.status_code, 200, closed.get_json())
            retried = self.server_client.post("/sync/payroll", json=body,
                                               headers={"X-Sync-Key": "isolated-sync-test-key"})
            self.assertEqual(retried.get_json()["events"], closed.get_json()["events"])
        with patch.object(history, "WRITES_ENABLED", False):
            refused, _ = self.request("rate", effective_from="2026-10-01", rate=999)
            self.assertEqual(refused.status_code, 400)
            visible, _ = self.request("preview", date_from="2026-10-01", date_to="2026-10-31", parameters=PARAMS)
            self.assertEqual(visible.get_json()["preview"]["previous"]["amounts"]["base_salary"], 400)
        conn = self.server.get_db_connection()
        self.assertEqual(conn.execute("SELECT salary_rate FROM meta_employees WHERE name='Payroll Test'").fetchone()[0], 999)
        conn.close()

    def test_salary_pdf_does_not_turn_unknown_into_zero(self):
        self.prepare()
        response, _ = self.request("preview", date_from="2026-10-01", date_to="2026-10-31", parameters=PARAMS)
        draft = response.get_json()["preview"]
        pdf = BytesIO()
        payroll_ui.write_pdf(pdf, [draft], self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        text = "\n".join(page.extract_text() for page in PdfReader(pdf).pages)
        self.assertIn("Требует подтверждения", text)
        self.assertIn("Payroll Test", text)
        self.assertNotIn("999.00", text)

    def test_full_sync_carries_ledger_without_reconfirmation(self):
        self.prepare()
        with patch.object(history, "WRITES_ENABLED", True):
            response, _ = self.request("rate", effective_from="2026-10-01", rate=100)
            self.assertEqual(response.status_code, 200)
        self._worker()
        self._worker()
        local = self.desktop.get_db_connection()
        self.assertEqual(len(history.events(local.cursor())), 1)
        self.assertEqual(json.loads(history.events(local.cursor())[0]["event_json"])["rate"], 100)
        local.close()

    def test_desktop_and_server_new_ob_resolve_same_dated_rates(self):
        self.prepare()
        with patch.object(history, "WRITES_ENABLED", True):
            for day, rate in (("2026-10-01", 100), ("2026-10-22", 200)):
                response, _ = self.request("rate", effective_from=day, rate=rate)
                self.assertEqual(response.status_code, 200, response.get_json())
            response, _ = self.request("zone", company="Renatur", object_name="Site",
                                      timezone="Europe/Stockholm")
            self.assertEqual(response.status_code, 200, response.get_json())
        conn = self.server.get_db_connection()
        try:
            server_result = self.server.calculate_ob_payload(
                conn.cursor(), "2026-10-21", "22:00", "04:00", "Payroll Test",
                company="Renatur", object_name="Site")
            incoming = history.events(conn.cursor())
        finally:
            conn.close()
        local = self.desktop.get_db_connection()
        try:
            history.replace_cache(local.cursor(), incoming)
            local.commit()
            result = history.entry_interval(local.cursor(), "Payroll Test", "Renatur", "Site",
                                            "2026-10-21", "22:00", "04:00", 999)
            self.assertEqual(result["segments"], server_result["segments"])
            self.assertEqual({s["base_rate"] for s in result["segments"]}, {100, 200})
        finally:
            local.close()

    def salary_window(self, management_mode=False):
        window = self.desktop.SmartReportApp.__new__(self.desktop.SmartReportApp)
        self.desktop.QMainWindow.__init__(window)
        window.tab_salary = self.desktop.QWidget()
        window.setCentralWidget(window.tab_salary)
        window.setup_salary_tab()
        window.sal_date_from.setText("2026-10-01")
        window.sal_date_to.setText("2026-10-31")
        if not management_mode:
            window.sal_report_mode.setCurrentIndex(1)
        self.addCleanup(window.close)
        return window

    def test_month_buttons_refresh_salary_with_both_dates_at_year_boundary(self):
        window = self.salary_window(management_mode=True)
        from datetime import datetime

        with patch.object(self.desktop, "datetime", wraps=datetime) as clock, \
                patch.object(window, "load_salary_table_template") as refresh:
            clock.now.return_value = datetime(2027, 1, 2, 10)

            def check_period(start, end):
                self.assertEqual((window.sal_date_from.text(), window.sal_date_to.text()), (start, end))

            refresh.side_effect = lambda: check_period("2026-12-01", "2026-12-31")
            window.findChild(self.desktop.QPushButton, "salaryLastMonth").click()
            refresh.assert_called_once_with()
            refresh.reset_mock()
            refresh.side_effect = lambda: check_period("2027-01-01", "2027-01-31")
            window.findChild(self.desktop.QPushButton, "salaryThisMonth").click()
            refresh.assert_called_once_with()

    def payroll_draft(self):
        self.prepare()
        response, _ = self.request("preview", date_from="2026-10-01", date_to="2026-10-31", parameters=PARAMS)
        return response.get_json()["preview"]

    def test_export_button_saves_unknown_unpaid_report_to_selected_path(self):
        draft = self.payroll_draft()
        window = self.salary_window()
        button = next(b for b in window.findChildren(self.desktop.QPushButton)
                      if "Экспорт зарплат" in b.text())
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        window.show()
        self.qt_app.processEvents()
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(payroll_ui, "reports", return_value=[draft]), \
                patch.object(payroll_ui.QFileDialog, "getSaveFileName",
                             return_value=(str(Path(folder)/"chosen.pdf"), "PDF (*.pdf)")) as choose, \
                patch.object(payroll_ui.QMessageBox, "information") as information:
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            choose.assert_called_once()
            information.assert_called_once()
            message = information.call_args.args[2]
            self.assertIn("Payroll Test", message)
            self.assertIn("2026-10-21", message)
            self.assertIn("payroll-one", message)
            self.assertIn("историческая ставка", message)
            self.assertIn(str(Path(folder)/"chosen.pdf"), message)
            reader = PdfReader(Path(folder)/"chosen.pdf")
            self.assertIn("Требует подтверждения", "\n".join(p.extract_text() for p in reader.pages))
        self.assertFalse(draft["paid"])

    def test_export_cancel_does_not_write_or_show_success(self):
        draft = self.payroll_draft()
        with patch.object(payroll_ui, "reports", return_value=[draft]), \
                patch.object(payroll_ui.QFileDialog, "getSaveFileName", return_value=("", "")), \
                patch.object(payroll_ui, "write_pdf") as write, \
                patch.object(payroll_ui.QMessageBox, "information") as information:
            payroll_ui.export(self.salary_window(), self.desktop)
        write.assert_not_called()
        information.assert_not_called()

    def test_export_reports_read_failure_is_logged_and_visible(self):
        window = self.salary_window()
        with patch.object(payroll_ui, "reports", side_effect=sqlite3.OperationalError("ledger unreadable")), \
                patch.object(payroll_ui.QMessageBox, "critical") as critical, \
                self.assertLogs("payroll_ui", level="ERROR") as log:
            payroll_ui.export(window, self.desktop)
        self.assertIn("ledger unreadable", critical.call_args.args[2])
        self.assertIn("ledger unreadable", "\n".join(log.output))

    def test_export_write_failure_is_logged_and_visible(self):
        draft = self.payroll_draft()
        with patch.object(payroll_ui, "reports", return_value=[draft]), \
                patch.object(payroll_ui.QFileDialog, "getSaveFileName", return_value=("locked.pdf", "")), \
                patch.object(payroll_ui, "write_pdf", side_effect=PermissionError("file is open")), \
                patch.object(payroll_ui.QMessageBox, "critical") as critical, \
                patch.object(payroll_ui.QMessageBox, "information") as information, \
                self.assertLogs("payroll_ui", level="ERROR"):
            payroll_ui.export(self.salary_window(), self.desktop)
        self.assertIn("file is open", critical.call_args.args[2])
        information.assert_not_called()

    def seed_management_shift(self):
        conn = self.desktop.get_db_connection()
        conn.execute("INSERT INTO employees(name,salary_rate,is_active) VALUES('Management Test',100,1)")
        conn.execute("""INSERT INTO shifts(sync_id,date,employee,company,object_name,hours,rate,
                      entry_type,start_time,end_time) VALUES('management-one','2026-10-21',
                      'Management Test','Renatur','Site',4,999,'ob','16:00','20:00')""")
        conn.commit()
        self.management_connection = conn
        return conn

    def test_daily_sheet_exports_all_days_with_work_absences_and_unexplained_gaps(self):
        db = self.seed_management_shift()
        db.execute("""INSERT INTO shifts(sync_id,date,employee,company,object_name,hours,rate,entry_type)
                      VALUES('sick-part','2026-10-21','Management Test','Company','Sjuk',4,0,'sick')""")
        db.commit()
        before = list(db.iterdump())
        window = self.salary_window(management_mode=True)
        window.load_salary_table_template()
        window.sal_employee_filter.setCurrentIndex(window.sal_employee_filter.findData("Management Test"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sheet.json"
            pages = []
            def read_preview(source, suggested, parent, *, title):
                pages.append("\n".join(p.extract_text() for p in PdfReader(source).pages))
            def preview(dialog):
                table = dialog.findChild(payroll_ui.QTableWidget)
                self.assertEqual(table.rowCount(), 31)
                self.assertTrue(dialog.windowFlags() & payroll_ui.Qt.WindowType.WindowMaximizeButtonHint)
                pdf = next(b for b in dialog.findChildren(payroll_ui.QPushButton) if "Предпросмотр PDF" in b.text())
                pdf.click()
                dialog.findChild(payroll_ui.QCheckBox).click()
                self.assertTrue(table.isRowHidden(20))
                self.assertFalse(table.isRowHidden(22))
                pdf.click()
                next(b for b in dialog.findChildren(payroll_ui.QPushButton) if "Сохранить" in b.text()).click()
            with patch.object(payroll_ui.QDialog, "exec", preview), \
                    patch.object(payroll_preview, "open_preview", side_effect=read_preview), \
                    patch.object(payroll_ui.QFileDialog, "getSaveFileName", return_value=(str(path), "")), \
                    patch.object(payroll_ui.QMessageBox, "information"):
                window.sal_daily_sheet_btn.click()
            sheet, = json.loads(path.read_text(encoding="utf-8"))["employees"]
        full, issues = pages
        self.assertIn("2026-10-24 · Сб", full)
        self.assertIn("Выходной по графику", full)
        self.assertIn("OB2 +40%", full)
        self.assertIn("2026-10-23 · Пт", issues)
        self.assertNotIn("2026-10-24 · Сб", issues)
        self.assertEqual(sheet["worked_hours"], 4)
        self.assertEqual(sheet["payable_by_category"]["ob2"], 2)
        wednesday, _, friday, saturday = sheet["days"][20:24]
        self.assertEqual((wednesday["worked_hours"], wednesday["absence_hours"]), (4, 4))
        self.assertEqual({s["category"] for s in wednesday["segments"]}, {"day", "ob2", "sick"})
        self.assertEqual((friday["unexplained_hours"], friday["segments"]), (8, []))
        self.assertFalse(saturday["issues"])
        self.assertEqual(list(db.iterdump()), before)

    def test_daily_sheet_respects_personal_days_and_carry_without_shifts(self):
        db = self.seed_management_shift()
        settings = {"version": 1, "schedules": [dict(employee="Management Test", effective_from="2026-01-01",
                    schedule=dict(days=[0, 1, 2, 3], start="07:00", end="16:00",
                                  breaks=[dict(start="12:00", end="13:00")]))]}
        start, end = "2026-10-19", "2026-10-25"
        payroll_ui.norm_path(self.desktop).write_text(json.dumps({
            payroll_ui.norm_key("Management Test", start, end): 2}), encoding="utf-8")
        def sheet_for(left, right):
            reports = payroll_ui.prepared_reports(db.cursor(), left, right, self.desktop, settings=settings)
            report = next(r for r in reports if r["employee"] == "Management Test")
            return report, payroll_ui.payroll_timesheet.employee_sheet(report, settings,
                self.desktop.swedish_public_holidays, 123, payroll_ui.payable_report(report))
        report, original = sheet_for(start, end)
        self.assertEqual(original["days"][4]["status"], "off_schedule")
        payroll_ui.carry.save(payroll_ui.decision_path(self.desktop), report, {"ob2": 1.5}, "2026-11-02", None)
        moved_report, moved = sheet_for(start, end)
        received_report, received = sheet_for("2026-11-02", "2026-11-02")
        self.assertEqual(moved["worked_hours"], 4)
        self.assertEqual(moved["payable_by_category"]["ob2"], .5)
        self.assertEqual(received["payable_by_category"]["ob2"], 1.5)
        self.assertEqual(received["days"][0]["segments"], [])
        self.assertEqual(received["incoming"][0]["target"], "2026-11-02")
        metrics, rows = payroll_ui.daily_summary([moved], [moved_report])
        self.assertEqual(dict(metrics)["К оплате"], "2.5 ч")
        self.assertEqual(dict(metrics)["В будущую зарплату"], "1.5 ч")
        self.assertIn("OB2 +40%", rows[0][-1])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "daily.pdf"
            payroll_ui.write_daily_pdf(path, [moved], start, end, False, metrics, rows,
                                       self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
            pdf = PdfReader(path)
            self.assertNotIn("2026-11-02", pdf.pages[0].extract_text())
            self.assertIn("В зарплату за 2026-11-02", pdf.pages[-1].extract_text())
        incoming, _ = payroll_ui.daily_summary([received], [received_report])
        self.assertEqual(dict(incoming)["Из прошлых периодов"], "1.5 ч")
        warning = dict(moved, payable_by_category=None, period_issues=["Проверить часы"])
        pending, rows = payroll_ui.daily_summary([warning], [moved_report])
        self.assertEqual(dict(pending)["К оплате"], "Требует сверки")
        self.assertIsNone(rows[0][3])

    def test_management_is_default_hours_pdf_and_gui_match_without_confirmation(self):
        conn = self.seed_management_shift()
        before = list(conn.iterdump())
        window = self.salary_window(management_mode=True)
        window.load_salary_table_template()
        row = next(i for i in range(window.table_salary.rowCount())
                   if window.table_salary.item(i, 0).text() == "Management Test")
        self.assertEqual(window.table_salary.item(row, 1).text(), "100.00")
        self.assertEqual(window.table_salary.item(row, 2).text(), "4")
        self.assertEqual(window.table_salary.item(row, 9).text(), "480.00")
        self.assertIn("OB1", window.table_salary.horizontalHeaderItem(4).text())
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        window.show()
        self.qt_app.processEvents()
        button = next(b for b in window.findChildren(self.desktop.QPushButton) if "Экспорт зарплат" in b.text())
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(payroll_ui.QFileDialog, "getSaveFileName",
                             return_value=(str(Path(folder)/"hours.pdf"), "PDF (*.pdf)")), \
                patch.object(payroll_ui.QMessageBox, "information") as information:
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            text = "\n".join(p.extract_text() for p in PdfReader(Path(folder)/"hours.pdf").pages)
            self.assertIn("Предварительный расчёт по текущим ставкам", text)
            self.assertIn("480.00", text)
            self.assertIn("OB1", text)
            self.assertIn("OB2", text)
            self.assertIn("Всего", text)
            self.assertIn("Fortnox", text)
            self.assertNotIn("999.00", text)
            self.assertNotIn("историческая ставка", information.call_args.args[2])
        self.assertEqual(before, list(conn.iterdump()))
        window.sal_report_mode.setCurrentIndex(1)
        self.assertIn("Grundlön", window.table_salary.horizontalHeaderItem(7).text())
        window.sal_report_mode.setCurrentIndex(0)
        self.assertIn("Зарплата", window.table_salary.horizontalHeaderItem(9).text())
        self.assertEqual(before, list(conn.iterdump()))

    def test_management_missing_rate_exports_without_amount_and_no_period_close(self):
        conn = self.seed_management_shift()
        conn.execute("UPDATE employees SET salary_rate=0 WHERE name='Management Test'")
        conn.commit()
        before = list(conn.iterdump())
        window = self.salary_window(management_mode=True)
        items = payroll_ui.selected_reports(window, self.desktop)
        report = next(r for r in items if r["employee"] == "Management Test")
        self.assertIsNone(report["total"])
        pdf = BytesIO()
        payroll_ui.write_pdf(pdf, [report], self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        text = "\n".join(p.extract_text() for p in PdfReader(pdf).pages)
        self.assertIn("Всего", text)
        self.assertIn("Не определено", text)
        self.assertEqual(before, list(conn.iterdump()))

    def preview_pdf_fixture(self, folder):
        conn = self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        source = Path(folder)/"preview.pdf"
        payroll_ui.write_pdf(source, payroll_ui.selected_reports(window, self.desktop),
                             self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        return conn, window, source

    def test_preview_button_opens_all_pages_without_save_picker_and_deletes_temporary_pdf(self):
        conn = self.seed_management_shift()
        before = list(conn.iterdump())
        window = self.salary_window(management_mode=True)
        captured = []
        def inspect(dialog):
            dialog.show()
            self.qt_app.processEvents()
            captured.append(dialog.source)
            text = "\n".join(p.extract_text() for p in PdfReader(dialog.source).pages)
            self.assertIn("Предварительный расчёт по текущим ставкам", text)
            self.assertIn("Fortnox", text)
            self.assertEqual(dialog.document.pageCount(), len(PdfReader(dialog.source).pages))
            dialog.show_page(len(dialog._pages)-1)
            self.assertEqual(dialog._page_index, len(dialog._pages)-1)
            current = dialog.preview.zoomFactor()
            dialog.zoom(1.2)
            self.assertGreater(dialog.preview.zoomFactor(), current)
            buttons = [b.text() for b in dialog.findChildren(self.desktop.QPushButton)]
            self.assertIn("Сохранить как…", buttons)
            self.assertIn("Печать", buttons)
            send = next(b for b in dialog.findChildren(self.desktop.QPushButton) if b.text() == "Отправить бухгалтеру…")
            with patch("accountant_mail_ui.compose") as compose:
                send.click()
                compose.assert_called_once()
                parent, project, period, attachment, _ = compose.call_args.args
                self.assertIs(parent, dialog)
                self.assertIsNone(project)
                self.assertEqual(period, f"{window.sal_date_from.text()} – {window.sal_date_to.text()}")
                self.assertEqual(attachment.read_bytes(), bytes(dialog._buffer.data()))
            dialog.accept()
            return 1
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        window.show()
        self.qt_app.processEvents()
        button = next(b for b in window.findChildren(self.desktop.QPushButton) if b.text() == "Предпросмотр PDF")
        with patch.object(payroll_preview.PayrollPdfPreviewDialog, "exec", inspect), \
                patch.object(payroll_ui.QFileDialog, "getSaveFileName") as picker:
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        picker.assert_not_called()
        self.assertEqual(len(captured), 1)
        self.assertFalse(captured[0].exists())
        self.assertEqual(before, list(conn.iterdump()))

    def test_preview_save_as_copies_identical_pdf_and_cancel_does_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            conn, window, source = self.preview_pdf_fixture(folder)
            before = list(conn.iterdump())
            dialog = payroll_preview.PayrollPdfPreviewDialog(source, Path(folder)/"suggested.pdf", window)
            try:
                target = Path(folder)/"chosen.pdf"
                with patch.object(payroll_preview.QFileDialog, "getSaveFileName", return_value=("", "")), \
                        patch.object(payroll_preview.QMessageBox, "information") as message:
                    dialog.save_as()
                message.assert_not_called()
                self.assertFalse(target.exists())
                with patch.object(payroll_preview.QFileDialog, "getSaveFileName", return_value=(str(target), "")), \
                        patch.object(payroll_preview.QMessageBox, "information") as message:
                    dialog.save_as()
                self.assertEqual(source.read_bytes(), target.read_bytes())
                message.assert_called_once()
                self.assertEqual(before, list(conn.iterdump()))
            finally:
                dialog.release_resources()

    def test_preview_save_failure_is_logged_and_visible(self):
        with tempfile.TemporaryDirectory() as folder:
            _, window, source = self.preview_pdf_fixture(folder)
            dialog = payroll_preview.PayrollPdfPreviewDialog(source, source, window)
            try:
                target = Path(folder) / "locked.pdf"
                with patch.object(payroll_preview.QFileDialog, "getSaveFileName", return_value=(str(target), "")), \
                        patch.object(payroll_preview, "QSaveFile") as save_file, \
                        patch.object(payroll_preview.QMessageBox, "critical") as critical, \
                        patch.object(payroll_preview.QMessageBox, "information") as success, \
                        self.assertLogs("payroll_preview", level="ERROR"):
                    save_file.return_value.open.return_value = False
                    save_file.return_value.errorString.return_value = "file locked"
                    dialog.save_as()
                self.assertIn("file locked", critical.call_args.args[2])
                success.assert_not_called()
            finally:
                dialog.release_resources()

    def test_preview_print_cancel_and_pdf_printer_all_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            conn, window, source = self.preview_pdf_fixture(folder)
            before = list(conn.iterdump())
            dialog = payroll_preview.PayrollPdfPreviewDialog(source, source, window)
            try:
                with patch.object(payroll_preview.QPrintDialog, "exec", return_value=0), \
                        patch.object(dialog, "print_document") as print_document:
                    dialog.print_pdf()
                print_document.assert_not_called()
                printer = payroll_preview.QPrinter()
                printer.setResolution(72)
                printer.setPageOrientation(payroll_preview.QPageLayout.Orientation.Landscape)
                printer.setOutputFormat(payroll_preview.QPrinter.OutputFormat.PdfFormat)
                output = Path(folder)/"print.pdf"
                printer.setOutputFileName(str(output))
                dialog.print_document(printer)
                self.assertEqual(len(PdfReader(output).pages), len(PdfReader(source).pages))
                self.assertTrue(all(p.images for p in PdfReader(output).pages))
                self.assertEqual(before, list(conn.iterdump()))
            finally:
                dialog.release_resources()

    def test_saved_pdf_preview_failure_reports_existing_file(self):
        with tempfile.TemporaryDirectory() as folder:
            _, window, source = self.preview_pdf_fixture(folder)
            original = source.read_bytes()
            from PyQt6.QtGui import QDesktopServices
            with patch.object(payroll_preview, "PayrollPdfPreviewDialog", side_effect=ImportError("viewer missing")), \
                    patch.object(QDesktopServices, "openUrl") as open_url, \
                    patch.object(payroll_preview.QMessageBox, "warning") as warning, \
                    self.assertLogs("payroll_preview", level="ERROR"):
                payroll_preview.open_saved_pdf(source, window)
            open_url.assert_not_called()
            self.assertIs(warning.call_args.args[0], window)
            self.assertIn(str(source), warning.call_args.args[2])
            self.assertIn("viewer missing", warning.call_args.args[2])
            self.assertEqual(source.read_bytes(), original)

    def test_preview_print_dialog_accepts_selected_page_and_reports_print_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            _, window, source = self.preview_pdf_fixture(folder)
            reports = payroll_ui.selected_reports(window, self.desktop)
            payroll_ui.write_pdf(source, reports*60, self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
            dialog = payroll_preview.PayrollPdfPreviewDialog(source, source, window)
            output = Path(folder)/"second-page.pdf"
            def accept_print(print_dialog):
                printer = print_dialog.printer()
                printer.setOutputFormat(payroll_preview.QPrinter.OutputFormat.PdfFormat)
                printer.setOutputFileName(str(output))
                printer.setResolution(72)
                printer.setFromTo(2, 2)
                return payroll_preview.QDialog.DialogCode.Accepted
            try:
                with patch.object(payroll_preview.QPrintDialog, "exec", accept_print):
                    dialog.print_pdf()
                self.assertGreaterEqual(len(PdfReader(source).pages), 2)
                self.assertEqual(len(PdfReader(output).pages), 1)
                with patch.object(payroll_preview.QPrintDialog, "exec", return_value=1), \
                        patch.object(dialog, "print_document", side_effect=RuntimeError("printer offline")), \
                        patch.object(payroll_preview.QMessageBox, "critical") as critical, \
                        self.assertLogs("payroll_preview", level="ERROR"):
                    dialog.print_pdf()
                self.assertIn("printer offline", critical.call_args.args[2])
            finally:
                dialog.release_resources()

    def test_preview_keeps_unknown_ob_warning_and_does_not_confirm_history(self):
        conn = self.seed_management_shift()
        conn.execute("UPDATE shifts SET start_time=NULL,end_time=NULL WHERE sync_id='management-one'")
        conn.commit()
        before = list(conn.iterdump())
        window = self.salary_window(management_mode=True)
        def inspect(dialog):
            text = "\n".join(p.extract_text() for p in PdfReader(dialog.source).pages)
            self.assertIn("Предварительный расчёт", text)
            self.assertIn("OB не определён", text)
            self.assertIn("нет точных временных данных", text)
            self.assertIn("4 ч — OB не определён, учтена только базовая оплата", text)
            self.assertIn("400.00", text)
            self.assertNotIn("Не определено", text)
            return 0
        with patch.object(payroll_preview.PayrollPdfPreviewDialog, "exec", inspect), \
                patch.object(payroll_ui.QFileDialog, "getSaveFileName") as picker:
            payroll_ui.preview(window, self.desktop)
        picker.assert_not_called()
        self.assertEqual(before, list(conn.iterdump()))

    def test_preview_failure_shows_clear_error_and_stays_inside_app(self):
        self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        from PyQt6.QtGui import QDesktopServices
        with patch.object(payroll_preview, "PayrollPdfPreviewDialog", side_effect=RuntimeError("render failed")), \
                patch.object(QDesktopServices, "openUrl") as open_url, \
                patch.object(payroll_ui.QMessageBox, "critical") as critical, \
                self.assertLogs(level="ERROR"):
            payroll_ui.preview(window, self.desktop)
        text = critical.call_args.args[2]
        self.assertIn("render failed", text)
        open_url.assert_not_called()

    def test_preview_generation_error_and_empty_period_are_visible(self):
        window = self.salary_window(management_mode=True)
        with patch.object(payroll_ui, "selected_reports", return_value=[]), \
                patch.object(payroll_ui.QMessageBox, "warning") as warning:
            payroll_ui.preview(window, self.desktop)
        warning.assert_called_once()
        with patch.object(payroll_ui, "selected_reports", side_effect=sqlite3.OperationalError("database unavailable")), \
                patch.object(payroll_ui.QMessageBox, "critical") as critical, \
                self.assertLogs("payroll_ui", level="ERROR"):
            payroll_ui.preview(window, self.desktop)
        self.assertIn("database unavailable", critical.call_args.args[2])

    def test_summary_employee_and_period_filter_shared_by_table_preview_and_export(self):
        conn = self.seed_management_shift()
        conn.execute("INSERT INTO employees(name,salary_rate,is_active) VALUES('Andrii Piskun',200,1)")
        conn.execute("""INSERT INTO shifts(sync_id,date,employee,company,object_name,hours,rate,entry_type,start_time,end_time)
                        VALUES('andrii','2026-10-22','Andrii Piskun','Renatur','Site',2,999,'work','10:00','12:00')""")
        conn.commit()
        before = list(conn.iterdump())
        window = self.salary_window(management_mode=True)
        window.load_salary_table_template()
        self.assertEqual(window.sal_employee_filter.currentText(), "Все сотрудники")
        self.assertEqual(window.table_salary.rowCount(), 3)
        self.assertEqual(window.table_salary.item(2, 0).text(), "ИТОГО")
        self.assertEqual(window.table_salary.item(2, 2).text(), "6")
        self.assertEqual(window.table_salary.item(2, 9).text(), "880.00")
        window.sal_employee_filter.setCurrentIndex(window.sal_employee_filter.findData("Andrii Piskun"))
        self.assertEqual(window.table_salary.rowCount(), 2)
        self.assertEqual(window.table_salary.item(0, 0).text(), "Andrii Piskun")
        self.assertEqual(window.table_salary.item(0, 2).text(), "2")
        self.assertEqual(window.table_salary.item(1, 9).text(), "400.00")
        self.assertEqual([r["employee"] for r in payroll_ui.selected_reports(window, self.desktop)], ["Andrii Piskun"])
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)/"selected.pdf"
            with patch.object(payroll_ui.QFileDialog, "getSaveFileName", return_value=(str(output), "")), \
                    patch.object(payroll_ui.QMessageBox, "information"):
                window.export_salary_to_pdf()
            text = "\n".join(p.extract_text() for p in PdfReader(output).pages)
            self.assertIn("Andrii Piskun", text)
            self.assertNotIn("Management Test", text)
            self.assertEqual(len(PdfReader(output).pages), 1)
            def inspect(dialog):
                preview_text = "\n".join(p.extract_text() for p in PdfReader(dialog.source).pages)
                self.assertEqual(preview_text, text)
                return 0
            with patch.object(payroll_preview.PayrollPdfPreviewDialog, "exec", inspect):
                payroll_ui.preview(window, self.desktop)
        from PyQt6.QtCore import QDate
        window.sal_date_from.setDate(QDate(2026, 10, 21))
        window.sal_date_to.setDate(QDate(2026, 10, 21))
        window.load_salary_table_template()
        self.assertEqual(window.sal_employee_filter.currentData(), "Andrii Piskun")
        self.assertEqual(payroll_ui.selected_reports(window, self.desktop), [])
        self.assertEqual(window.table_salary.rowCount(), 1)
        self.assertEqual(window.table_salary.item(0, 2).text(), "0")
        window.sal_employee_filter.setCurrentIndex(0)
        self.assertEqual(window.table_salary.item(0, 0).text(), "Management Test")
        self.assertEqual(window.table_salary.item(1, 2).text(), "4")
        window.sal_report_mode.setCurrentIndex(1)
        window.sal_employee_filter.setCurrentIndex(window.sal_employee_filter.findData("Andrii Piskun"))
        self.assertEqual(payroll_ui.selected_reports(window, self.desktop), [])
        self.assertEqual(before, list(conn.iterdump()))

    def test_summary_one_page_total_and_unknown_salary_not_partial_success(self):
        conn = self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        items = payroll_ui.selected_reports(window, self.desktop)
        items = [dict(items[0], employee=f"Employee {i:02}") for i in range(12)]
        pdf = BytesIO()
        payroll_ui.write_pdf(pdf, items, self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        reader = PdfReader(pdf)
        self.assertEqual(len(reader.pages), 1)
        text = reader.pages[0].extract_text()
        self.assertIn("ИТОГО", text)
        self.assertIn("5,760.00", text)
        self.assertEqual(payroll_ui.summary_total(items)["worked"], 48)
        items[0] = dict(items[0], total=None)
        self.assertIsNone(payroll_ui.summary_total(items)["total"])
        pdf = BytesIO()
        payroll_ui.write_pdf(pdf, items, self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        self.assertIn("Не определено", PdfReader(pdf).pages[0].extract_text())
        self.assertNotIn("5,280.00", PdfReader(pdf).pages[0].extract_text())

    def test_summary_many_employees_readable_multipage_with_repeated_header_and_one_total(self):
        self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        report = payroll_ui.selected_reports(window, self.desktop)[0]
        pdf = BytesIO()
        payroll_ui.write_pdf(pdf, [dict(report, employee=f"Employee {i:03}") for i in range(100)],
                             self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        reader = PdfReader(pdf)
        self.assertGreater(len(reader.pages), 1)
        self.assertTrue(all("ФИО" in p.extract_text() for p in reader.pages))
        text = "\n".join(p.extract_text() for p in reader.pages)
        self.assertEqual(text.count("ИТОГО"), 1)
        self.assertIn("48,000.00", text)

    def test_summary_rate_is_actual_current_salary_rate_per_employee_and_refreshes(self):
        conn = self.seed_management_shift()
        conn.execute("INSERT INTO employees(name,salary_rate,is_active) VALUES('Andrii Piskun',245.8,1)")
        conn.execute("""INSERT INTO shifts(sync_id,date,employee,company,object_name,hours,rate,entry_type)
                      VALUES('andrii','2026-10-22','Andrii Piskun','Renatur','Site',8,999,'work')""")
        conn.commit()
        window = self.salary_window(management_mode=True)
        window.load_salary_table_template()
        self.assertIn("Ставка", window.table_salary.horizontalHeaderItem(1).text())
        items = payroll_ui.selected_reports(window, self.desktop)
        by_name = {r["employee"]: r for r in items}
        for index, report in enumerate(items):
            self.assertEqual(window.table_salary.item(index, 1).text(), f"{report['rate']:,.2f}")
            self.assertTrue(all(line["rate"] == report["rate"] for line in report["lines"]))
        self.assertEqual(by_name["Andrii Piskun"]["base"], 8*245.8)
        self.assertEqual(window.table_salary.item(len(items), 1).text(), "")
        conn.execute("UPDATE employees SET salary_rate=250 WHERE name='Andrii Piskun'")
        conn.commit()
        window.load_salary_table_template()
        self.assertEqual(window.table_salary.item(0, 1).text(), "250.00")
        self.assertEqual(payroll_ui.selected_reports(window, self.desktop)[0]["base"], 2000)
        self.assertEqual(window.table_salary.item(1, 1).text(), "100.00")
        for rate in (None, 0):
            conn.execute("UPDATE employees SET salary_rate=? WHERE name='Andrii Piskun'", (rate,))
            conn.commit()
            window.load_salary_table_template()
            self.assertEqual(window.table_salary.item(0, 1).text(), "Не задана")
            self.assertIsNone(payroll_ui.selected_reports(window, self.desktop)[0]["total"])
        conn.execute("DELETE FROM employees WHERE name='Andrii Piskun'")
        conn.commit()
        self.assertIsNone(payroll_ui.selected_reports(window, self.desktop)[0]["rate"])

    def test_summary_vector_pdf_embeds_cyrillic_and_twelve_employees_all_columns_fit(self):
        self.seed_management_shift()
        window = self.salary_window(management_mode=True)
        report = payroll_ui.selected_reports(window, self.desktop)[0]
        items = [dict(report, employee=f"Андрей Пискун {i:02}", rate=245.8,
                      absence=dict(atf=1, sick=1, vacation=1, holiday=1, unpaid_leave=1)) for i in range(12)]
        pdf = BytesIO()
        with patch.object(payroll_ui, "LongTable", wraps=payroll_ui.LongTable) as table:
            payroll_ui.write_pdf(pdf, items, self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        reader = PdfReader(pdf)
        self.assertEqual(len(reader.pages), 1)
        page = reader.pages[0]
        self.assertEqual(len(page.images), 1)
        self.assertGreater(page.images[0].image.width, 4 * page.images[0].image.height)
        text = page.extract_text()
        self.assertIn("Андрей Пискун 00", text)
        self.assertIn("245.80", text)
        self.assertIn("Ставка,", text)
        self.assertGreater(float(page.mediabox.width), float(page.mediabox.height))
        font = None
        text_fonts = set()
        for operands, operator in page.get_contents().operations:
            if operator == b"Tf":
                font = operands[0]
                self.assertGreaterEqual(float(operands[1]), 9)
            if operator in (b"Tj", b"TJ"):
                text_fonts.add(font)
        for name in text_fonts:
            definition = page["/Resources"]["/Font"][name].get_object()
            self.assertIn("/ToUnicode", definition)
            descriptor = definition["/FontDescriptor"].get_object()
            self.assertIn("/FontFile2", descriptor)
        widths = table.call_args.kwargs["colWidths"]
        from reportlab.pdfbase.pdfmetrics import stringWidth
        visible_headers = payroll_ui.MANAGEMENT_HEADERS[:11]+payroll_ui.MANAGEMENT_HEADERS[15:]
        self.assertEqual(len(widths), len(visible_headers))
        for header, width in zip(visible_headers, widths):
            self.assertGreaterEqual(width-8, max(stringWidth(w, self.desktop.DEFAULT_FONT_BOLD, 9)
                                                for w in header.split()))

    def test_native_pdf_preview_renders_zoomed_text_and_hidpi_without_page_bitmap_stretch(self):
        from PyQt6.QtCore import QSize
        from PyQt6.QtPdfWidgets import QPdfView
        with tempfile.TemporaryDirectory() as folder:
            _, window, source = self.preview_pdf_fixture(folder)
            dialog = payroll_preview.PayrollPdfPreviewDialog(source, source, window)
            try:
                dialog.show()
                self.qt_app.processEvents()
                self.assertIsInstance(dialog.preview, QPdfView)
                self.assertFalse(hasattr(dialog.preview, "_image"))
                self.assertEqual(dialog.preview.pageMode(), QPdfView.PageMode.MultiPage)
                dialog.set_zoom(2)
                self.assertEqual(dialog.preview.zoomFactor(), 2)
                self.assertEqual(dialog.preview.zoomMode(), QPdfView.ZoomMode.Custom)
                size = dialog.document.pagePointSize(0)
                normal = dialog.document.render(0, QSize(round(size.width()), round(size.height())))
                hidpi = dialog.document.render(0, QSize(round(size.width()*4), round(size.height()*4)))
                self.assertFalse(hidpi.isNull())
                self.assertEqual(hidpi.width(), normal.width()*4)
                self.assertGreater(len(set(hidpi.constBits().asstring(hidpi.sizeInBytes())[::997])), 2)
                self.assertIn("Management Test", dialog.document.getAllText(0).text())
                dialog.set_zoom(1)
                self.assertEqual(dialog.preview.zoomFactor(), 1)
                dialog.show_page(0)
            finally:
                dialog.release_resources()
            source.unlink()
            self.assertFalse(source.exists())

    def test_unknown_ob_details_button_preserves_records_and_shows_saved_times_and_reason(self):
        conn = self.seed_management_shift()
        conn.execute("UPDATE shifts SET start_time=NULL,end_time=NULL WHERE sync_id='management-one'")
        conn.commit()
        before = list(conn.iterdump())
        window = self.salary_window(management_mode=True)
        window.load_salary_table_template()
        self.assertTrue(window.sal_unknown_ob_button.isEnabled())
        self.assertIn("4 ч", window.sal_unknown_ob_button.text())
        rows = payroll_ui.unknown_ob_rows(payroll_ui.selected_reports(window, self.desktop))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["start_time"], rows[0]["end_time"]), (None, None))
        seen = []
        def inspect(dialog):
            table = dialog.findChild(payroll_ui.QTableWidget, "payrollUnknownObTable")
            self.assertEqual(table.rowCount(), 1)
            self.assertEqual(table.item(0, 0).text(), "Management Test")
            self.assertEqual(table.item(0, 1).text(), "2026-10-21")
            self.assertEqual(table.item(0, 3).text(), "4")
            self.assertEqual(table.item(0, 4).text(), "Не сохранено")
            self.assertEqual(table.item(0, 5).text(), "Не сохранено")
            self.assertEqual(table.item(0, 6).text(), "Отсутствуют")
            self.assertIn("начала и окончания", table.item(0, 7).text())
            self.assertEqual(table.item(0, 8).text(), "management-one")
            self.assertFalse(table.item(0, 4).flags() & self.desktop.Qt.ItemFlag.ItemIsEditable)
            seen.append(True)
            return 0
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        window.show()
        self.qt_app.processEvents()
        with patch.object(payroll_ui.QDialog, "exec", inspect):
            QTest.mouseClick(window.sal_unknown_ob_button, Qt.MouseButton.LeftButton)
        self.assertEqual(seen, [True])
        self.assertEqual(before, list(conn.iterdump()))
        conn.execute("UPDATE shifts SET start_time='16:00',end_time='20:00'")
        conn.commit()
        window.load_salary_table_template()
        self.assertFalse(window.sal_unknown_ob_button.isEnabled())
        self.assertEqual(payroll_ui.unknown_ob_rows(payroll_ui.selected_reports(window, self.desktop)), [])

    def test_management_norm_calendar_partial_period_holidays_and_unknown_hours(self):
        conn = self.seed_management_shift()
        conn.execute("UPDATE shifts SET hours=10,start_time=NULL,end_time=NULL,date='2026-12-24'")
        conn.commit()
        window = self.salary_window(management_mode=True)
        from PyQt6.QtCore import QDate
        for start, end, expected in (("2026-10-01", "2026-10-31", 176),
                                     ("2026-12-24", "2026-12-27", 8),
                                     ("2026-12-25", "2026-12-27", 0),
                                     ("2026-12-24", "2026-12-24", 8)):
            window.sal_date_from.setDate(QDate.fromString(start, "yyyy-MM-dd"))
            window.sal_date_to.setDate(QDate.fromString(end, "yyyy-MM-dd"))
            window.load_salary_table_template()
            self.assertIn(f"Норма периода: {expected:g} ч", window.sal_norm_label.text())
        report = payroll_ui.selected_reports(window, self.desktop)[0]
        self.assertEqual((report["worked"], report["norm"], report["above_norm"]), (10, 8, 2))
        self.assertEqual(report["total"], 1000)
        self.assertEqual(window.table_salary.item(0, 10).text(), "2")
        self.assertIn("10 ч — OB не определён, учтена только базовая оплата", window.payroll_history_note.text())
        self.assertEqual(self.desktop.swedish_workday_norm("2026-12-31", "2027-01-06"), 24)
        self.assertEqual(self.desktop.swedish_workday_norm("2026-04-02", "2026-04-06"), 8)

    def test_individual_norm_persists_only_for_employee_exact_period_and_never_changes_pay(self):
        conn = self.seed_management_shift()
        conn.execute("INSERT INTO employees(name,salary_rate,is_active) VALUES('Other',100,1)")
        conn.execute("""INSERT INTO shifts(sync_id,date,employee,company,object_name,hours,rate,entry_type)
                      VALUES('other','2026-10-22','Other','Renatur','Site',1,999,'work')""")
        conn.commit()
        before = list(conn.iterdump())
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(self.desktop.desktop_auth, "app_data_dir", return_value=Path(folder)):
            window = self.salary_window(management_mode=True)
            window.load_salary_table_template()
            def change(dialog):
                selector = dialog.findChild(payroll_ui.QComboBox, "payrollNormEmployee")
                selector.setCurrentText("Management Test")
                dialog.findChild(payroll_ui.QDoubleSpinBox, "payrollNormHours").setValue(2)
                button = next(b for b in dialog.findChildren(payroll_ui.QPushButton) if b.text() == "Сохранить норму")
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                return 0
            with patch.object(payroll_ui.QDialog, "exec", change):
                window.show()
                self.qt_app.processEvents()
                QTest.mouseClick(window.sal_norm_button, Qt.MouseButton.LeftButton)
            self.assertTrue(payroll_ui.norm_path(self.desktop).is_file())
            other_window = self.salary_window(management_mode=True)
            items = payroll_ui.selected_reports(other_window, self.desktop)
            first = next(r for r in items if r["employee"] == "Management Test")
            second = next(r for r in items if r["employee"] == "Other")
            self.assertEqual((first["norm"], first["above_norm"], first["total"]), (2, 2, 480))
            self.assertEqual((second["norm"], second["above_norm"], second["total"]), (176, 0, 100))
            self.assertEqual(payroll_ui.summary_total(items)["above_norm"], 2)
            pdf = BytesIO()
            payroll_ui.write_pdf(pdf, items, self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
            text = PdfReader(pdf).pages[0].extract_text()
            self.assertIn("Сверх нормы", text)
            self.assertIn("Индивидуальная норма: Management Test: 2 ч", text)
            from PyQt6.QtCore import QDate
            other_window.sal_date_to.setDate(QDate(2026, 10, 30))
            self.assertFalse(payroll_ui.selected_reports(other_window, self.desktop)[0]["norm_override"])
            def reset(dialog):
                button = next(b for b in dialog.findChildren(payroll_ui.QPushButton) if b.text() == "Вернуть календарную")
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                return 0
            with patch.object(payroll_ui.QDialog, "exec", reset):
                payroll_ui.edit_norm(window, self.desktop)
            self.assertFalse(payroll_ui.selected_reports(window, self.desktop)[0]["norm_override"])
            self.assertEqual(before, list(conn.iterdump()))

    def test_unknown_base_only_summary_remains_one_page_for_twelve_employees(self):
        conn = self.seed_management_shift()
        conn.execute("UPDATE shifts SET start_time=NULL,end_time=NULL")
        conn.commit()
        window = self.salary_window(management_mode=True)
        report = payroll_ui.selected_reports(window, self.desktop)[0]
        items = [dict(report, employee=f"Employee {i:02}") for i in range(12)]
        pdf = BytesIO()
        payroll_ui.write_pdf(pdf, items, self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        reader = PdfReader(pdf)
        self.assertEqual(len(reader.pages), 1)
        text = reader.pages[0].extract_text()
        self.assertIn("4,800.00", text)
        self.assertIn("Сверх", text)
        self.assertIn("без OB за 48 ч", text)
        self.assertEqual(payroll_ui.summary_total(items)["total"], 4800)

    def test_invalid_norm_file_and_save_failure_are_visible_not_silent_defaults(self):
        self.seed_management_shift()
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(self.desktop.desktop_auth, "app_data_dir", return_value=Path(folder)):
            path = payroll_ui.norm_path(self.desktop)
            path.write_text('{"bad": -1}', encoding="utf-8")
            window = self.salary_window(management_mode=True)
            with patch.object(payroll_ui.QMessageBox, "critical") as critical, \
                    self.assertLogs("payroll_ui", level="ERROR"):
                window.load_salary_table_template()
            self.assertIn("Не удалось прочитать", critical.call_args.args[2])
            self.assertEqual(window.table_salary.rowCount(), 0)
            path.unlink()
            def fail(dialog):
                button = next(b for b in dialog.findChildren(payroll_ui.QPushButton) if b.text() == "Сохранить норму")
                button.click()
                return 0
            with patch.object(payroll_ui.QDialog, "exec", fail), \
                    patch.object(payroll_ui.QSaveFile, "open", return_value=False), \
                    patch.object(payroll_ui.QMessageBox, "critical") as critical, \
                    self.assertLogs("payroll_ui", level="ERROR"):
                payroll_ui.edit_norm(window, self.desktop)
            self.assertIn("Не удалось сохранить", critical.call_args.args[2])
            self.assertFalse(path.exists())

    def test_automatic_payroll_table_pdf_and_details_agree_without_writes(self):
        conn = self.seed_management_shift()
        conn.execute("""INSERT INTO shifts(sync_id,date,employee,company,object_name,hours,rate,entry_type,start_time,end_time)
            VALUES('ordinary','2026-10-21','Management Test','Renatur','Other site',8,999,'work','07:00','16:00'),
                  ('saturday','2026-10-24','Management Test','Renatur','Site',4,999,'ob','08:00','12:00'),
                  ('private','2026-10-25','Management Test','Privat','Site',4,999,'ob','08:00','12:00')""")
        conn.commit()
        before = list(conn.iterdump())
        window = self.salary_window(management_mode=True)
        window.load_salary_table_template()
        report = payroll_ui.selected_reports(window, self.desktop)[0]
        self.assertEqual(report["worked"], 20)
        self.assertEqual(report["categories"]["day"], 12)
        self.assertEqual(report["overtime"], dict(ot_a=1, ot_b=2, ot_c=1, ot_d=0))
        self.assertEqual((report["premium"], report["total"]), (480, 2480))
        self.assertEqual(window.table_salary.item(0, 11).text(), "1")
        pdf = BytesIO()
        payroll_ui.write_pdf(pdf, [report], self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD)
        text = "\n".join(page.extract_text() for page in PdfReader(pdf).pages)
        self.assertIn("2,480.00", text)
        self.assertIn("Övertid A", text)
        self.assertIn("Övertid D", text)
        window.resize(2450, 800)
        window.show()
        self.qt_app.processEvents()
        table = window.table_salary
        for column, intervals in {
            4: ("05:00–06:00",), 5: ("18:00–22:00",), 6: ("22:00–05:00",),
            7: ("00:00–24:00",), 11: ("06:00–17:00",),
            12: ("05:00–06:00", "17:00–19:00"), 13: ("19:00–22:00",),
            14: ("22:00–05:00", "00:00–24:00"),
        }.items():
            for interval in intervals:
                self.assertIn(interval, table.horizontalHeaderItem(column).text())
                self.assertIn(interval, text)
            for compact in (2, 8, 10):
                self.assertGreater(table.columnWidth(column), table.columnWidth(compact))
        from PyQt6.QtWidgets import QDialog, QTableWidget
        def inspect(dialog):
            table = dialog.findChild(QTableWidget)
            self.assertEqual(table.columnCount(), 8)
            labels = [table.item(r, 4).text() for r in range(table.rowCount())]
            self.assertIn("Övertid B +50%", labels)
            return 0
        with patch.object(QDialog, "exec", inspect):
            payroll_ui.show_auto_details(window, self.desktop)
        self.assertEqual(list(conn.iterdump()), before)

    def test_auto_schedule_editor_persists_employee_and_effective_date_only(self):
        conn = self.seed_management_shift()
        before = list(conn.iterdump())
        window = self.salary_window(management_mode=True)
        from PyQt6.QtWidgets import QComboBox, QDialog, QTimeEdit, QPushButton
        from PyQt6.QtCore import QTime
        def edit(dialog):
            employee = dialog.findChild(QComboBox, "payrollAutoEmployee")
            employee.setCurrentIndex(employee.findData("Management Test"))
            dialog.findChild(QTimeEdit, "payrollAuto_start").setTime(QTime(8, 0))
            dialog.findChild(QTimeEdit, "payrollAuto_end").setTime(QTime(17, 0))
            next(b for b in dialog.findChildren(QPushButton) if b.text() == "Сохранить график").click()
            return 0
        with patch.object(QDialog, "exec", edit), patch.object(payroll_ui.QMessageBox, "critical") as critical:
            payroll_ui.edit_auto_schedule(window, self.desktop)
        critical.assert_not_called()
        settings = payroll_ui.read_auto_settings(self.desktop)
        self.assertEqual(len(settings["schedules"]), 1)
        self.assertEqual(settings["schedules"][0]["employee"], "Management Test")
        self.assertEqual(settings["schedules"][0]["effective_from"], "2026-10-01")
        import payroll_auto
        self.assertEqual(payroll_auto.schedule_for(settings, "Management Test", "2026-09-30")["start"], "07:00")
        self.assertEqual(payroll_auto.schedule_for(settings, "Management Test", "2026-10-01")["start"], "08:00")
        self.assertEqual(list(conn.iterdump()), before)

    def test_unknown_ob_details_follow_employee_period_and_show_existing_interval_mismatch(self):
        conn = self.seed_management_shift()
        conn.execute("UPDATE shifts SET hours=3")
        conn.execute("INSERT INTO employees(name,salary_rate,is_active) VALUES('Other',100,1)")
        conn.execute("""INSERT INTO shifts(sync_id,date,employee,company,object_name,hours,rate,entry_type)
                      VALUES('other','2026-10-22','Other','Renatur','Site',8,999,'work')""")
        conn.commit()
        window = self.salary_window(management_mode=True)
        window.load_salary_table_template()
        self.assertEqual(sum(r["hours"] for r in payroll_ui.unknown_ob_rows(
            payroll_ui.selected_reports(window, self.desktop))), 3)
        window.sal_employee_filter.setCurrentIndex(window.sal_employee_filter.findData("Management Test"))
        rows = payroll_ui.unknown_ob_rows(payroll_ui.selected_reports(window, self.desktop))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["start_time"], rows[0]["end_time"]), ("16:00", "20:00"))
        self.assertIn("перерыва", rows[0]["reason"])
        from PyQt6.QtCore import QDate
        window.sal_date_from.setDate(QDate(2026, 10, 22))
        window.sal_date_to.setDate(QDate(2026, 10, 22))
        window.load_salary_table_template()
        self.assertFalse(window.sal_unknown_ob_button.isEnabled())
        self.assertEqual(payroll_ui.unknown_ob_rows(payroll_ui.selected_reports(window, self.desktop)), [])


if __name__ == "__main__":
    unittest.main()
