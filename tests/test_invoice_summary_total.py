import unittest

from expense_documents import parse_invoice_pages
from offline_review import current_classification


def summary_page(total="48 280,00", page=4):
    def cell(text, x, y):
        return {"text": text, "x0": x, "y0": y, "x1": x + 75, "y1": y + 10}
    return {
        "page": page, "source": "synthetic-four-page-invoice.pdf",
        "text": f"Faktura\nSupplier: Example VVS AB\nFakturadatum 2025-09-30\n"
                f"Exkl. moms Totalt ATT BETALA\n48 280,00 {total} SEK {total}\nOmvänd betalningsskyldighet",
        "elements": [cell("Faktura", 20, 20),
                     cell("Supplier: Example VVS AB", 20, 50),
                     cell("Fakturadatum 2025-09-30", 20, 70),
                     cell("Exkl. moms", 20, 650), cell("Totalt", 230, 650),
                     cell("ATT BETALA", 450, 650),
                     cell("48 280,00", 20, 670), cell(total, 230, 670),
                     cell(f"SEK {total}", 450, 670)],
    }


def st1_fiscal_summary_page():
    def cell(text, x, y, width=60):
        return {"text": text, "x0": x, "y0": y, "x1": x + width, "y1": y + 10}

    return {
        "page": 2, "source": "st1-invoice.pdf",
        "text": "Totalt fakturerat belopp exkl moms SEK 11.114,56\n"
                "Totalt fakturerat belopp inkl moms SEK 13.893,22\nMomsspecifikation",
        "elements": [
            cell("Totalt fakturerat belopp exkl moms", 435, 152, 145),
            cell("SEK 11.114,56", 752, 152),
            cell("Totalt fakturerat belopp inkl moms", 435, 166, 145),
            cell("SEK 13.893,22", 752, 166),
            cell("Momsspecifikation", 33, 260, 105),
            cell("Beskrivning", 33, 281, 42),
            cell("Moms %", 356, 281, 32),
            cell("Momspliktigt belopp SEK", 453, 281, 92),
            cell("Momsbelopp SEK", 592, 281, 64),
            cell("Bruttobelopp SEK", 715, 281, 65),
            cell("Totalt", 32, 308, 22),
            cell("11.114,56", 485, 308, 38),
            cell("2.778,66", 603, 308, 33),
            cell("13.893,22", 732, 308, 38),
        ],
    }


def st1_product_summary_page():
    def cell(text, x, y, width=60):
        return {"text": text, "x0": x, "y0": y, "x1": x + width, "y1": y + 10}

    return {
        "page": 1, "source": "st1-invoice.pdf",
        "text": "Moms belopp SEK\nTotalt 2.755,66",
        "elements": [
            cell("Moms belopp SEK", 596, 50, 67),
            cell("Totalt", 31, 80, 22),
            cell("2.755,66", 628, 80, 29),
        ],
    }


def bauhaus_compact_summary_page(rounding_value=None):
    def cell(text, x, y, width=60):
        return {"text": text, "x0": x, "y0": y, "x1": x + width, "y1": y + 10}

    rounding_text = f"{rounding_value} SEK " if rounding_value is not None else ""
    elements = [
        cell("Faktura", 20, 20),
        cell("Faktura 405685006", 20, 40),
        cell("Fakturadatum 17.11.2026", 20, 60),
        cell("Moms %", 127, 518, 36),
        cell("Frakt ex. Moms", 192, 518, 64),
        cell("Artiklar ex. moms", 266, 518, 75),
        cell("Moms", 402, 518, 25),
        cell("Avrundning", 463, 518, 50),
        cell("Fakturabelopp", 518, 518, 61),
        cell("25,0%", 140, 533, 25),
        cell("724,74SEK", 294, 533, 47),
        cell("181,19SEK", 378, 533, 46),
        cell("724,74SEK", 294, 549, 47),
        cell("181,19SEK", 378, 549, 46),
        cell("905,93 SEK", 534, 549, 62),
        cell("Betalt belopp: 0,00 SEK", 484, 565, 98),
        cell("Totalt belopp: 905,93 SEK", 474, 581, 108),
    ]
    if rounding_value is not None:
        elements.append(cell(f"{rounding_value} SEK", 463, 549, 48))

    return {
        "page": 1,
        "source": "synthetic-bauhaus-compact-invoice.pdf",
        "text": (
            "Faktura 405685006\nFakturadatum 17.11.2026\nArtiklar ex. moms\n"
            "Moms % Frakt ex. Moms Artiklar ex. moms Moms\n"
            "25,0% 724,74 SEK 181,19 SEK\n"
            "Avrundning Fakturabelopp\n"
            f"Totalsumma 724,74 SEK 181,19 SEK {rounding_text}905,93 SEK\n"
            "Betalt belopp: 0,00 SEK\nTotalt belopp: 905,93 SEK"
        ),
        "elements": [cell("Totalsumma", 32, 549, 58), *elements],
    }


class InvoiceSummaryTotalTests(unittest.TestCase):
    def scan_fields(self, boxes):
        boxes = [("Faktura", 20, 0), *boxes]
        cells = [{"text": t, "x0": x, "y0": y, "x1": x + 75, "y1": y + 20}
                 for t, x, y in boxes]
        return parse_invoice_pages([{"text": "\n".join(box["text"] for box in cells),
                                     "elements": cells, "page": 1}])

    def test_scanned_lease_preserves_rounding_separately_from_vat(self):
        boxes = [("Nordea Finans Sverige AB (publ)", 500, 60), ("Leasingavgift", 80, 150),
                 ("Utskriftsdatum", 450, 15), ("2026-10-02", 450, 37),
                 ("Oresutjamning", 80, 350), ("0,25", 700, 353),
                 ("Moms25.00%beraknadpabeloppet2019,00", 80, 420), ("504,75", 700, 423),
                 ("Totaltattbetala", 580, 565), ("2 524,00", 690, 587)]
        fields = self.scan_fields(boxes)
        self.assertEqual([fields[k] for k in ("net_amount", "vat_amount", "rounding_amount",
                                               "amount_due", "document_date")],
                         ["2019.00", "504.75", "0.25", "2524.00", "2026-10-02"])
        boxes[-1] = ("2 524,50", 690, 587)
        self.assertIsNone(self.scan_fields(boxes)["net_amount"])

    def test_scanned_fee_distinguishes_printed_zero_vat_from_blank_cell(self):
        boxes = [("Kronofogden", 20, 100), ("Totaltexkl moms", 40, 550),
                 ("Momsbelopp", 320, 550), ("Oresavr", 510, 550),
                 ("ATTBETALAISEK", 630, 550), ("300,00", 40, 572),
                 ("0,00", 320, 572), ("300,00", 720, 572)]
        fields = self.scan_fields(boxes)
        self.assertEqual([fields[k] for k in ("net_amount", "vat_amount", "amount_due", "currency_code")],
                         ["300.00", "0.00", "300.00", "SEK"])
        boxes.pop(-2)
        self.assertIsNone(self.scan_fields(boxes)["vat_amount"])

    def test_parking_overview_requires_matching_explicit_adjustment(self):
        for adjustment, expected in (("-0,01", "915.61"), ("-0,02", None), ("", None)):
            with self.subTest(adjustment=adjustment):
                lines = ["Faktura", "Totalbelopp ej momspliktigt 0,00",
                         "Totalbelopp momspliktigt 915,61", "Momsbelopp i SEK 228,91",
                         f"Justeringsbelopp {adjustment}", "Totalbelopp inkl. moms i SEK 1 144,51",
                         "Totalbelopp i SEK 1 144,51"]
                fields = parse_invoice_pages([{"text": "\n".join(lines), "page": 1}])
                self.assertEqual(fields["net_amount"], expected)
                if expected:
                    self.assertEqual(fields["gross_amount"], "1144.52")
                    self.assertEqual(fields["amount_due"], "1144.51")

    def test_health_subscription_summary_requires_reconciled_total(self):
        for gross, expected in (("5 301,90", "4241.52"), ("5 305,90", None)):
            with self.subTest(gross=gross):
                fields = parse_invoice_pages([{"page": 1, "text": "Faktura\n"
                    "Momspliktigt belopp   Moms   Moms belopp Totalt belopp\n"
                    "SEK 4\xa0241,52 25% 1\xa0060,38 SEK " + gross}])
                self.assertEqual(fields["net_amount"], expected)

    def test_vehicle_premium_zero_vat_needs_exemption_and_matching_payment(self):
        clause = "Avseende försäkrings- och försäkringsförmedlartjänster tillämpas undantaget för moms"
        for note, payment, expected in ((clause, "686", "0.00"), ("", "686", None), (clause, "685", None)):
            with self.subTest(note=note, payment=payment):
                fields = parse_invoice_pages([{"page": 1, "text": "Faktura\nFordonsförsäkring\n"
                    "Belopp: 686,39\nÖresavrundning: -0,39\nAtt betala: " + payment + " kr\n" + note}])
                self.assertEqual(fields["vat_amount"], expected)

    def test_association_invoice_reads_printed_tax_and_seller_from_payment_slip(self):
        body = ("Exempel IF\nFaktura\nFakturadatum: 2026-12-01\nFörfallodag: 31 dec 2026\n"
                "Betalningsförmedlare/Svenskalag\nSponsring\nAtt betala: 5 000 kr\n"
                "OCR: 9876123\nFakturanr: 731\n | Fakturabelopp: 5 000,00 kr{vat}\n"
                "Exempel IF\n• Box 1 • exempel.se\nOrg.nr 000000-0000\nFaktura skapad via Svenskalag.se")
        for tax, expected_vat, expected_net in (
                ("\n | Varav moms: 0,00 kr", "0.00", "5000.00"),
                (" | Varav moms: 1 000,00 kr", "1000.00", "4000.00"),
                ("", None, None)):
            with self.subTest(tax=tax):
                result = parse_invoice_pages([{"text": body.format(vat=tax), "page": 1}])
                self.assertEqual(result["invoice_number"], "731")
                self.assertEqual(result["supplier_name"], "Exempel IF")
                self.assertEqual(result["payment_reference"], "9876123")
                self.assertEqual(result["due_date"], "2026-12-31")
                self.assertEqual(result["due_date_kind"], "explicit")
                self.assertEqual(result["gross_amount"], "5000.00")
                self.assertEqual(result["net_amount"], expected_net)
                self.assertEqual(result["vat_amount"], expected_vat)
                self.assertEqual(result["object_cost_fields"]["net_amount"], expected_net)

    def test_four_page_reverse_charge_summary_total_does_not_require_vat(self):
        pages = [{"page": page, "text": "Faktura\nBenämning\nService item 100,00"} for page in (1, 2, 3)]
        fields = parse_invoice_pages([*pages, summary_page()])
        self.assertEqual(fields["gross_amount"], "48280.00")
        self.assertEqual(fields["object_cost_fields"]["gross_amount"], "48280.00")
        self.assertIsNone(fields["vat_amount"])
        self.assertEqual(fields["field_sources"]["gross_amount"][0]["page"], 4)
        self.assertEqual(fields["field_sources"]["gross_amount"][0]["caption"], "Totalt")

    def test_bare_item_table_total_is_not_document_total(self):
        page = summary_page()
        page["elements"] = [item for item in page["elements"] if item["x0"] == 230]
        page["text"] = "Faktura\nArtikel\nTotalt\n48 280,00"
        fields = parse_invoice_pages([page])
        self.assertIsNone(fields["gross_amount"])
        self.assertIsNone(fields["object_cost_fields"]["gross_amount"])

    def test_conflicting_summary_totals_are_not_replaced_with_zero(self):
        fields = parse_invoice_pages([summary_page(page=3), summary_page("49 000,00", page=4)])
        self.assertIsNone(fields["gross_amount"])
        self.assertIsNone(fields["object_cost_fields"]["gross_amount"])
        self.assertTrue(any("gross_amount" in reason for reason in fields["review_reasons"]))

    def test_st1_fiscal_summary_wins_over_product_table_subtotal(self):
        fields = parse_invoice_pages([st1_product_summary_page(), st1_fiscal_summary_page()])

        self.assertEqual(fields["net_amount"], "11114.56")
        self.assertEqual(fields["vat_amount"], "2778.66")
        self.assertEqual(fields["gross_amount"], "13893.22")
        self.assertEqual(fields["amount_due"], "13893.22")
        self.assertIsNone(fields["rounding_amount"])
        self.assertEqual(fields["field_sources"]["vat_amount"][0]["kind"], "fiscal_summary_total")
        self.assertEqual(fields["field_sources"]["vat_amount"][0]["page"], 2)

    def test_bauhaus_compact_summary_does_not_infer_zero_rounding(self):
        fields = parse_invoice_pages([bauhaus_compact_summary_page()])

        self.assertEqual(fields["net_amount"], "724.74")
        self.assertEqual(fields["vat_amount"], "181.19")
        self.assertEqual(fields["gross_amount"], "905.93")
        self.assertEqual(fields["amount_due"], "905.93")
        self.assertIsNone(fields["rounding_amount"])
        self.assertNotIn("rounding_amount", fields["field_sources"])
        self.assertFalse(fields["prepaid"])

    def test_bauhaus_compact_summary_keeps_explicit_zero_rounding(self):
        fields = parse_invoice_pages([bauhaus_compact_summary_page("0,00")])

        self.assertEqual(fields["rounding_amount"], "0.00")
        self.assertEqual(fields["field_sources"]["rounding_amount"][0]["kind"], "invoice_total")

    def test_current_classification_does_not_mutate_saved_reasons(self):
        original = {"raw_text": "Påminnelse", "document_type": "invoice", "review_reasons": ["Original"]}
        fresh = current_classification(original)
        self.assertEqual(original["review_reasons"], ["Original"])
        self.assertEqual(original["document_type"], "invoice")
        self.assertEqual(fresh["suggested_document_type"], "payment_reminder")
