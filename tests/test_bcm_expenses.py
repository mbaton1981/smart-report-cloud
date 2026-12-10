import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QLineEdit, QPushButton

import bcm_expenses as bcm
from company_debts import add_entry, balance, ledger


class BcmExpensesTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "company-receivables.sqlite3"
        with ledger(self.db) as db:
            db.execute("INSERT INTO cases VALUES(1,'BCM Car · BCM12S',20000000,'','',1,NULL)")
        self.invoice = dict(supplier_name="If Skadeförsäkring AB", document_date="2026-12-10",
                            invoice_number="12345", currency_code="SEK", gross_amount="686.50",
                            document_type="invoice")

    def post(self, document, key, content, cents):
        with ledger(self.db) as db:
            return bcm.post_invoice(db,document,("expense-client",key),"original.pdf",content,cents)

    def test_same_document_across_sources_and_next_month(self):
        pdf = b"%PDF-12"
        with ledger(self.db) as db:
            add_entry(db,1,"2026-12-10","cost",68650,"If","pending","first.pdf",pdf)
        first = self.post(self.invoice,"draft",pdf,68650)
        self.assertEqual(self.post(self.invoice,"fortnox",b"%PDF-export",68650),first)
        with ledger(self.db) as db:
            self.assertFalse(add_entry(db,1,"2026-12-11","charge",68650,"Copy","posted","copy.pdf",b"%PDF-export"))
        with self.assertRaisesRegex(ValueError,"другой суммой"):
            self.post(self.invoice,"draft",pdf,60000)
        self.post(dict(self.invoice,document_date="2027-01-10"),"jan",b"%PDF-01",68650)
        with ledger(self.db) as db:
            self.assertEqual(balance(db,1)[1],137300)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM movements").fetchone()[0],2)

    def test_cancelled_and_mixed_vehicle_invoice(self):
        doc = dict(self.invoice,supplier_name="Transportstyrelsen",document_type="tax_decision")
        with ledger(self.db) as db:
            add_entry(db,1,"2026-12-10","charge",68650,"Roads","void","bill.pdf",b"%PDF-road")
        self.post(doc,"roads",b"%PDF-road",700)
        with ledger(self.db) as db:
            self.assertEqual(balance(db,1)[1],700)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM movements").fetchone()[0],1)
        for invalid in [dict(doc,currency_code="EUR"),dict(doc,gross_amount=None),
                        dict(doc,document_type="credit_note"),dict(doc,verification_status="ignored")]:
            with self.assertRaises(ValueError):
                self.post(invalid,"bad",b"%PDF-bad",700)

    def test_existing_email_invoice_and_different_export_pdf(self):
        with ledger(self.db) as db:
            add_entry(db,1,"2026-12-11","cost",68650,"If","posted","old.pdf",b"%PDF-old")
        # Older ledger entries have no expense ID. Read the invoice date from the original,
        # since the movement date on a mail entry is the date the message arrived.
        original = "Faktura\nIf Skadeförsäkring AB\nFakturanummer 12345\nFakturadatum 2026-12-10\nBCM12S"
        with patch("company_debts.document_text",return_value=original):
            entry = self.post(self.invoice,"export",b"%PDF-export",68650)
        with ledger(self.db) as db:
            self.assertEqual(entry,1)
            self.assertEqual(balance(db,1)[1],68650)

    def test_recognition(self):
        for vendor in ("Santander Consumer Bank AS","Transportstyrelsen","If","If Skadeförsäkring AB"):
            self.assertTrue(bcm.is_candidate(dict(self.invoice,supplier_name=vendor)))
        self.assertFalse(bcm.is_candidate(dict(self.invoice,supplier_name="Different AB")))
        self.assertEqual(bcm.vehicle_numbers("Reg.nr BCM12S · Regnr XYZ 321 · OCR 123"),{"BCM12S","XYZ321"})
        self.assertEqual(bcm.invoice_cents(dict(self.invoice,gross_amount="5251.25",amount_due="5251.00")),525100)
        self.assertEqual(bcm.invoice_cents(dict(self.invoice,gross_amount="685.66",amount_due="686")),68600)

    def test_expense_button_updates_actual_debt_and_status(self):
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        app = QApplication.instance() or QApplication([])
        from app import SmartReportApp
        host = Mock()
        host.exp_bcm_action = QPushButton()
        host._update_bcm_action.side_effect = lambda doc: SmartReportApp._update_bcm_action(host,doc)
        doc = dict(self.invoice,client_id="client1")
        host._selected_expense_document.return_value = doc
        host._expense_document_identity.side_effect = SmartReportApp._expense_document_identity
        original = self.root / "insurance.pdf"
        original.write_bytes(b"%PDF-insurance")
        host._expense_document_original_paths.return_value = [original]
        with patch("desktop_auth.app_data_dir",return_value=self.root), \
                patch("app.debt_pdf_text",return_value="Reg.nr BCM12S\nAtt betala 686,00 kr"), \
                patch("app.QInputDialog.getDouble") as split:
            host._update_bcm_action(doc)
            self.assertTrue(host.exp_bcm_action.isEnabled())
            SmartReportApp._post_bcm_expense(host)
            split.assert_not_called()
            self.assertIn("Уже учтено",host.exp_bcm_action.text())
            self.assertFalse(host.exp_bcm_action.isEnabled())
            host._update_bcm_action(None)
            self.assertTrue(host.exp_bcm_action.isHidden())
        with ledger(self.db) as db:
            self.assertEqual(balance(db,1)[1],68600)

    def test_review_strip_uses_open_invoice_and_shows_ledger_amount(self):
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        app = QApplication.instance() or QApplication([])
        from app import SmartReportApp
        dialog = QDialog()
        edit = QLineEdit(dialog)
        host = Mock()
        doc = dict(self.invoice,client_id="open-invoice")
        original = self.root / "insurance.pdf"
        original.write_bytes(b"%PDF-insurance")
        host._post_bcm_expense.side_effect = lambda *, document, original_paths: self.post(
            document, document["client_id"], original_paths[0].read_bytes(),68000)
        with patch("desktop_auth.app_data_dir",return_value=self.root):
            self.assertIsNone(SmartReportApp._bcm_review_strip(host, {}, {}, [], dialog))
            strip = SmartReportApp._bcm_review_strip(host, doc, doc, [original], dialog)
            button = strip.findChild(QPushButton)
            self.assertFalse(button.isHidden())
            edit.setText("changed")
            self.assertTrue(button.isHidden())
            new = SmartReportApp._bcm_review_strip(host, doc, {}, [original], dialog)
            self.assertTrue(new.findChild(QPushButton).isHidden())
            strip = SmartReportApp._bcm_review_strip(host, doc, doc, [original], dialog)
            strip.findChild(QPushButton).click()
            self.assertEqual(strip.findChild(QLabel,"bcmReviewAmount").text(),"680,00 SEK")
            self.assertTrue(strip.findChild(QPushButton).isHidden())
            host._post_bcm_expense.assert_called_once_with(document=doc, original_paths=[original])
