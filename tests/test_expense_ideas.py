from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QComboBox, QLineEdit
from reportlab.pdfgen.canvas import Canvas

from document_preview import DocumentGalleryDialog
from expense_highlight import AmountHighlight, locate_amount
from expense_mail_groups import mail_progress, refresh_mail_filter


def cell(text, x, y, w=74):
    return {"text": text, "x0": x, "y0": y, "x1": x+w, "y1": y+20}


class ExpenseIdeasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def test_group_progress_ignores_pending_saves_keeps_selection(self):
        docs = [
            {"incoming_document_id": i, "supplier_name": "Test AB", "invoice_number": str(710+i),
             "status": state} for i, state in enumerate(("accounted", "ignored", "transfer", "later"), 1)
        ]
        groups = {"first": (1, 2, 3), "second": (2, 4)}
        progress = mail_progress(groups, docs, lambda d: d["status"])
        combo = QComboBox()
        self.assertIsNone(refresh_mail_filter(combo, progress))
        combo.setCurrentIndex(combo.findData("first"))
        picked = refresh_mail_filter(combo, progress)
        self.assertEqual(picked.summary, "Обработано 2 из 3")
        self.assertIn("Исключено 1", combo.toolTip())
        self.assertEqual(picked.ids, (1, 2, 3))
        docs[2]["status"] = "accounted"
        selected = refresh_mail_filter(combo, mail_progress(groups, docs, lambda d: d["status"]))
        self.assertEqual(selected.summary, "Обработано 3 из 3")
        self.assertEqual(selected.key, "first")
        self.assertIsNone(refresh_mail_filter(combo, []))
        self.assertTrue(combo.isHidden())

    def test_amount_must_match_and_be_unambiguous(self):
        pages = [{"page": 1, "elements": [cell("194,00", 160, 20), cell("194,00", 160, 90)]}]
        self.assertIsNone(locate_amount(pages, "gross_amount", "194", {}))
        self.assertIsNone(locate_amount(pages, "gross_amount", "94", {}))
        ref = {"gross_amount": [{"box": [160, 90, 234, 110], "page": 1}]}
        self.assertEqual(locate_amount(pages, "gross_amount", "194.00", ref)[1].top(), 90)
        pages[0]["elements"].append(cell("Summa", 10, 20))
        self.assertEqual(locate_amount(pages, "gross_amount", "194", {})[1].top(), 20)
        pages[0]["elements"] = [cell("25,00%", 12, 4), cell("1", 10, 80, 8), cell("125,00", 20, 80)]
        self.assertIsNone(locate_amount(pages, "vat_amount", "25", {}))
        self.assertIsNone(locate_amount(pages, "gross_amount", "125", {}))
        self.assertEqual(locate_amount(pages, "gross_amount", "1125", {})[1].left(), 10)

    def test_photo_click_colours_preserve_zoom_and_original(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "photo.png"
            pixmap = QPixmap(600, 1600)
            pixmap.fill(Qt.GlobalColor.white)
            self.assertTrue(pixmap.save(str(path)))
            before = path.read_bytes()
            gallery = DocumentGalleryDialog([path], "Test", compact=True)
            vat, gross = QLineEdit("38.80"), QLineEdit("194.00")
            gallery.layout().addWidget(vat)
            gallery.layout().addWidget(gross)
            pages = [{"page": 1, "elements": [cell("38,80", 80, 900), cell("194,00", 450, 710)]}]
            high = AmountHighlight(gallery, {"vat_amount": vat, "gross_amount": gross}, [path], pages, {})
            gallery.amount_highlight = high
            gallery.show()
            self.qt.processEvents()
            gallery.preview.zoom(1.2)
            zoom = gallery.preview.transform().m11()
            QTest.mouseClick(vat, Qt.MouseButton.LeftButton)
            self.assertEqual(high.overlay.pen().color().name(), "#d56b06")
            self.assertEqual(high.overlay.rect().center().y(), 910)
            QTest.mouseClick(gross, Qt.MouseButton.LeftButton)
            self.assertEqual(high.overlay.pen().color().name(), "#00846f")
            self.assertEqual(high.overlay.rect().center().y(), 720)
            self.assertEqual(gallery.preview.transform().m11(), zoom)
            self.assertEqual(len(gallery.preview.scene().items()), 2)
            gross.setText("100")
            self.assertIsNone(high.overlay)
            QTest.mouseClick(gross, Qt.MouseButton.LeftButton)
            self.assertIn("однозначно", high.note.text())
            self.assertIsNone(high.overlay)
            gallery.close()
            self.assertEqual(path.read_bytes(), before)

    def test_tilted_receipt_total_repeated_in_card_and_tax_lines(self):
        pages = [{"page": 1, "elements": [
            cell("Summa[2]", 10, 20), cell("194,00", 320, 38),
            cell("VISA", 10, 74), cell("194,00", 320, 74),
            cell("Brutto", 10, 105), cell("194,00", 320, 105),
        ]}]
        for key in ("gross_amount", "amount_due"):
            self.assertEqual(locate_amount(pages, key, "194", {})[1].top(), 38)

    def test_scanned_and_native_pdf_page_coordinates(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "scan.pdf"
            pdf = Canvas(str(path))
            for i in range(2):
                pdf.drawString(10, 200, str(i))
                pdf.showPage()
            pdf.save()
            gallery = DocumentGalleryDialog([path], "Test")
            high = AmountHighlight(gallery, {}, [path], [
                {"page": 1, "elements": [cell("100.00", 200, 200)]},
                {"page": 2, "ocr_pdf": True, "elements": [cell("25.00", 400, 400)]},
            ], {})
            gallery.amount_highlight = high
            high.show_amount("vat_amount", "25.00")
            self.assertEqual(gallery._page_index, 1)
            self.assertAlmostEqual(high.overlay.rect().top(), 297)
            gallery.show_page(0)
            self.assertIsNone(high.overlay)
            high.show_amount("net_amount", "100.00")
            self.assertAlmostEqual(high.overlay.rect().top(), 297)
            gallery.close()
