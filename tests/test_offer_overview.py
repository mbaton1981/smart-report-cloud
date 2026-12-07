import os
from pathlib import Path
import tempfile
import unittest
from decimal import Decimal

from object_records import ObjectRecordStore, ObjectRecordError
from offer_values import pdf_prices, plan_values
from issued_invoice_history import offer_invoiced_amounts


class OfferOverviewTests(unittest.TestCase):
    def test_explicit_figures_before_rot_and_ambiguous_totals(self):
        parsed = pdf_prices("Bygg- & VVS-material, tätskikt (inkl. moms) 30 000 kr\n"
                            "Totalt belopp (Inkl. moms) 80 000 kr\n"
                            "ATT BETALA EFTER ROT-AVDRAG (inkl. moms) 70 000 kr")
        self.assertEqual(parsed["total_net"][:2], (80000, True))
        self.assertEqual(parsed["material_sales_net"][:2], (30000, True))
        self.assertNotIn("total_net", pdf_prices("Totalt exkl. moms: 100 SEK\nTotalt exkl. moms: 150 SEK"))
        self.assertEqual(pdf_prices("Totalt exkl. moms: 100 SEK\nTotalt inkl. moms: 125 SEK")["total_net"][:2],
                         (100, False))
        with self.assertRaises(ValueError):
            plan_values("20", "25", None, None)

    def test_active_version_changes_and_older_files_work(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "offer.pdf"
            path.write_bytes(b"synthetic")
            store = ObjectRecordStore(Path(root) / "records")
            ids = [store.add_file("site", "Example", "", path, "Оферта", offer_version=i,
                                  offer_status="Согласована") for i in (1, 2)]
            self.assertFalse(store.offer_plans("site"))
            store.save_offer_plan("site", ids[0], "1 000", None, "0", "7,5")
            with self.assertRaises(ObjectRecordError):
                store.save_offer_plan("other", ids[0], "1", None, None, None)
            store.save_offer_plan("site", ids[1], "2 000", None, None, None)
            plans = ObjectRecordStore(store.root).offer_plans("site")
            self.assertEqual((plans[ids[0]]["active"], plans[ids[1]]["active"]), (0, 1))
            self.assertEqual(plans[ids[0]]["planned_hours"], "7.5")
            store.update_offer_status(ids[1], "Черновик")
            self.assertFalse(any(row["active"] for row in store.offer_plans("site").values()))
            store.remove_document(ids[0])
            self.assertNotIn(ids[0], store.offer_plans("site"))

    def test_material_invoice_uses_sales_markup_and_flags_legacy(self):
        member = dict(kind="expense", key="item", fingerprint="a", currency="SEK",
                      material_pricing={"base": "100", "markup": "12"})
        batch = dict(rows=[member], number="X")
        self.assertEqual(offer_invoiced_amounts([batch]), (112, 112, [], []))
        self.assertEqual(offer_invoiced_amounts([]), (0, 0, [], []))
        legacy = dict(rows=[], number="", month="2026-01")
        total, mats, missing, missing_mats = offer_invoiced_amounts([batch, legacy])
        self.assertEqual((total, mats), (112, 112))
        self.assertTrue(missing and missing_mats)
        batch["rows"][0]["currency"] = "EUR"
        self.assertTrue(all(offer_invoiced_amounts([batch])[2:]))

    def test_overview_remaining_and_partial_states(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        from offer_overview_ui import OfferOverview
        app = QApplication.instance() or QApplication([])
        view = OfferOverview()
        view.plan = dict(total_net="800", material_sales_net="150", material_budget_net="100", planned_hours="8")
        view.expense_note = ""
        view.show_history((400, 50, [], []), "")
        view.show_costs(dict(expense_linked=True, expense_snapshot_available=True, material_net_sek=Decimal("125"),
                             material_incomplete=False, hours=4, expense_online=True))
        self.assertEqual([r[2].text() for r in view.cells], ["400,00", "100,00", "-25,00", "4,00"])
        view.show_history((400, 50, ["№ 1"], []), "")
        self.assertEqual(view.cells[0][2].text(), "—")
        view.close()
