from io import BytesIO
import unittest
from unittest.mock import patch

from pypdf import PdfReader
from PyQt6.QtCore import QThreadPool
from PyQt6.QtWidgets import QApplication, QDialog
from employee_cards import FIELDS
from employee_card_text import extract_employee_text
from employment_contract import CONTINUATION, TRIAL, agreement_pdf, new_agreement, read_agreement
from employment_contract_ui import ContractEditor, EmploymentContractTab


class EmploymentContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.card = dict.fromkeys(FIELDS, "")
        self.card.update(start_date="2026-03-01", identifier="TEST123", account_type="swedish", account_number="000123")
        self.record = dict(name="Test Anställd", card=self.card, salary_rate=234.5)
        self.employer = dict(company="Testbolag AB")

    def test_blank_and_personal_pdf_are_independent(self):
        fields = new_agreement("trial", TRIAL, self.employer, self.record)
        self.assertIn("234,5 kr", fields["pay"])
        personal = agreement_pdf("trial", fields)
        self.assertEqual(read_agreement(personal), ("trial", fields))
        reader = PdfReader(BytesIO(personal))
        self.assertEqual(len(reader.pages), 1)
        text = reader.pages[0].extract_text()
        proposals, ambiguous = extract_employee_text(text)
        self.assertFalse(ambiguous)
        self.assertEqual(proposals["name"], self.record["name"])
        self.assertEqual(proposals["start_date"], self.card["start_date"])
        self.assertEqual(proposals["account_number"], self.card["account_number"])
        for token in ("Test Anställd", "234,5 kr", "FORA", "000123", "Datum och underskrifter"):
            self.assertIn(token, text)
        raw = agreement_pdf("trial", new_agreement("trial", TRIAL, self.employer))
        text = PdfReader(BytesIO(raw)).pages[0].extract_text()
        self.assertNotIn("Test Anställd", text)
        self.assertNotIn("000123", text)
        self.assertNotIn("234,5", text)

    def test_continuation_keeps_original_hire_date_and_separate_effective_date(self):
        self.card["end_date"] = "2026-08-31"
        values = new_agreement("continuation", CONTINUATION, self.employer, self.record)
        self.assertEqual(values["start"], "2026-03-01")
        self.assertEqual(values["period_from"], "")
        self.assertEqual(values["notice"], "")
        editor = ContractEditor("continuation", values, None)
        self.addCleanup(editor.deleteLater)
        self.assertNotIn("period_to", editor.fields)
        editor.fields["period_from"].setText("2026-09-01")
        raw = agreement_pdf("continuation", editor.values())
        self.assertEqual(read_agreement(raw), ("continuation", editor.values()))
        text = PdfReader(BytesIO(raw)).pages[0].extract_text()
        self.assertIn("tills vidare", text)
        self.assertIn("2026-09-01", text)
        self.assertNotIn("T.o.m.", text)
        self.assertNotIn("provanställning", text)

    def test_archive_reopen_revise_and_download(self):
        class Client:
            def __init__(self):
                self.docs = []

            def request(self, method, path, payload=None):
                if method == "POST":
                    doc = dict(id=len(self.docs)+1, name=payload["name"], kind=payload["kind"])
                    self.docs.insert(0, (doc, payload["content"]))
                    return dict(document=doc)
                if path.endswith("/documents"):
                    return dict(documents=[doc for doc, _ in self.docs])
                return dict(content=next(raw for doc, raw in self.docs if path.endswith(f"/{doc['id']}")))

        client = Client()
        tab = EmploymentContractTab(client, 1, lambda: self.record)
        self.addCleanup(tab.deleteLater)
        with patch("employment_contract_ui.template_for", return_value=(TRIAL, self.employer)), \
                patch.object(ContractEditor, "exec", return_value=QDialog.DialogCode.Accepted):
            tab.create_contract()
        original = tab.saved_pdf()[1]
        self.assertEqual(read_agreement(original)[1]["period_to"], "2026-08-31")
        def raise_rate(editor):
            editor.fields["pay"].setPlainText("Ny timlön 260 kr")
            return QDialog.DialogCode.Accepted
        with patch.object(ContractEditor, "exec", raise_rate):
            tab.revise_saved()
        self.assertEqual(len(client.docs), 2)
        self.assertEqual(read_agreement(tab.saved_pdf()[1])[1]["pay"], "Ny timlön 260 kr")
        tab.listing.setCurrentRow(1)
        self.assertEqual(tab.saved_pdf()[1], original)
        # A previous version can still be rendering when the selection changes.
        for _ in range(2):
            self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
            self.qt.processEvents()
        self.assertFalse(tab.thumbnail.pixmap().isNull())
        tab.listing.clearSelection()
        self.assertTrue(tab.thumbnail.isHidden())
        tab.listing.setCurrentRow(1)
        with patch("employment_contract_ui.open_preview") as preview:
            tab.open_saved()
            self.assertEqual(preview.call_args.args[0], original)
