import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PyQt6.QtCore import QDate, Qt
from PyQt6.QtWidgets import QApplication, QDateEdit, QDialog, QDoubleSpinBox, QLineEdit

from accountant_payments_ui import AccountantPaymentsPage
from company_debts import balance, ledger


class AccountantPaymentsTest(unittest.TestCase):
    def test_journal_periods_corrections_and_reopening(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "ledger.sqlite3"
            with ledger(path) as db:
                db.execute("INSERT INTO cases(name,principal,terms) VALUES('Loan',5000000,'')")
            page = AccountantPaymentsPage(path)
            page.show()
            app.processEvents()
            self.assertEqual(page.table.rowCount(), 0)

            def record(date, value, row=None, accept=True):
                def fill(dialog):
                    dialog.findChild(QDateEdit).setDate(QDate.fromString(date, "yyyy-MM-dd"))
                    dialog.findChild(QDoubleSpinBox).setValue(value)
                    memo = dialog.findChild(QLineEdit, options=Qt.FindChildOption.FindDirectChildrenOnly)
                    memo.setText("Услуги")
                    return int(accept)
                with patch.object(QDialog, "exec", fill):
                    page.payment_dialog(row)

            record("2026-11-02", 123.45)
            record("2026-11-24", 100)
            record("2026-12-01", 200)
            record("2026-12-03", 400, accept=False)
            page.period.setCurrentIndex(page.period.findData("2026-11"))
            self.assertEqual(page.count.value.text(), "2")
            self.assertEqual(page.total.value.text(), "223,45 SEK")
            self.assertEqual(page.latest.value.text(), "24.11.2026")
            page.table.selectRow(0)
            self.assertTrue(page.edit.isEnabled())
            record("2026-12-02", 110, page.payments[1])
            self.assertEqual(page.period.currentData(), "2026-12")
            self.assertEqual(page.total.value.text(), "310,00 SEK")
            page.close()
            reopened = AccountantPaymentsPage(path)
            reopened.show()
            reopened.period.setCurrentIndex(0)
            self.assertEqual(reopened.table.rowCount(), 3)
            self.assertEqual(reopened.total.value.text(), "433,45 SEK")
            self.assertEqual(reopened.table.item(0, 2).text(), "Услуги")
            reopened.close()
            with ledger(path) as db:
                self.assertEqual(balance(db, 1)[0], 5000000)
