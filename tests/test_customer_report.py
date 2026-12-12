import importlib
import json
from io import BytesIO
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from pypdf import PdfReader
from customer_report import write_customer_pdf
from qt_test_support import cleanup_new_top_level_widgets, snapshot_top_level_widgets


class CustomerReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            cls.desktop = importlib.import_module("app")
            cls.application = cls.desktop.QApplication.instance() or cls.desktop.QApplication([])

    def setUp(self):
        self._qt_widgets_before = snapshot_top_level_widgets(self.application)
        self.addCleanup(
            cleanup_new_top_level_widgets, self.application, self._qt_widgets_before)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE objects(id INTEGER PRIMARY KEY, company TEXT, name TEXT, markning TEXT,
                rate REAL, transport_rate REAL, sync_id TEXT);
            CREATE TABLE companies(name TEXT);
            INSERT INTO companies VALUES ('Renatur');
            INSERT INTO objects VALUES(39,'Renatur','Tomteboda ÄTA','p1034',520,450,'object-t');
            INSERT INTO objects VALUES(84,'Renatur','HOTEL Djurgården','p1039',520,450,'object-h');
            CREATE TABLE employees(name TEXT, salary_rate REAL);
            INSERT INTO employees VALUES ('Andrii Piskun',245.8);
            CREATE TABLE shifts(id INTEGER PRIMARY KEY, date TEXT, employee TEXT, company TEXT,
                object_name TEXT, hours REAL, rate REAL DEFAULT 0, transport REAL DEFAULT 0,
                invoiced INTEGER DEFAULT 0, hours_confirmed INTEGER NOT NULL DEFAULT 0,
                entry_type TEXT DEFAULT 'work', sync_id TEXT,
                start_time TEXT, end_time TEXT, work_rate_cache REAL DEFAULT 0, comment TEXT,
                customer_pricing TEXT);
            CREATE TABLE ob_segments(id INTEGER PRIMARY KEY,shift_id TEXT,segment_date TEXT,
                start_time TEXT,end_time TEXT,hours REAL,category TEXT,premium_percent REAL,
                multiplier REAL,base_rate REAL,calculated_rate REAL,amount REAL,
                created_at TEXT,updated_at TEXT);
        """)
        self.conn.commit()

        def connection():
            cloned = sqlite3.connect(":memory:")
            self.conn.backup(cloned)
            cloned.row_factory = sqlite3.Row
            return cloned

        self.patcher = patch.object(self.desktop, "get_db_connection", connection)
        self.patcher.start()
        schedules = patch.object(self.desktop.payroll_ui, "read_auto_settings",
                                 return_value={"version": 1, "schedules": []})
        schedules.start()
        self.addCleanup(schedules.stop)
        import swedish_translation
        self.translation = swedish_translation
        swedish_translation.clear_cache()
        self.translator_calls = []
        self.fake_translations = {}

        def fake_request(items, database):
            self.translator_calls.append([text for _, text in items])
            if isinstance(self.fake_translations, Exception):
                raise self.fake_translations
            missing = [text for _, text in items if text not in self.fake_translations]
            if missing:
                raise swedish_translation.TranslationError("Нет связи с сервером перевода.")
            return {identifier: self.fake_translations[text] for identifier, text in items}

        self.translator = patch.object(swedish_translation, "_request", side_effect=fake_request)
        self.translator.start()
        question = patch.object(self.desktop.QMessageBox, "question",
                                side_effect=AssertionError("Unexpected confirmation"))
        question.start()
        self.addCleanup(question.stop)
        self.window = self.desktop.SmartReportApp.__new__(self.desktop.SmartReportApp)
        self.desktop.QMainWindow.__init__(self.window)
        self.window.tab_invoice = self.desktop.QWidget()
        self.window.tab_dagbok = self.desktop.QWidget()
        self.window.setup_invoice_tab()
        self.window.setup_dagbok_tab()
        self.window.inv_comp_cb.setCurrentText("Renatur")
        self.window.inv_obj_cb.setCurrentIndex(self.window.inv_obj_cb.findData(39))
        self.window.inv_date_from.setDate(self.desktop.QDate(2026, 10, 1))
        self.window.inv_date_to.setDate(self.desktop.QDate(2026, 10, 31))

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.translator.stop()
        self.translation.clear_cache()
        self.patcher.stop()
        self.conn.close()

    def test_invoice_period_buttons_clear_previous_preview_and_keep_object(self):
        from datetime import datetime

        self.shift()
        window = self.window
        selected_object = window.inv_obj_cb.currentData()
        window.generate_activity_report()
        self.assertEqual(window.table_invoice.rowCount(), 1)

        with patch.object(self.desktop, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2027, 1, 2, 10)
            window.tab_invoice.findChild(self.desktop.QPushButton, "invoiceLastMonth").click()
            self.assertEqual((window.inv_date_from.text(), window.inv_date_to.text()), ("2026-12-01", "2026-12-31"))
            self.assertEqual(window.table_invoice.rowCount(), 0)
            self.assertIsNone(window._invoice_report)
            self.assertEqual(window.inv_obj_cb.currentData(), selected_object)
            self.assertIn("Период изменён", window.invoice_summary_note.text())

            window.tab_invoice.findChild(self.desktop.QPushButton, "invoiceThisMonth").click()
            self.assertEqual((window.inv_date_from.text(), window.inv_date_to.text()), ("2027-01-01", "2027-01-31"))

            self.shift(day="2026-09-01", object_name="HOTEL Djurgården")
            window.tab_invoice.findChild(self.desktop.QPushButton, "invoiceWholeProject").click()
            self.assertEqual((window.inv_date_from.text(), window.inv_date_to.text()), ("2026-10-21", "2027-01-02"))
            self.assertEqual(window.inv_obj_cb.currentData(), selected_object)

    def shift(self, name="Andrii Piskun", day="2026-10-21", hours=8, rate=0,
              transport=0, kind="work", object_name="Tomteboda ÄTA", comment="Montering", confirmed=True):
        identifier = str(self.conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0] + 1)
        self.conn.execute("""
            INSERT INTO shifts(date,employee,company,object_name,hours,rate,transport,
                entry_type,sync_id,comment)
            VALUES(?,?,'Renatur',?,?,?,?,?,?,?)
        """, (day, name, object_name, hours, rate, transport, kind, identifier, comment))
        if confirmed:
            quote = {"version": 1, "company": "Renatur", "object_name": object_name,
                     "date_from": day, "date_to": day, "source": "Synthetic test contract",
                     "base": rate if rate > 0 else 520, "travel": 450, "ob": {}}
            self.conn.execute("UPDATE shifts SET customer_pricing=? WHERE sync_id=?", (json.dumps(quote), identifier))
        self.conn.commit()
        return identifier

    def ob(self, name="Andrii Piskun", day="2026-10-21", transport=1):
        identifier = self.shift(name, day, 4, transport=transport, kind="ob")
        result = self.desktop.calculate_work_interval(day, "16:00", "20:00", 245.8)
        self.desktop.replace_ob_segments(self.conn.cursor(), identifier, result["segments"])
        self.conn.execute("UPDATE shifts SET start_time='16:00',end_time='20:00' WHERE sync_id=?", (identifier,))
        self.conn.commit()
        return identifier

    def pdf(self, report, **options):
        output = BytesIO()
        write_customer_pdf(
            report, output, self.desktop.DEFAULT_FONT, self.desktop.DEFAULT_FONT_BOLD,
            self.window._journal_description_swedish, **options,
        )
        return PdfReader(output)

    def test_project_assistant_matches_object_and_customer_report(self):
        from assistant_project import shift_summary

        self.shift(hours=3, rate=400)
        self.ob(transport=1)
        report = self.window.generate_invoice()
        overview = self.window._read_object_overview(
            39, "object-t", None, "2026-10-01", "2026-10-31", [], False, False)
        summary = shift_summary(overview, ("2026-10-01", "2026-10-31"))
        self.assertEqual(summary["hours"], overview["hours"])
        self.assertEqual(summary["hours"], report["totals"]["hours"])
        self.assertEqual(summary["ordinary"], report["totals"]["without_ob_hours"])
        self.assertEqual(summary["ob"], 2)
        self.assertEqual(summary["known_subtotal"], report["totals"]["known_subtotal"])
        self.assertEqual(summary["total"], report["totals"]["invoice_total"])
        self.assertEqual(summary["unknown_records"], 1)

    def test_existing_ob_shape_objects_transport_and_pdf_separation(self):
        self.ob()
        self.shift(object_name="HOTEL Djurgården", transport=1)
        before = list(self.conn.iterdump())
        report = self.window.generate_invoice()
        self.assertEqual(report["totals"]["hours"], 4)
        self.assertEqual(report["totals"]["without_ob_hours"], 2)
        self.assertEqual(report["totals"]["ob_categories"], {"weekday_early_evening": 2})
        self.assertEqual(report["totals"]["known_subtotal"], 2530)
        self.assertIsNone(report["totals"]["invoice_total"])
        self.assertEqual(report["recorded_trips"], 1)
        pdf = self.pdf(report)
        self.assertEqual(len(pdf.pages), 2)
        first, journal = [page.extract_text() for page in pdf.pages]
        self.assertIn("Fakturaunderlag", first)
        self.assertIn("Preliminärt totalbelopp", first)
        self.assertIn("2 530,00", first)
        self.assertIn("utan ej fastställda", first)
        self.assertNotIn("Arbetsjournal", first)
        self.assertIn("Arbetsjournal", journal)
        self.assertIn("Montering", journal)
        self.assertNotIn("SEK", journal)
        self.assertNotIn("245", journal)
        self.assertNotIn("Bygger och renoverar i Sthlm AB", first + journal)
        for forbidden in ("Löneunderlag", "1 229", "983", "Начисления", "HOTEL"):
            self.assertNotIn(forbidden, first + journal)
        self.assertEqual(self.window.table_dagbok.rowCount(), 1)
        self.assertIn("4.0", self.window.dag_total_hours_lbl.text())
        self.window.inv_obj_cb.setCurrentIndex(self.window.inv_obj_cb.findData(84))
        hotel = self.window.generate_invoice()
        self.assertEqual(hotel["totals"]["hours"], 8)
        self.assertEqual(hotel["totals"]["invoice_total"], 4610)
        self.assertEqual(hotel["totals"]["hours"] + report["totals"]["hours"], 12)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_week_ten_employees_summary_and_journal_match(self):
        for day in range(5, 12):
            for employee in range(10):
                self.shift(f"Medarbetare {employee:02}", f"2026-10-{day:02}", 8,
                           transport=1 if employee == 0 else 0)
        report = self.window.generate_invoice()
        self.assertEqual(len(report["prepared_rows"]), 10)
        self.assertEqual(len(report["journal_rows"]), 70)
        self.assertEqual(report["totals"]["hours"], 560)
        self.assertEqual(sum(row["hours"] for row in report["journal_rows"]), 560)
        self.assertEqual(report["recorded_trips"], 7)
        self.assertEqual(report["totals"]["transport_amount"], 3150)
        self.assertEqual(report["totals"]["invoice_total"], 294350)
        pdf = self.pdf(report)
        texts = [page.extract_text() for page in pdf.pages]
        self.assertLessEqual(len(texts), 5)
        for employee in range(10):
            self.assertEqual(texts[0].count(f"Medarbetare {employee:02}"), 1)
            self.assertEqual("\n".join(texts[1:]).count(f"Medarbetare {employee:02}"), 7)
        for text in texts[1:]:
            self.assertIn("Datum", text)
            self.assertIn("Arbetsbeskrivning", text)
            self.assertNotIn("SEK", text)
        self.assertIn("Totalt belopp", texts[0])
        self.assertNotIn("PRELIMINÄRT", texts[0])
        self.assertEqual(self.window.table_invoice.rowCount(), 10)
        self.assertEqual(self.window.table_dagbok.rowCount(), 70)

    def test_different_recorded_customer_rates_without_object_fallback(self):
        self.shift(hours=2, rate=500, transport=1)
        self.shift(day="2026-10-22", hours=3, rate=550)
        self.shift(day="2026-10-23", hours=1, rate=0, confirmed=False)
        report = self.window.generate_invoice()
        work = [line for line in report["cost_lines"] if line["label"] == "Arbete"]
        self.assertEqual([(line["quantity"], line["rate"]) for line in work], [(2, 500), (3, 550), (1, None)])
        self.assertIsNone(report["totals"]["work_amount"])
        self.assertIsNone(report["totals"]["invoice_total"])
        self.assertEqual(report["totals"]["known_subtotal"], 3100)
        self.assertEqual(report["recorded_trips"], 1)

    def test_missing_rates_and_missing_segments_keep_full_hours(self):
        self.shift(hours=4, kind="ob", transport=1, confirmed=False)
        self.conn.execute("UPDATE objects SET rate=NULL,transport_rate=NULL WHERE id=39")
        self.conn.commit()
        report = self.window.generate_invoice()
        self.assertEqual(report["totals"]["hours"], 4)
        self.assertIsNone(report["totals"]["invoice_total"])
        self.assertIsNone(report["totals"]["work_amount"])
        self.assertIsNone(report["totals"]["transport_amount"])
        self.assertIsNone(report["prepared_rows"][0]["ob1_hours"])
        self.assertEqual(report["prepared_rows"][0]["hours"], 4)
        text = self.pdf(report).pages[0].extract_text()
        self.assertIn("Ej fastställt", text)
        self.assertIn("Preliminärt totalbelopp", text)

    def test_historical_object_name_and_all_journal_types_share_filters(self):
        self.conn.executescript("""
            CREATE TABLE object_name_history(sync_id TEXT,company TEXT,name TEXT);
            INSERT INTO object_name_history VALUES('object-t','Renatur','Tomteboda tidigare');
        """)
        self.shift(object_name="Tomteboda tidigare", hours=3)
        self.shift(kind="vacation", hours=2)
        self.shift(kind="sick", hours=1)
        self.shift(kind="atf", hours=1)
        self.shift(kind="holiday", hours=2)
        self.shift(day="2026-11-01", hours=10)
        self.shift(object_name="HOTEL Djurgården", hours=8)
        report = self.window.generate_invoice()
        self.assertEqual(report["totals"]["hours"], 3)
        self.assertEqual(len(report["journal_rows"]), 5)
        self.assertEqual(self.window.table_dagbok.rowCount(), 5)
        journal = "\n".join(page.extract_text() for page in self.pdf(report, journal_only=True).pages)
        for label in ("Semester", "Sjukfrånvaro", "Arbetstidsförkortning", "Röda dagar"):
            self.assertIn(label, journal)
        self.assertNotIn("Fakturaunderlag", journal)

    def test_fast_price_includes_ob_and_travel_once(self):
        self.ob()
        self.window.fast_pris_check.setChecked(True)
        self.window.fast_pris_input.setText("3000")
        report = self.window.generate_invoice()
        self.assertEqual(len(report["cost_lines"]), 1)
        self.assertEqual(report["totals"]["invoice_total"], 3000)
        self.assertEqual(report["totals"]["transport_amount"], 0)
        self.assertEqual(report["totals"]["hours"], 4)

    def test_pdf_long_text_escaped_and_no_external_translation(self):
        self.ob()
        self.conn.execute("UPDATE shifts SET comment=?", ("Montering <A> & B. " * 12,))
        self.conn.commit()
        with patch("requests.sessions.Session.request", side_effect=AssertionError("No external translation")):
            report = self.window.generate_invoice()
            journal = self.pdf(report).pages[-1].extract_text()
            self.assertIn("<A> & B", journal)
            for text in ("Демонтаж окон", "Неизвестноеслово", "Демонтаж холодильных камер"):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, "översättas"):
                    self.window._journal_description_swedish(text)

    def test_unified_pages_share_filters_and_keep_journal_export(self):
        self.window.setup_reporting_pages()
        self.assertEqual(self.window.report_pages.count(), 2)
        self.assertIs(self.window.report_pages.widget(1), self.window.tab_dagbok)
        self.assertFalse(hasattr(self.window, "dag_comp_cb"))
        self.assertFalse(hasattr(self.window, "dag_date_from"))
        buttons = [button.text() for button in self.window.tab_invoice.findChildren(self.desktop.QPushButton)]
        self.assertIn("PDF по часам и поездкам", buttons)
        self.assertNotIn("Рассчитать доплаты", buttons)
        self.assertIn("PDF только журнала (SV)", buttons)

    def test_latin_english_and_mixed_descriptions_require_review_offline(self):
        with patch("requests.sessions.Session.request", side_effect=AssertionError("No network")):
            for text in ("Installation of doors", "Painting walls", "demontazh okon",
                         "Montering and painting", "Монтаж and painting"):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, "granska"):
                    self.window._journal_description_swedish(text)
            for text in ("Montering", "Målning av väggar", "Montering <A> & B.", ""):
                self.assertEqual(self.window._journal_description_swedish(text), text)

    def test_english_descriptions_use_existing_per_record_review_without_source_changes(self):
        self.shift(comment="Installation of doors")
        self.shift(day="2026-10-22", comment="Installation of doors")
        before = list(self.conn.iterdump())
        report = self.window.generate_invoice()

        def review(dialog):
            table = dialog.findChild(self.desktop.desktop_ui.ReviewGrid)
            self.assertEqual(table.rowCount(), 2)
            self.assertIn("№1 · 2026-10-21", table.item(0, 0).text())
            self.assertIn("№2 · 2026-10-22", table.item(1, 0).text())
            dialog.findChild(self.desktop.QTextEdit, "journal_translation_1").setPlainText("Montering av dörrar")
            dialog.findChild(self.desktop.QTextEdit, "journal_translation_2").setPlainText("Byte av dörrar")
            dialog.accept()
            return dialog.result()

        with patch.object(self.desktop.JournalTranslationDialog, "exec", review):
            translated = self.window._collect_journal_translations(report)
        self.assertEqual(translated, {"1": "Montering av dörrar", "2": "Byte av dörrar"})
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_other_ob_category_and_unknown_split_are_not_zero(self):
        self.ob()
        self.conn.execute("""
            UPDATE ob_segments SET category='saturday'
            WHERE premium_percent>0
        """)
        self.conn.commit()
        report = self.window.generate_invoice()
        self.assertEqual(report["totals"]["hours"], 4)
        self.assertEqual(report["prepared_rows"][0]["other_ob_categories"], {"saturday": 2})
        text = self.pdf(report).pages[0].extract_text()
        self.assertIn("Varav OB lördag", text)
        self.assertIn("OB lördag – tillägg", text)

    def test_confirmed_translation_is_reused_for_the_same_shift_and_source(self):
        self.shift(comment="Неизвестный перевод")
        report = self.window.generate_invoice()
        row = report["journal_rows"][0]
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "translations.sqlite3")
            connection = sqlite3.connect(database)
            self.translation.save_confirmed_translations(
                connection, [row], {row["sync_id"]: "Arbete på badrum"},
            )
            connection.close()
            with patch.object(
                    self.desktop, "get_db_connection",
                    side_effect=lambda: sqlite3.connect(database)), \
                    patch.object(
                        self.desktop.JournalTranslationDialog, "exec",
                        side_effect=AssertionError("A confirmed translation should be reused")):
                translations = self.window._collect_journal_translations(report)
        self.assertEqual(translations, {row["sync_id"]: "Arbete på badrum"})

    def test_fractional_hours_are_not_truncated_in_views_or_pdf(self):
        self.shift(hours=1.25)
        report = self.window.generate_invoice()
        self.assertEqual(report["totals"]["hours"], 1.25)
        self.assertEqual(report["totals"]["invoice_total"], 650)
        self.assertEqual(self.window.table_invoice.item(0, 1).text(), "1.25")
        self.assertEqual(self.window.table_dagbok.item(0, 3).text(), "1.25 ч")
        self.assertIn("1.25", self.window.dag_total_hours_lbl.text())
        pdf = self.pdf(report)
        for page in pdf.pages:
            self.assertIn("1,25", page.extract_text())

    def test_journal_shows_saved_status_and_refreshes_it_after_sync(self):
        for day in ("2026-10-21", "2026-10-22", "2026-10-23"):
            self.shift(day=day)
        self.conn.execute("UPDATE shifts SET invoiced=1, hours_confirmed=1 WHERE date='2026-10-21'")
        self.conn.execute("UPDATE shifts SET hours_confirmed=1 WHERE date='2026-10-22'")
        self.conn.commit()
        before = list(self.conn.iterdump())
        window = self.window
        journal = window.table_dagbok
        theme = self.desktop.desktop_theme
        window.generate_activity_report()
        self.assertEqual(journal.horizontalHeaderItem(6).text(), "Статус часов / счёта")
        self.assertFalse(journal.isColumnHidden(6))
        self.assertEqual([journal.item(index, 6).text() for index in range(3)],
                         ["Выставлен в счёт", "Часы подтверждены", "В работе"])
        self.assertEqual(journal.item(0, 0).data(theme.BACKGROUND_ROLE), theme.SHIFT_INVOICED_BG)
        self.assertEqual(journal.item(1, 6).data(theme.BACKGROUND_ROLE), theme.SHIFT_CONFIRMED_BG)
        self.assertIsNone(journal.item(2, 6).data(theme.BACKGROUND_ROLE))
        self.assertEqual(list(self.conn.iterdump()), before)

        self.conn.execute("UPDATE shifts SET invoiced=1 WHERE date='2026-10-23'")
        self.conn.commit()
        window._manual_sync_requested = False
        with patch.object(window, "load_shifts_history") as history:
            window._on_sync_completed(True, 0, 0, 0, 0, 0, "", "", "", shift_data_changed=True)
        history.assert_called_once()
        self.assertEqual(journal.item(2, 6).text(), "Выставлен в счёт")
        self.assertEqual(journal.item(2, 0).data(theme.BACKGROUND_ROLE), theme.SHIFT_INVOICED_BG)
        self.assertEqual(window._invoice_report["totals"]["hours"], 24)

    def test_activity_pdf_hides_unconfirmed_costs_and_payroll_details(self):
        self.ob(transport=1)
        report = self.window.generate_activity_report()
        pages = self.pdf(report, activity_only=True).pages
        self.assertLessEqual(len(pages), 2)
        text = "\n".join(page.extract_text() for page in pages)
        self.assertIn("Arbetstidsrapport", text)
        self.assertIn("Antal resor", text)
        self.assertIn("OB2 2,0 h", text)
        self.assertIn("Resor", text)
        self.assertIn("1", text)
        self.assertNotIn("1,0", text)
        self.assertIn("Ordinarie arbete", text)
        self.assertIn("16:00–20:00", text)
        self.assertIn("Montering", text)
        self.assertIn("Faktisk tid", text)
        for forbidden in ("20%", "40%", "SEK", "245,8", "№1", "Pris (", "tillägg – OB"):
            self.assertNotIn(forbidden, text)

    def test_activity_pdf_first_page_has_distinct_issuer_object_and_customer_details(self):
        self.shift()
        report = self.window.generate_activity_report()
        pages = self.pdf(report, activity_only=True).pages
        self.assertEqual(len(pages), 1)
        text = " ".join(pages[0].extract_text().split())
        issuer = "Bygger och renoverar i Sthlm AB"
        self.assertIn(issuer, text)
        self.assertIn("Arbetstidsrapport", text)
        self.assertIn("Objekt: Tomteboda ÄTA", text)
        self.assertIn("Beställare: Renatur", text)
        self.assertIn("Period: 2026-10-01 – 2026-10-31", text)
        self.assertLess(text.index(issuer), text.index("Arbetstidsrapport"))
        self.assertLess(text.index("Arbetstidsrapport"), text.index("Objekt:"))
        self.assertLess(text.index("Objekt:"), text.index("Beställare:"))

    def test_activity_pdf_wraps_long_object_and_repeats_header_on_later_pages(self):
        object_name = (
            "Tallvagen 11 1:116, Lidingö Kjell ÄTA — "
            "renovering och kompletterande arbeten i befintlig byggnad, "
            "inklusive gemensamma utrymmen, installationer, materialleveranser, "
            "markarbeten, samordning och avslutande besiktning"
        )
        self.conn.execute("UPDATE objects SET name=? WHERE id=39", (object_name,))
        self.conn.commit()
        for index in range(75):
            self.shift(
                day="2026-10-21" if index % 2 == 0 else "2026-10-22",
                name=f"Employee {index:02d}", object_name=object_name,
            )
        report = self.window.generate_activity_report()
        pdf = self.pdf(report, activity_only=True)
        self.assertGreater(len(pdf.pages), 1)
        issuer = "Bygger och renoverar i Sthlm AB"
        for page in pdf.pages:
            text = " ".join(page.extract_text().split())
            self.assertIn(issuer, text)
            self.assertIn("Objekt:", text)
            self.assertIn("Period: 2026-10-01 – 2026-10-31", text)
            self.assertIn("Datum", text)
        normalized_object_name = " ".join(object_name.split())
        for page in pdf.pages:
            text = " ".join(page.extract_text().split())
            self.assertIn(normalized_object_name, text)

    def test_activity_pdf_separates_ordinary_ob_and_transport_without_double_count(self):
        ordinary_id = self.shift(
            day="2026-10-26", hours=5, transport=1, comment="Демонтаж стен",
        )
        for index in range(8):
            self.ob(
                name=f"Employee {index}", day="2026-10-28" if index < 4 else "2026-10-29",
                transport=1 if index < 3 else 0,
            )
        report = self.window.generate_activity_report()
        self.assertEqual(report["totals"]["hours"], 37)
        report["journal_translations"] = {
            row["sync_id"]: (
                "Demontering av väggar" if row["sync_id"] == ordinary_id
                else "Demontering av träbalkar"
            )
            for row in report["journal_rows"]
        }

        pdf = self.pdf(report, activity_only=True)
        self.assertEqual(len(pdf.pages), 1)
        text = pdf.pages[0].extract_text()
        for expected in (
            "Ordinarie arbete", "21,0 h", "OB-tid", "OB2 16,0 h",
            "Totalt arbete", "37,0 h", "Antal resor", "4 resor", "OB-arbete",
            "16:00–20:00", "Resor", "Demontering av väggar", "Demontering av träbalkar",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("4,0 resor", text)
        self.assertNotIn("Ej angivet", text)
        for forbidden in ("20%", "SEK", "Pris", "245,8"):
            self.assertNotIn(forbidden, text)

    def test_project_pdf_classifies_evening_weekend_overtime_and_unknown(self):
        evening = self.shift(day="2026-10-19", hours=8, kind="ob")
        weekend = self.shift(day="2026-10-24", hours=4, kind="ob")
        self.shift(day="2026-10-20", hours=8, object_name="HOTEL Djurgården")
        extra = self.shift(day="2026-10-20", hours=2, kind="work")
        self.shift(day="2026-10-22", hours=1, kind="ob")
        self.conn.executemany("UPDATE shifts SET start_time=?, end_time=? WHERE sync_id=?",
                              [("15:30", "23:30", evening), ("08:00", "12:00", weekend),
                               ("17:00", "19:00", extra)])
        self.conn.commit()
        report = self.window.generate_activity_report()
        self.assertEqual(report["activity_hours"], dict(day=2.5, ob2=4, ob3=1.5,
                                                         helg=4, ot_b=2, unknown=1))
        page = " ".join(self.pdf(report, activity_only=True).pages[0].extract_text().split())
        for summary in ("OB3 natt 1,5 h", "OB helg 4,0 h", "Övertid B 2,0 h",
                        "Ej klassificerad tid 1,0 h", "Totalt arbete 15,0 h"):
            self.assertIn(summary, page)

    def test_activity_pdf_rejects_mismatch_between_ordinary_ob_and_total_hours(self):
        self.ob()
        report = self.window.generate_activity_report()
        report["totals"]["hours"] += 1
        with self.assertRaisesRegex(ValueError, "stämmer inte"):
            self.pdf(report, activity_only=True)

    def test_activity_report_ignores_saved_customer_allocation_without_changing_history(self):
        identifier = self.ob(transport=1)
        allocation = {
            "version": 1,
            "company": "Renatur",
            "object_name": "Tomteboda ÄTA",
            "date_from": "2026-10-21",
            "date_to": "2026-10-21",
            "source": "Unconfirmed historical allocation",
            "base": 520,
            "travel": 450,
            "ob": {},
            "supplement_allocation": {
                "base": 520,
                "scheme": "ob",
                "parts": [{
                    "bucket": "17-19", "hours": 2, "percent": 20,
                    "base_amount": 1040, "premium_amount": 208, "total": 1248,
                }],
            },
        }
        self.conn.execute(
            "UPDATE shifts SET customer_pricing=? WHERE sync_id=?",
            (json.dumps(allocation), identifier),
        )
        self.conn.commit()
        before = list(self.conn.iterdump())

        report = self.window.generate_activity_report()
        self.assertNotIn("customer_pricing", report["journal_rows"][0])
        self.assertFalse({"cost_lines", "supplement_details", "interval_details"} & report.keys())
        text = "\n".join(page.extract_text() for page in self.pdf(report, activity_only=True).pages)
        self.assertIn("16:00–20:00", text)
        self.assertIn("Montering", text)
        for forbidden in ("Unconfirmed historical allocation", "20%", "1 248", "SEK"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_invalid_filters_clear_both_views_and_journal_totals(self):
        self.shift(hours=8)
        self.window.generate_invoice()
        self.window.inv_date_from.setDate(self.desktop.QDate(2026, 11, 1))
        with patch.object(self.desktop.QMessageBox, "warning") as warning:
            self.assertIsNone(self.window.generate_invoice())
        warning.assert_called_once()
        self.assertEqual(self.window.table_invoice.rowCount(), 0)
        self.assertEqual(self.window.table_dagbok.rowCount(), 0)
        self.assertIn("0.0", self.window.dag_total_hours_lbl.text())
        self.assertIsNone(self.window._invoice_report)

    def test_combined_and_preserved_journal_buttons_use_shared_export(self):
        self.ob()
        self.window.setup_reporting_pages()
        before = list(self.conn.iterdump())
        exported = []

        def write(report, filepath, font, bold_font, translate, *, journal_only=False, activity_only=False):
            exported.append((journal_only, activity_only, self.pdf(
                report, journal_only=journal_only, activity_only=activity_only,
            )))

        with (
            patch.object(self.desktop, "write_customer_pdf", side_effect=write),
            patch.object(self.desktop.os, "makedirs"),
            patch.object(self.desktop, "open_saved_pdf") as preview,
            patch.object(self.desktop.QMessageBox, "information"),
            patch.object(self.desktop.QMessageBox, "critical") as critical,
        ):
            for label in ("PDF по часам и поездкам", "PDF только журнала (SV)"):
                button = next(
                    button for button in self.window.tab_invoice.findChildren(self.desktop.QPushButton)
                    if button.text() == label
                )
                button.click()
        critical.assert_not_called()
        self.assertEqual(
            [call.kwargs["title"] for call in preview.call_args_list],
            ["Отчёт по часам и поездкам", "Журнал работ"],
        )
        self.assertTrue(all(call.args[1] is self.window for call in preview.call_args_list))
        with patch("customer_report_mail.compose_report") as compose:
            preview.call_args_list[0].kwargs["send_report"](self.window, "report.pdf", b"selected PDF")
        self.assertEqual(compose.call_args.args[:3], (self.window, "report.pdf", b"selected PDF"))
        self.assertIn("Arbetstidsrapport", compose.call_args.args[3])
        self.assertEqual(
            [(journal_only, activity_only, len(pdf.pages)) for journal_only, activity_only, pdf in exported],
            [(False, True, 1), (True, True, 1)],
        )
        fragments = []
        exported[0][2].pages[0].extract_text(
            visitor_text=lambda text, cm, tm, font, size: fragments.append((text, size)),
        )
        self.assertTrue(any("Totalt arbete" in text for text, _size in fragments))
        combined = "\n".join(page.extract_text() for page in exported[0][2].pages)
        self.assertIn("Ordinarie arbete", combined)
        self.assertIn("OB2 2,0 h", combined)
        self.assertNotIn("Preliminärt totalbelopp", combined)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_pdf_export_checks_swedish_text_before_writing_activity_only_report(self):
        self.ob()
        before = list(self.conn.iterdump())
        sequence = []
        written = []

        def translated(report):
            sequence.append("translate")
            return {report["journal_rows"][0]["sync_id"]: "Demontering av dörrar"}

        def write(report, _path, font, bold_font, translate, *, journal_only=False, activity_only=False):
            sequence.append("write")
            written.append((journal_only, activity_only, self.pdf(
                report, journal_only=journal_only, activity_only=activity_only,
            )))

        with (
            patch.object(self.window, "_collect_journal_translations", side_effect=translated),
            patch.object(self.desktop, "write_customer_pdf", side_effect=write),
            patch.object(self.desktop.os, "makedirs"),
            patch.object(self.desktop, "open_saved_pdf"),
            patch.object(self.desktop.QMessageBox, "information"),
            patch.object(self.desktop.QMessageBox, "critical") as critical,
        ):
            self.window.export_invoice_to_pdf()
        critical.assert_not_called()
        self.assertEqual(sequence, ["translate", "write"])
        self.assertEqual(len(written), 1)
        self.assertTrue(written[0][1])
        text = "\n".join(page.extract_text() for page in written[0][2].pages)
        self.assertIn("Demontering av dörrar", text)
        self.assertNotIn("Montering", text)
        self.assertNotIn("SEK", text)
        self.assertNotIn("cost_lines", self.window._invoice_report)
        self.assertTrue(self.window.table_invoice.isColumnHidden(2))
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_hotel_entire_october_real_descriptions_export_without_changing_source(self):
        descriptions = [
            ("2026-10-20", 8, "Демонтаж,дверей и внутренних окон комнат"),
            ("2026-10-21", 8, "Демонтаж кухонных витяжок,демонтаж вентиляции и водяных труб"),
            ("2026-10-22", 6, "Демонтаж вентиляциии"),
        ]
        for day, hours, comment in descriptions:
            self.shift(day=day, hours=hours, transport=1, object_name="HOTEL Djurgården", comment=comment)
        self.window.inv_obj_cb.setCurrentIndex(self.window.inv_obj_cb.findData(84))
        before = list(self.conn.iterdump())
        report = self.window.generate_invoice()
        self.assertEqual(report["totals"]["hours"], 22)
        self.assertEqual(report["totals"]["work_amount"], 11440)
        self.assertEqual(report["totals"]["transport_amount"], 1350)
        self.assertEqual(report["totals"]["invoice_total"], 12790)
        with patch("requests.sessions.Session.request", side_effect=AssertionError("No network")):
            self.fake_translations = {
                "Демонтаж,дверей и внутренних окон комнат": "Demontering av dörrar och invändiga fönster i rummen",
                "Демонтаж кухонных витяжок,демонтаж вентиляции и водяных труб":
                    "Demontering av köksfläktar, ventilation och vattenrör",
                "Демонтаж вентиляциии": "Demontering av ventilation",
            }
            shown = []

            def review(dialog):
                shown.append(dialog.table.rowCount())
                self.assertFalse(dialog.retry_button.isEnabled())
                dialog.accept()
                return dialog.result()

            with patch.object(self.desktop.JournalTranslationDialog, "exec", review):
                translated = self.window._collect_journal_translations(report)
        self.assertEqual(shown, [3])
        text = "\n".join(page.extract_text() for page in self.pdf({**report, "journal_translations": translated}).pages)
        self.assertIn("dörrar och invändiga fönster i rummen", text)
        self.assertIn("köksfläktar, ventilation och vattenrör", text)
        for day, _, _ in descriptions:
            self.assertIn(day, text)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_known_mixed_examples_are_translated_whole_not_by_dictionary(self):
        self.shift(comment="Демонтаж холодильных камер")
        self.shift(day="2026-10-22", comment="Демонтаж труб отопления")
        before = list(self.conn.iterdump())
        report = self.window.generate_invoice()
        self.fake_translations = {
            "Демонтаж холодильных камер": "Demontering av kylrum",
            "Демонтаж труб отопления": "Demontering av värmerör",
        }
        seen = []

        def review(dialog):
            for number in (1, 2):
                seen.append(dialog.findChild(self.desktop.QTextEdit, "journal_translation_" + str(number)).toPlainText())
            self.assertIn("Перевод ИИ", dialog.table.item(0, 0).text())
            self.assertIn("проверьте смысл", dialog.table.item(0, 0).text())
            dialog.accept()
            return dialog.result()

        with patch.object(self.desktop.JournalTranslationDialog, "exec", review):
            translated = self.window._collect_journal_translations(report)
        self.assertEqual(seen, ["Demontering av kylrum", "Demontering av värmerör"])
        self.assertEqual(self.translator_calls, [["Демонтаж холодильных камер", "Демонтаж труб отопления"]])
        self.assertEqual(translated, {"1": "Demontering av kylrum", "2": "Demontering av värmerör"})
        journal = self.pdf({**report, "journal_translations": translated}).pages[-1].extract_text()
        self.assertIn("Demontering av kylrum", journal)
        self.assertIn("Demontering av värmerör", journal)
        self.assertNotIn("холодильных", journal)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertFalse(hasattr(self.desktop, "translate_to_swedish"))

    def test_review_hover_does_not_scroll_and_validation_reveals_first_gap(self):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtTest import QTest
        self.shift(comment="Стропила")
        row = self.window.generate_invoice()["journal_rows"][0]
        rows = [dict(row, id=i, sync_id=str(i), comment=t)
                for i, t in enumerate(["Незнакомый текст", "Стропила", "Каркас"] + ["Крыша"] * 9)]
        entries = self.window._machine_translate_rows(rows)
        self.assertEqual([e[1] for e in entries[:4]], ["", "Taksparrar", "Stomme", "Tak"])
        self.assertEqual(self.translator_calls, [["Незнакомый текст"]])
        dialog = self.desktop.JournalTranslationDialog(entries, self.window, retry=self.window._machine_translate_rows)
        dialog.show()
        self.application.processEvents()
        table = dialog.table
        self.assertFalse(table.hasAutoScroll())
        bar = table.verticalScrollBar()
        bar.setValue(bar.maximum())
        start = bar.value()
        self.assertGreater(start, 0)
        for y in (2, table.viewport().height()-2, 1):
            QTest.mouseMove(table.viewport(), QPoint(18, y))
        QTest.qWait(120)
        self.assertEqual(bar.value(), start)
        dialog.ok_button.click()
        self.assertEqual(bar.value(), 0)
        self.assertIn("№0", dialog.error_label.text())
        dialog.retry_button.click()
        self.assertIn("Нет связи", dialog.error_label.text())
        self.fake_translations = {"Незнакомый текст": "Okänd text"}
        dialog.retry_button.click()
        self.assertEqual(dialog._editors[0][1].toPlainText(), "Okänd text")
        dialog.ok_button.click()
        self.assertEqual(dialog.result(), self.desktop.QDialog.DialogCode.Accepted)

    def test_roof_is_local_and_survives_failed_translation_of_other_work(self):
        self.shift(comment="Крыша")
        self.shift(day="2026-10-22", comment="КРЫША.")
        self.shift(day="2026-10-23", comment="Крыша 12 м²")
        report = self.window.generate_invoice()
        self.fake_translations = self.translation.TranslationError("Ошибка HTTP 503")

        def review(dialog):
            editors = [editor for _, editor in dialog._editors]
            self.assertEqual([e.toPlainText() for e in editors], ["Tak", "Tak", ""])
            self.assertIn("словарь", dialog.table.item(0, 0).text())
            self.assertIn("503", dialog.table.item(2, 0).text())
            editors[0].setPlainText("Yttertak")
            self.fake_translations = {"Крыша 12 м²": "Tak 12 m²"}
            dialog.retry_button.click()
            dialog.accept()
            return dialog.result()

        with patch.object(self.desktop.JournalTranslationDialog, "exec", review):
            translated = self.window._collect_journal_translations(report)
        self.assertEqual(translated, {"1": "Yttertak", "2": "Tak", "3": "Tak 12 m²"})
        self.assertEqual(self.translator_calls, [["Крыша 12 м²"], ["Крыша 12 м²"]])

    def test_translator_failure_then_retry_keeps_manual_edits_and_record_binding(self):
        self.shift(comment="Монтаж вентиляции и уборка")
        self.shift(day="2026-10-22", comment="Демонтаж плитки 12 м2")
        self.shift(day="2026-10-23", comment="Монтаж вентиляции и уборка")
        report = self.window.generate_invoice()

        def review(dialog):
            editors = [dialog.findChild(self.desktop.QTextEdit, "journal_translation_" + str(n)) for n in (1, 2, 3)]
            self.assertEqual([editor.toPlainText() for editor in editors], ["", "", ""])
            self.assertIn("Ошибка перевода: Нет связи", dialog.table.item(0, 0).text())
            self.assertIn("Нет связи", dialog.table.item(1, 0).text())
            self.assertTrue(dialog.retry_button.isEnabled())
            editors[1].setPlainText("Rivning av kakel 12 m²")
            self.fake_translations = {"Монтаж вентиляции и уборка": "Montering av ventilation och städning"}
            dialog.retry_button.click()
            self.assertEqual([editor.toPlainText() for editor in editors], [
                "Montering av ventilation och städning", "Rivning av kakel 12 m²",
                "Montering av ventilation och städning"])
            self.assertFalse(dialog.retry_button.isEnabled())
            dialog.accept()
            return dialog.result()

        with patch.object(self.desktop.JournalTranslationDialog, "exec", review):
            translated = self.window._collect_journal_translations(report)
        self.assertEqual(translated, {"1": "Montering av ventilation och städning", "2": "Rivning av kakel 12 m²",
                                      "3": "Montering av ventilation och städning"})
        self.assertEqual(self.translator_calls[-1], ["Монтаж вентиляции и уборка"])

    def test_doubtful_translation_is_flagged_not_cached_and_needs_confirmation(self):
        self.shift(comment="Монтаж 12 радиаторов DN20")
        report = self.window.generate_invoice()
        self.fake_translations = {"Монтаж 12 радиаторов DN20": "Montering av radiatorer"}
        answers = iter([self.desktop.QMessageBox.StandardButton.No, self.desktop.QMessageBox.StandardButton.Yes])

        def review(dialog):
            self.assertIn("Требует проверки", dialog.table.item(0, 0).text())
            self.assertIn("12", dialog.table.item(0, 0).text())
            self.assertIn("DN20", dialog.table.item(0, 0).text())
            self.assertTrue(dialog.retry_button.isEnabled())
            with patch.object(self.desktop.QMessageBox, "question", side_effect=lambda *a: next(answers)) as question:
                dialog.accept()
                self.assertNotEqual(dialog.result(), self.desktop.QDialog.DialogCode.Accepted)
                self.assertEqual(dialog.translations, {})
                dialog.accept()
            self.assertIn("DN20", question.call_args.args[2])
            return dialog.result()

        with patch.object(self.desktop.JournalTranslationDialog, "exec", review):
            translated = self.window._collect_journal_translations(report)
        self.assertEqual(translated, {"1": "Montering av radiatorer"})
        self.assertEqual(self.translation._cache, {})

    def test_mixed_language_and_swedish_rows_route_correctly(self):
        self.shift(comment="Montering av dörrar")
        self.shift(day="2026-10-22", comment="Монтаж and painting")
        self.shift(day="2026-10-23", comment="Demontering av холодильных камер")
        report = self.window.generate_invoice()
        self.fake_translations = {
            "Монтаж and painting": "Montering och målning",
            "Demontering av холодильных камер": "Demontering av kylrum",
        }

        def review(dialog):
            self.assertEqual(dialog.table.rowCount(), 2)
            self.assertIsNone(dialog.findChild(self.desktop.QTextEdit, "journal_translation_1"))
            dialog.accept()
            return dialog.result()

        with patch.object(self.desktop.JournalTranslationDialog, "exec", review):
            translated = self.window._collect_journal_translations(report)
        self.assertEqual(translated, {"1": "Montering av dörrar", "2": "Montering och målning",
                                      "3": "Demontering av kylrum"})

    def test_full_object_report_prefills_known_phrases_and_reuses_confirmed_text_offline(self):
        self.shift(comment="Демонтаж стёкол.")
        self.shift(day="2026-10-22", comment="Демонтаж стен 24 секции")
        self.shift(day="2026-10-23", comment="Подготовка стекла к демонтажу")
        self.shift(day="2026-10-24", comment="")
        self.shift(day="2026-10-25", comment="Demontering av ventilation")
        report = self.window.generate_invoice()
        self.translation.save_confirmed_translations(
            self.conn, report["journal_rows"], {"3": "Förberedelse inför demontering av glas"},
        )
        before = list(self.conn.iterdump())

        def review(dialog):
            self.assertEqual(dialog.table.rowCount(), 2)
            first = dialog.findChild(self.desktop.QTextEdit, "journal_translation_1")
            second = dialog.findChild(self.desktop.QTextEdit, "journal_translation_2")
            self.assertEqual(first.toPlainText(), "Demontering av glas")
            self.assertEqual(second.toPlainText(), "")
            dialog.accept()
            return dialog.result()

        with patch.object(self.desktop.JournalTranslationDialog, "exec", review):
            translations = self.window._collect_journal_translations(report, allow_draft=True)
        self.assertEqual(translations, {
            "1": "Demontering av glas",
            "3": "Förberedelse inför demontering av glas",
            "5": "Demontering av ventilation",
        })
        self.assertEqual(self.translator_calls, [])
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_manual_review_identifies_record_and_only_changes_pdf_translation(self):
        self.shift(comment="Неизвестноеслово <A>")
        self.shift(day="2026-10-22", comment="Неизвестноеслово <A>")
        before = list(self.conn.iterdump())
        report = self.window.generate_invoice()

        def review(dialog):
            table = dialog.findChild(self.desktop.desktop_ui.ReviewGrid)
            self.assertEqual(table.rowCount(), 2)
            self.assertIn("№1 · 2026-10-21", table.item(0, 0).text())
            self.assertIn("Andrii Piskun", table.item(0, 0).text())
            self.assertIn("Tomteboda", table.item(0, 0).text())
            self.assertEqual(table.item(0, 1).text(), "Неизвестноеслово <A>")
            self.assertFalse(table.item(0, 1).flags() & self.desktop.Qt.ItemFlag.ItemIsEditable)
            for number, translated in ((1, "Granskat arbete <A>"), (2, "Annat granskat arbete")):
                dialog.findChild(self.desktop.QTextEdit, "journal_translation_" + str(number)).setPlainText(translated)
            dialog.accept()
            return dialog.result()

        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "translations.sqlite3")
            with patch.object(
                    self.desktop, "get_db_connection",
                    side_effect=lambda: sqlite3.connect(database)), \
                    patch.object(self.desktop.JournalTranslationDialog, "exec", review):
                translated = self.window._collect_journal_translations(report)
            connection = sqlite3.connect(database)
            try:
                self.assertEqual(
                    self.translation.load_confirmed_translations(
                        connection, report["journal_rows"],
                    ),
                    translated,
                )
            finally:
                connection.close()
        self.assertEqual(translated, {"1": "Granskat arbete <A>", "2": "Annat granskat arbete"})
        journal = self.pdf({**report, "journal_translations": translated}).pages[-1].extract_text()
        self.assertIn("Granskat arbete <A>", journal)
        self.assertIn("Annat granskat arbete", journal)
        self.assertNotIn("journal_translations", report)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_manual_review_requires_nonempty_translation_without_cyrillic(self):
        self.shift(comment="Неизвестноеслово")
        report = self.window.generate_invoice()
        row = report["journal_rows"][0]
        dialog = self.desktop.JournalTranslationDialog([(row, row["comment"], "Unknown")], self.window)
        editor = dialog.findChild(self.desktop.QTextEdit, "journal_translation_1")
        for invalid in ("", " ", "Montering неизвестно"):
            editor.setPlainText(invalid)
            dialog.accept()
            self.assertNotEqual(dialog.result(), self.desktop.QDialog.DialogCode.Accepted)
            self.assertIn("№1 · 2026-10-21", dialog.error_label.text())
            self.assertEqual(dialog.translations, {})
        editor.setPlainText("Montering")
        dialog.accept()
        self.assertEqual(dialog.translations, {"1": "Montering"})

    def test_draft_review_allows_untranslated_descriptions_without_changing_shifts(self):
        self.shift(comment="Неоднозначное описание")
        before = list(self.conn.iterdump())
        row = self.window.generate_invoice()["journal_rows"][0]
        dialog = self.desktop.JournalTranslationDialog(
            [(row, "", "Требуется уточнение")], self.window, allow_draft=True,
        )
        dialog.accept()
        self.assertEqual(dialog.result(), self.desktop.QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.translations, {})
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_cancelled_translation_review_does_not_write_or_overwrite_pdf(self):
        self.shift(comment="Неизвестноеслово")
        before = list(self.conn.iterdump())
        with patch.object(self.desktop.JournalTranslationDialog, "exec", return_value=self.desktop.QDialog.DialogCode.Rejected), \
                patch.object(self.desktop, "write_customer_pdf") as writer, \
                patch.object(self.desktop.os, "makedirs") as mkdir, \
                patch.object(self.desktop.QMessageBox, "critical") as critical:
            self.window.export_invoice_to_pdf()
        writer.assert_not_called()
        mkdir.assert_not_called()
        critical.assert_not_called()
        self.assertIn("отменён", self.window.statusBar().currentMessage())
        self.assertEqual(list(self.conn.iterdump()), before)


if __name__ == "__main__":
    unittest.main()
