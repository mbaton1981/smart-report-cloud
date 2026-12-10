import sqlite3
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

from director_today import DirectorToday, load_today
from expense_categories import CATEGORY_MATERIALS
from customer_billing import expense_member


class DirectorTodayTests(unittest.TestCase):
    def test_dashboard_uses_package_membership_net_and_markup(self):
        def db():
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.executescript("""
                CREATE TABLE objects(id, server_id, sync_id, company, name, markning,
                                     is_active, service_type, service_builtin);
                INSERT INTO objects VALUES(1,35,'first','Test','One','p1035',1,NULL,0),
                                          (2,40,'second','Test','Two','p1040',1,NULL,0);
                CREATE TABLE employees(name,is_active);
                INSERT INTO employees VALUES('Anna',1),('Max',1);
                CREATE TABLE shifts(employee,date,entry_type,hours);
                INSERT INTO shifts VALUES('Anna','2026-12-09','vacation',8);
            """)
            return conn

        def doc(key, obj, net):
            return dict(id=key, sync_version=1, verification_status="confirmed", document_date="2026-12-09",
                        currency_code="SEK", allocations=[dict(object_id=obj, destination="object",
                            gross_amount=125, net_amount=net, expense_category=CATEGORY_MATERIALS,
                            expense_category_source="user")])

        old, fresh, other = doc(1, 35, 100), doc(2, 35, 100), doc(3, 40, 100)
        excluded = expense_member(old, 0)
        def api(method, path, *, params=None):
            self.assertEqual(method, "GET")
            if params is None:
                return {"features": ["customer_invoice_batches_v1"]}
            return dict(batches=[{}], material_terms={"percent": 12 if params["object_id"] == 35 else 0},
                        members={excluded["key"]: excluded} if params["object_id"] == 35 else {})
        desktop = SimpleNamespace(get_db_connection=db, stockholm_today=lambda: date(2026, 12, 10),
                                  request_expense_api=api, fetch_all_expense_documents=lambda: [old, fresh, other])
        host = Mock()
        host._expense_register_status_key.return_value = "accounted"
        host._expense_register_is_unallocated.return_value = False
        host.collect_invoice_report.side_effect = lambda **_: {"journal_rows": []}
        with patch("director_today.accountant_payroll", return_value={}):
            ready, checks = load_today(host, desktop)
            self.assertEqual(len(ready), 1)
            self.assertIn("112,00 SEK", ready[0][1])
            self.assertEqual(ready[0][2][1]["id"], 1)
            self.assertEqual(checks[0][2], ("hours", ("Max", "2026-12-09")))
            self.assertIn("проверить наценку 0%", checks[1][1])
            self.assertEqual(len(checks), 2)
            fresh["currency_code"] = "UNKNOWN"
            ready, checks = load_today(host, desktop)
            self.assertFalse(ready)
            self.assertIn("валюта", checks[1][1])
            self.assertNotIn("0,00 SEK", checks[1][1])

    def test_dashboard_opens_the_selected_document_and_clears_stale_rows_on_refresh(self):
        from PyQt6.QtWidgets import QApplication, QPushButton
        self.qt = QApplication.instance() or QApplication([])
        host = Mock()
        view = DirectorToday(host, Mock())
        self.addCleanup(view.close)
        document = {"id": 41}
        view.received(0, ([], [("Фактура", "Проверить валюту", ("document", document))]), "")
        table = view.sections[1][2]
        table.setCurrentItem(table.topLevelItem(0))
        buttons = [button for button in view.findChildren(QPushButton) if button.text() == "Открыть"]
        buttons[1].click()
        host._reveal_analytics_expense.assert_called_once_with(document)
        with patch.object(view, "isVisible", return_value=True), patch("director_today.QThreadPool"):
            view.refresh()
        self.assertEqual(table.topLevelItemCount(), 0)
        view.received(0, None, "нет сети")
        self.assertIn("нет сети", view.status.text())

