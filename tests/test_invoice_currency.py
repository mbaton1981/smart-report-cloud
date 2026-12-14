import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.pdfgen.canvas import Canvas

from invoice_currency import (
    _payment, apply_invoice_currency, currency_label, review_currency, scan_invoice_qr,
)
from invoice_processing import recognize_invoice


def payment(**changes):
    source = dict(uqr=1, tp=1, cur="SEK", due=30375.0, iref="415166",
                  idt="20261214", nme="Test Bygg AB", acc="do-not-store")
    return json.dumps({**source, **changes}).encode()


def fields(**changes):
    return dict({
        "document_type": "invoice", "supplier_name": "Test Bygg AB",
        "document_date": "2026-12-14", "invoice_number": "4151",
        "payment_reference": "415166", "currency_code": "UNKNOWN",
        "gross_amount": "30375.00", "net_amount": "24300.00", "vat_amount": "6075.00",
        "object_cost_fields": {"currency_code": "UNKNOWN"},
        "review_reasons": ["Не подтверждено поле currency_code", "other"],
    }, **changes)


def history(code="SEK", **changes):
    return {**fields(currency_code=code), "verification_status": "confirmed",
            "invoice_number": "123", **changes}


class InvoiceCurrencyTests(unittest.TestCase):
    def test_scans_real_multipage_pdf_and_keeps_no_bank_data(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "invoice.pdf"
            pdf = Canvas(str(path))
            pdf.drawString(40, 750, "Faktura 4151")
            pdf.showPage()
            pdf.drawString(40, 750, "QR")
            drawing = Drawing(165, 165)
            drawing.add(QrCodeWidget(payment().decode(), barWidth=165, barHeight=165))
            renderPDF.draw(drawing, pdf, 300, 160)
            pdf.save()
            self.assertEqual(len(scan_invoice_qr(path)), 1)
            self.assertFalse(scan_invoice_qr(path, "invalid"))
            result = recognize_invoice([path], parser=lambda pages: fields(), allow_ai=False)
            doc = result["fields"]
            self.assertEqual(doc["currency_code"], "SEK")
            self.assertEqual(doc["object_cost_fields"]["currency_code"], "SEK")
            self.assertNotIn("currency_code", result["missing_fields"])
            self.assertEqual(doc["review_reasons"], ["other"])
            self.assertIn("QR", review_currency(doc, [])[1])
            self.assertNotIn("do-not-store", json.dumps(result))

    def test_image_and_two_different_payment_codes(self):
        import zxingcpp
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "scan.png"
            image = Image.new("L", (1500, 800), 255)
            for x, code in ((20, "SEK"), (760, "EUR")):
                qr = zxingcpp.create_barcode(payment(cur=code).decode(), zxingcpp.BarcodeFormat.QRCode)
                image.paste(Image.fromarray(zxingcpp.write_barcode_to_image(qr, scale=8)), (x, 30))
            image.save(path)
            doc = fields()
            apply_invoice_currency(doc, [path])
            self.assertEqual(doc["currency_code"], "UNKNOWN")
            self.assertIn("Разные валюты", doc["currency_warning"])

    def test_disagreements_require_review_even_with_history(self):
        for change in (dict(due=30374), dict(iref="415167"), dict(idt="20261114"),
                       dict(cur="EUR"), dict(cur="XYZ")):
            with self.subTest(change=change):
                doc = fields(raw_text="SEK", currency_code="SEK")
                apply_invoice_currency(doc, ["one"], payments=[_payment(payment(**change))])
                self.assertEqual(doc["currency_code"], "UNKNOWN")
                self.assertEqual(review_currency(doc, [history()])[0], "")
                self.assertEqual(doc["gross_amount"], "30375.00")
                self.assertEqual(doc["net_amount"], "24300.00")
                self.assertEqual(doc["vat_amount"], "6075.00")

    def test_separate_attachments_and_unsupported_data(self):
        for data in (b"https://example.org", b"{}", b"{", payment(tp=2), payment(due="NaN")):
            self.assertIsNone(_payment(data))
        doc = fields()
        with patch("invoice_currency.scan_invoice_qr", side_effect=[(), (_payment(payment()),)]) as scan:
            apply_invoice_currency(doc, ["first.pdf", "second.pdf"])
        self.assertEqual(scan.call_count, 2)
        self.assertEqual(doc["currency_code"], "UNKNOWN")
        self.assertIn("currency_warning", doc)

    def test_history_is_only_a_suggestion(self):
        doc = fields(supplier_org_number="123456-7890")
        ignored = [history("EUR", **kwargs) for kwargs in (
            {"verification_status": "requires_review"}, {"supplier_name": "Other AB"},
            {"sync_state": "pending"}, {"sync_state": "conflict"}, {"usage": "supporting"},
            {"document_type": "receipt"}, {"supplier_org_number": "999999-9999"},
        )]
        self.assertIsNone(review_currency(doc, ignored))
        rows = [*ignored, history("NOK", supplier_name=" Test  BYGG ab ")]
        self.assertEqual(review_currency(doc, rows)[0], "NOK")
        self.assertEqual(review_currency(doc, [*rows, history()])[0], "")
        self.assertEqual(doc["currency_code"], "UNKNOWN")
        self.assertEqual(currency_label(doc["currency_code"]), "Уточните валюту")

    def test_swedish_evidence_and_explicit_currency(self):
        doc = fields(raw_text="Fakturanummer 4151\nGodkänd för F-skatt")
        self.assertEqual(review_currency(doc, [])[0], "SEK")
        self.assertEqual(review_currency(doc, [history("EUR")])[0], "")
        doc["currency_code"] = "EUR"
        self.assertEqual(review_currency(doc, [history()])[0], "EUR")
        doc["field_sources"] = {"currency_code": [{"kind": "manual"}]}
        apply_invoice_currency(doc, ["invoice"], payments=[_payment(payment())])
        self.assertIsNone(review_currency(doc, [history()]))
        self.assertEqual(doc["currency_code"], "EUR")

    def test_matching_name_and_date_without_ocr(self):
        doc = fields(payment_reference=None)
        apply_invoice_currency(doc, ["one"], payments=[_payment(payment(cur="DKK"))])
        self.assertEqual(doc["currency_code"], "DKK")
        self.assertIn("отличается", review_currency(doc, [history()])[1])

    def test_qr_without_currency_is_not_a_conflict_or_proof_of_sek(self):
        for value in ("SEK", "EUR", "UNKNOWN"):
            doc = fields(currency_code=value)
            apply_invoice_currency(doc, ["one"], payments=[_payment(payment(cur=""))])
            self.assertEqual(doc["currency_code"], value)
            self.assertNotIn("currency_warning", doc)

    def test_recipient_instead_of_supplier_requires_review(self):
        doc = fields(supplier_name="Buyer AB")
        apply_invoice_currency(doc, ["one"], payments=[_payment(payment())])
        self.assertEqual(doc["currency_code"], "UNKNOWN")
        self.assertIn("currency_warning", doc)
