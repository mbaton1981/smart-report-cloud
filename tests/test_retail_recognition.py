import unittest

from expense_documents import parse_invoice_pages
from mail_import import classify_mail_document


PAID_ORDER = """Orderbekräftelse
Ordernummer 101
Datum/Tid 2026-10-10 14:31
Butik 123 Testbutiken Centrum
Moms Belopp Moms Sum
25% 80.00 20.00 100.00
Sum 80.00 20.00 100.00
Totalt inkl. moms 100.00
Terminal 100.00
Betald summa 100.00
Återstår att betala 0.00
Kortbetalningsinformation
SEK 100.00"""


def parse(*texts):
    fields = parse_invoice_pages([{"text": text, "page": i} for i, text in enumerate(texts, 1)])
    classify_mail_document(fields)
    return fields


class RetailRecognitionTests(unittest.TestCase):
    def test_slanted_till_photo(self):
        prefix = ("KUNDENS KVITTO\nwww.testbutiken.se\nTestbutiken Centrum\n2026-10-10\n14:31\n"
                  "SEK\nSumma[2]\n194,00\nGIVET VISA\nSEK\n194,00\nMOMS\nNETTO\nBRUTTO\n")
        for rate in ("125%", "1 25 %", "25%"):
            fields = parse(prefix + f"38,80\n155,20\n{rate}\n194,00")
            self.assertEqual([fields[k] for k in ("supplier_name", "document_date", "net_amount",
                                                "vat_amount", "gross_amount", "currency_code")],
                             ["Testbutiken Centrum", "2026-10-10", "155.20", "38.80", "194.00", "SEK"])
        for damaged in ("38,80\n155,20\n125%\n194,01", "155,20\n125%\n194,00",
                        "40,00\n160,00\n125%\n200,00", "155,20\n38,80\n125%\n194,00"):
            with self.subTest(damaged=damaged):
                fields = parse(prefix + damaged)
                self.assertEqual(fields["gross_amount"], "194.00")
                self.assertIsNone(fields["vat_amount"])
                self.assertIsNone(fields["net_amount"])
                self.assertTrue(any("BRUTTO" in r for r in fields["review_reasons"]))

    def test_one_ocr_cell_cannot_be_both_tax_and_net(self):
        cells = [("MOMS", 597, 1261, 642, 1283), ("NETTO", 703, 1251, 761, 1279),
                 ("155,20", 694, 1272, 761, 1300)]
        elements = [dict(zip(("text", "x0", "y0", "x1", "y1"), cell)) for cell in cells]
        fields = parse_invoice_pages([{"text": "KUNDENS KVITTO\nMOMS\nNETTO\n155,20",
                                       "page": 1, "elements": elements}])
        self.assertIsNone(fields["gross_amount"])
        self.assertIsNone(fields["vat_amount"])
        self.assertTrue(any("Одна сумма" in s for s in fields["review_reasons"]))

    def test_paid_order_and_partial_or_unpaid_order(self):
        fields = parse(PAID_ORDER)
        self.assertEqual(fields["document_type"], "receipt")
        self.assertEqual(fields["supplier_name"], "Testbutiken Centrum")
        self.assertEqual(fields["document_date"], "2026-10-10")
        self.assertEqual(fields["gross_amount"], "100.00")
        self.assertEqual(fields["amount_due"], "0.00")
        self.assertTrue(fields["prepaid"])
        for text in (PAID_ORDER.split("Terminal")[0], PAID_ORDER.replace("att betala 0", "att betala 1"),
                     PAID_ORDER.replace("Terminal 100", "Terminal 50"),
                     PAID_ORDER.replace("Sum 80", "Sum 90")):
            with self.subTest(text=text):
                self.assertEqual(parse(text)["document_type"], "order_confirmation")

    def test_till_photo_repeated(self):
        text = ("KUNDENS KVITTO\nwww.testbutiken.se\nTestbutiken Centrum\n2026-10-10\n14:31\n"
                "Summa[2]\nSEK\n112,00\nBRUTTO\nMOMS\nNETTO\n112%\n112,00\n12,00\n100,00")
        fields = parse(text, text)
        self.assertEqual(fields["supplier_name"], "Testbutiken Centrum")
        self.assertEqual([fields[k] for k in ("net_amount", "vat_amount", "gross_amount")],
                         ["100.00", "12.00", "112.00"])
        self.assertEqual(fields["document_date"], "2026-10-10")

    def test_printed_invoice_columns(self):
        fields = parse("Faktura\nExkl. moms Moms Totalt ATT BETALA\n"
                       "1 200,00 300,00 1 500,00 SEK 1 500,00")
        self.assertEqual([fields[k] for k in ("net_amount", "vat_amount", "gross_amount", "amount_due")],
                         ["1200.00", "300.00", "1500.00", "1500.00"])

    def test_registered_supplier_with_box(self):
        text = ("Säljarexempel AB, Box 234, 123 45 Staden\nTelefon: 12345\n"
                "Org.Nr: 555555-0000, Momsreg.Nr: SE555555000001\nFaktura\n"
                "Fakturan hanteras av Finansbolaget AB")
        self.assertEqual(parse(text)["supplier_name"], "Säljarexempel AB")
        disputed = parse(text.replace("000001", "000002"))
        self.assertNotIn("seller_registration_block", [
            source["kind"] for source in disputed["field_sources"].get("supplier_name", [])
        ])
