import os
import unittest
from decimal import Decimal

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QTreeWidget

from invoice_split_ui import InvoiceSplitView, split_groups


class InvoiceSplitTests(unittest.TestCase):
    def test_partial_amount_and_unassigned_orders(self):
        groups = split_groups([
            {"object_id": 1, "object_name": "A", "net_amount": 0},
            {"object_id": 2, "object_name": "A", "net_amount": "3.25"},
            {"object_id": 2, "object_name": "A", "net_amount": ""},
            {"order_id": "T1", "net_amount": "2", "sources": [{"page": 3}]},
            {"order_id": "T2", "net_amount": "-1"},
            {"destination": "company", "net_amount": "4"},
        ])
        self.assertEqual(len(groups), 4)
        self.assertEqual(groups[("object", 1)]["total"], 0)
        self.assertIsNone(groups[("object", 2)]["total"])
        self.assertEqual(groups["unknown"]["total"], Decimal(1))
        self.assertIn("стр. 3", groups["unknown"]["rows"][0][0])

    def test_modal_details_and_incomplete_distribution(self):
        app = QApplication.instance() or QApplication([])
        view = InvoiceSplitView()
        fields = {"net_amount": "10", "currency_code": "EUR"}
        view.set_split([{"net_amount": "4"}, {"object_id": 9, "net_amount": "6"}], fields)
        self.assertFalse(view.strip.isHidden())
        result = []

        def inspect():
            dialog = app.activeModalWidget()
            tree = dialog.findChild(QTreeWidget)
            result.append((tree.topLevelItemCount(), tree.topLevelItem(0).isExpanded()))
            dialog.accept()

        QTimer.singleShot(0, inspect)
        view.button.click()
        self.assertEqual(result, [(2, True)])
        view.set_split([{"net_amount": "2"}], fields)
        self.assertTrue(view.strip.isHidden())
        view.close()
