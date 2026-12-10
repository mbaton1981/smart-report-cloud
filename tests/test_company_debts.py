import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox
import desktop_theme

from company_debts import add_entry, balance, import_mail, ledger, restore_invoice
from company_debts_ui import DebtsPage
import info_mail


class CompanyDebtsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "ledger.db"
        with ledger(self.path) as db:
            db.execute("INSERT INTO cases VALUES(1,'Car',20000000,'','INBOX.Car',1,NULL)")
            db.execute("INSERT INTO cases VALUES(2,'Loan',5000000,'','',0,NULL)")

    def test_only_confirmed_excess_changes_principal(self):
        with ledger(self.path) as db:
            def post(kind, cents, status="posted"):
                return add_entry(db,1,"2026-12-01",kind,cents,kind,status)
            post("cover",4248300)
            post("cost",4521200,"pending")
            self.assertEqual(balance(db,1)[0],20000000)
            db.execute("UPDATE movements SET status='posted' WHERE kind='cost'")
            self.assertEqual(balance(db,1)[0],20272900)
            post("paid",100000)
            self.assertEqual(balance(db,1)[0],20172900)
            db.execute("UPDATE movements SET status='void' WHERE kind='cost'")
            self.assertEqual(balance(db,1)[0],19900000)
            self.assertEqual(balance(db,2)[0],5000000)

    def test_mail_repeated_attachment_in_two_messages(self):
        settings = info_mail.MailboxSettings("info@example.org","localhost",993,"SSL/TLS","INBOX","Sent")
        msgs = [SimpleNamespace(uidvalidity="1",uid=str(i),sent_at="2026-12-01") for i in (1,2)]
        attachment = info_mail.MailAttachment(1,"invoice.pdf","application/pdf",b"%PDF-test")
        with patch.object(info_mail,"load_settings",return_value=(settings,"test")), \
                patch.object(info_mail,"list_messages",return_value=msgs), \
                patch.object(info_mail,"fetch_message",return_value=SimpleNamespace(attachments=[attachment])) as fetch, \
                patch("company_debts.document_text",return_value=""):
            self.assertEqual(import_mail(self.path,1),1)
            self.assertEqual(import_mail(self.path,1),0)
            self.assertEqual(fetch.call_count,2)
        with ledger(self.path) as db:
            self.assertEqual(balance(db,1)[0],20000000)
            self.assertIsNone(db.execute("SELECT amount FROM movements").fetchone()[0])

    def test_return_cancelled_bcm_invoice_once(self):
        with ledger(self.path) as db:
            db.execute("UPDATE cases SET name='BCM Car · BCM12S' WHERE id=1")
            add_entry(db,1,"2026-12-10","charge",525100,"Santander","void","bill.pdf",b"%PDF-test")
        with ledger(self.path) as db:
            restore_invoice(db,1,1)
            self.assertEqual(balance(db,1), (20525100,525100,0))
            self.assertFalse(add_entry(db,1,"2026-12-10","charge",525100,"Santander","posted","copy.pdf",b"%PDF-test"))
        with ledger(self.path) as db, self.assertRaises(ValueError):
            restore_invoice(db,1,1)

    def test_bcm_mail_posts_invoice_and_leaves_unclear_document_for_review(self):
        with ledger(self.path) as db:
            db.execute("UPDATE cases SET name='BCM Car · BCM12S' WHERE id=1")
        settings = info_mail.MailboxSettings("info@example.org","localhost",993,"SSL/TLS","INBOX","Sent")
        msg = SimpleNamespace(uidvalidity="1", uid="1", sent_at="2026-12-10")
        attachments = [info_mail.MailAttachment(i, "bill.pdf", "application/pdf", b"%PDF-" + bytes([i])) for i in [1,2]]
        with patch.object(info_mail,"load_settings",return_value=(settings,"test")), \
                patch.object(info_mail,"list_messages",return_value=[msg]), \
                patch.object(info_mail,"fetch_message",return_value=SimpleNamespace(attachments=attachments)), \
                patch("company_debts.document_text",side_effect=["Faktura\nReg.nr BCM12S\nAtt betala 5 251,00 kr", ""]):
            self.assertEqual(import_mail(self.path,1),2)
            self.assertEqual(import_mail(self.path,1),0)
        with ledger(self.path) as db:
            self.assertEqual(balance(db,1)[1],525100)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM movements WHERE status='pending'").fetchone()[0],1)

    def test_page_switches_between_separate_cards(self):
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        app = QApplication.instance() or QApplication([])
        page = DebtsPage(self.path)
        page.show()
        app.processEvents()
        self.assertIn("200 000,00",page.total.text())
        self.assertTrue(page.mail.isVisible())
        page.names.setCurrentIndex(1)
        self.assertIn("50 000,00",page.total.text())
        self.assertFalse(page.mail.isVisible())
        page.close()

    def batch_page(self):
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        self.app = QApplication.instance() or QApplication([])
        with ledger(self.path) as db:
            for kind, amount, status in (("cost", 3000, "pending"), ("cost", 2000, "pending"),
                                         ("cost", None, "pending"), ("cost", 100, "void"),
                                         ("cover", 1500, "posted")):
                add_entry(db, 1, "2026-12-01", kind, amount, kind, status)
        page = DebtsPage(self.path)
        page.show()
        self.app.processEvents()
        self.addCleanup(page.close)
        return page

    def test_select_confirm_and_filter(self):
        page = self.batch_page()
        self.assertEqual(len(list(page.check_items())), 2)
        next(page.check_items()).setCheckState(Qt.CheckState.Checked)
        self.assertEqual(page.select_all.checkState(), Qt.CheckState.PartiallyChecked)
        page.select_all.click()
        self.assertEqual(len(page.checked_rows()), 2)
        self.assertIn("50,00 SEK", page.checked_summary.text())
        page.select_all.click()
        self.assertFalse(page.bulk.isEnabled())
        page.select_all.click()
        page.filter.click()
        self.assertEqual(len(page.checked_rows()), 2)
        QTimer.singleShot(0, lambda: self.app.activeModalWidget().button(QMessageBox.StandardButton.No).click())
        page.confirm_checked()
        self.assertEqual(len(page.checked_rows()), 2)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            page.confirm_checked()
        self.assertFalse(page.bulk.isEnabled())
        self.assertEqual(page.table.rowCount(), 1)
        self.assertIn("200 035,00", page.total.text())
        page.filter.click()
        for n in range(page.table.rowCount()):
            posted = page.table.item(n, 4).text() == "Учтено"
            for col in range(page.table.columnCount()):
                self.assertEqual(bool(page.table.item(n, col).data(desktop_theme.BACKGROUND_ROLE)), posted)

    def test_changed_amount_rolls_back_whole_batch(self):
        page = self.batch_page()
        page.select_all.click()
        with ledger(self.path) as db:
            db.execute("UPDATE movements SET amount=4000 WHERE amount=3000")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            with self.assertRaisesRegex(ValueError, "изменился"):
                page.confirm_checked()
        with ledger(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM movements WHERE status='pending'").fetchone()[0], 3)
        self.assertEqual([row["amount"] for row in page.checked_rows()], [2000])
        page.names.setCurrentIndex(1)
        page.names.setCurrentIndex(0)
        self.assertFalse(page.checked_rows())
