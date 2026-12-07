import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication

from company_debts import add_entry, balance, import_mail, ledger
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
                patch("company_debts.proposed_amount",return_value=None):
            self.assertEqual(import_mail(self.path,1),1)
            self.assertEqual(import_mail(self.path,1),0)
            self.assertEqual(fetch.call_count,2)
        with ledger(self.path) as db:
            self.assertEqual(balance(db,1)[0],20000000)
            self.assertIsNone(db.execute("SELECT amount FROM movements").fetchone()[0])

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
