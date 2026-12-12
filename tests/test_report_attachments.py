import copy
import tempfile
import unittest
from unittest.mock import patch

from pypdf import PdfReader

from accountant_report import write_accountant_report
from customer_billing import prepare_next_invoice
from object_package_report import collect_object_expenses, write_object_report_package
from report_attachments import prepare_attachments
from pathlib import Path
from reportlab.pdfgen.canvas import Canvas

def invoice(path):
    pdf = Canvas(str(path))
    pdf.setFont("Helvetica", 9)
    pdf.drawString(40, 790, "Returadress: BEIJER BYGGMATERIAL AB")
    for x, label, value in ((40, "Fakturanummer", "260406399329"),
                            (210, "Fakturadatum", "15.10.2026"),
                            (370, "Fakturans valuta", "SEK")):
        pdf.drawString(x, 740, label)
        pdf.drawString(x, 722, value)
    for x, label in zip((40, 87, 255, 305, 370, 460, 520),
                        ("Rad", "Beskrivning", "Antal", "Enhet", "Pris", "Moms %", "Summa")):
        pdf.drawString(x, 680, label)
    for i, (code, product, amount) in enumerate((
        ("P1041", "Byggskruv", "240,00"), ("P1035", "SECRET-SPILL", "40,00"),
        ("P1040", "OTHER-CLIENT", "80,00"),
    )):
        y = 650 - i * 95
        pdf.drawString(40, y, f"Order nr: A-{i+1}")
        pdf.drawString(40, y-15, f"Proj.nr.: {code}")
        for x, value in zip((40, 87, 255, 305, 370, 460, 520), ("10", product, "1", "ST", amount, "25", amount)):
            pdf.drawString(x, y-30, value)
        pdf.drawString(40, y-50, f"Summa order: {amount}")
    for x, label, value in ((40, "Summa exkl. moms", "360,00"), (210, "Moms", "90,00"),
                            (340, "Avrundning", "0,00"), (470, "Att betala", "450,00")):
        pdf.drawString(x, 100, label)
        pdf.drawString(x, 80, value)
    for i in range(4):
        pdf.showPage()
        pdf.drawString(40, 500, f"PRIVATE extra delivery for a different client {i}")
    pdf.save()


OBJ = dict(id=19, server_id=41, markning="p1041", name="Tillbyggnad Punschvägen 7", company="Test AB")
FONT = dict(font="Helvetica", bold_font="Helvetica-Bold")


def document():
    return dict(id=7, client_id="a", invoice_number="260406399329", document_date="2026-10-15",
                currency_code="SEK", gross_amount="450.00", net_amount="360.00", vat_amount="90.00",
                supplier_name="BEIJER BYGGMATERIAL AB", verification_status="confirmed", sync_version=1,
                document_type="invoice", document_comment="PRIVATE", allocations=[
                    dict(object_id=i, destination="object", markning=f"p10{i}", net_amount=str(n),
                         vat_amount=str(n//4), gross_amount=str(n+n//4), rounding_amount="0", note="PRIVATE")
                    for i, n in [(41, 240), (35, 40), (40, 80)]])


def handoff(path, docs, sources, mode="auto", indexes=None):
    entries, _ = prepare_next_invoice([], docs, 41, "2026-12-12", {}, accountant=True)
    return write_accountant_report(path, OBJ, entries, {}, "2026-12-12", copy_documents=docs,
                                   source_paths=sources, attachment_mode=mode, copy_indexes=indexes, **FONT)


def full(path, docs, sources, mode="auto"):
    expenses, excluded = collect_object_expenses(docs, 41)
    data = dict(language="sv", object=OBJ, period_label="2026", generated_at="2026-12-12",
                expenses=expenses, excluded_expenses=excluded, expense_snapshot_available=True,
                include_copies=True, include_customer_cost=False, incomplete_reasons=[],
                customer_report=dict(journal_rows=[], journal_segments={}, cost_lines=[], warnings=[],
                                     totals=dict(work_amount=0, ob_amount=0, transport_amount=0,
                                                 known_subtotal=0, invoice_total=0)))
    data["attachment_mode"] = mode
    return write_object_report_package(path, data, source_paths=sources, **FONT)["attachment_review"]


class ProjectAttachmentTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "source.pdf"
        self.path = self.root / "result.pdf"
        invoice(self.source)
        self.sources = {"a": [self.source]}
        self.doc = document()

    def test_real_five_pages_three_projects_same_page(self):
        before = copy.deepcopy(self.doc)
        raw = self.source.read_bytes()
        for export in (full, handoff):
            with self.subTest(export=export.__name__):
                self.assertFalse(export(self.path, [self.doc], self.sources))
                reader = PdfReader(self.path)
                text = " ".join(page.extract_text() for page in reader.pages)
                self.assertNotRegex(text, "PRIVATE|OTHER-CLIENT|SECRET-SPILL|P1035|P1040|450,00")
                self.assertEqual(text.count("Byggskruv"), 1)
                last = reader.pages[-1].extract_text()
                for value in ("A-1", "1 ST", "240,00", "60,00", "300,00", "260406399329"):
                    self.assertIn(value, last)
                self.assertEqual(reader.get_destination_page_number(reader.outline[-1]), len(reader.pages)-1)
                self.assertIn(f"s. {len(reader.pages)}", text)
                self.assertEqual(before, self.doc)
                self.assertEqual(raw, self.source.read_bytes())

    def test_fallback_only_selected_share_and_no_original(self):
        for changes in (dict(invoice_number="wrong"), dict(document_date="2026-10-16"),
                        dict(supplier_name="Unrelated AB"), dict(currency_code="EUR"),
                        dict(gross_amount="455"), dict(supporting_documents=[dict(id=12)])):
            doc = dict(self.doc, **changes)
            with self.subTest(changes=changes):
                self.assertTrue(handoff(self.path, [doc], self.sources))
                text = PdfReader(self.path).pages[-1].extract_text()
                self.assertIn("Artikelspecifikation saknas", text)
                self.assertIn("300,00", text)
                self.assertNotRegex(text, "PRIVATE|Byggskruv|SECRET-SPILL")

    def test_all_modes_and_partial_selection(self):
        for export in (full, handoff):
            for mode in ("none", "original", "extract"):
                with self.subTest(mode=mode, export=export.__name__):
                    export(self.path, [self.doc], self.sources, mode)
                    text = " ".join(p.extract_text() for p in PdfReader(self.path).pages)
                    self.assertEqual("OTHER-CLIENT" in text, mode == "original")
                    self.assertEqual("Byggskruv" in text, mode != "none")
                    self.assertIn("300,00", text)
        self.doc["allocations"][1].update(object_id=41, markning="p1041")
        self.assertTrue(handoff(self.path, [self.doc], self.sources, indexes={"a": {0}}))
        text = PdfReader(self.path).pages[-1].extract_text()
        self.assertIn("300,00", text)
        self.assertNotRegex(text, "350,00|PRIVATE|Byggskruv|SECRET-SPILL")

    def test_several_short_extracts_share_a_page_then_single_project_original(self):
        extra = self.root / "sole.pdf"
        pdf = Canvas(str(extra))
        pdf.drawString(40, 700, "ORIGINAL FOR ONE CLIENT")
        pdf.save()
        others = [dict(self.doc, id=i, client_id=str(i), invoice_number=str(i)) for i in (8, 9)]
        sole = others[-1]
        sole.update(allocations=sole["allocations"][:1], net_amount="240", gross_amount="300", vat_amount="60")
        for export in (full, handoff):
            with self.subTest(export=export.__name__):
                message = export(self.path, [self.doc, *others], {"a":[self.source], "8":[self.source], "9":[extra]})
                self.assertIn("8", message)
                reader = PdfReader(self.path)
                pages = [reader.get_destination_page_number(b) for b in reader.outline]
                self.assertEqual(pages[0], pages[1])
                self.assertEqual(pages[2], pages[1]+1)
                self.assertIn("Byggskruv", reader.pages[pages[0]].extract_text())
                self.assertIn("Artikelspecifikation saknas", reader.pages[pages[0]].extract_text())
                self.assertIn("ORIGINAL FOR ONE CLIENT", reader.pages[-1].extract_text())

    def test_other_project_in_apparently_whole_original(self):
        only = dict(self.doc["allocations"][0], gross_amount="450", net_amount="360", vat_amount="90")
        self.doc["allocations"] = [only]
        self.assertTrue(handoff(self.path, [self.doc], self.sources))
        text = " ".join(page.extract_text() for page in PdfReader(self.path).pages)
        self.assertNotRegex(text, "PRIVATE|OTHER-CLIENT|SECRET-SPILL|P1035|P1040")
        self.assertIn("Artikelspecifikation saknas", text)

    def test_unavailable_or_partial_sources_do_not_attach(self):
        self.doc["allocations"][0]["net_amount"] = None
        entry = dict(indexes={0}, document=self.doc, error="missing", source_paths=[self.source], page_count=5)
        result = prepare_attachments([entry], OBJ, "auto", **FONT)
        self.assertEqual(entry["source_paths"], [])
        self.assertIsNone(entry["amounts"]["net_amount"])
        self.assertIn("300,00", result.pages[0].extract_text())

    def test_net_basis_rounding_and_gross_basis_are_separate(self):
        entry = dict(indexes={0}, document=self.doc, error=None, source_paths=[self.source], page_count=5)
        part = dict(marker="1041", object_options=[dict(id=41)], net_amount="240", vat_amount="60",
                    gross_amount="300.10", before_rounding="300", rounding="0.10",
                    items=[dict(item="A", description="Matched order", net_amount="240", order_id="A-1")])
        with patch("report_attachments.verified_original_order_allocation_proposal", return_value=[part]):
            self.doc["allocation_basis"] = "net"
            pdf = prepare_attachments([dict(entry)], OBJ, "auto", **FONT)
            self.assertIn("Matched order", pdf.pages[0].extract_text())
            self.doc["allocation_basis"] = "gross"
            pdf = prepare_attachments([dict(entry)], OBJ, "auto", **FONT)
            self.assertNotIn("Matched order", pdf.pages[0].extract_text())
            self.doc["allocations"][0].update(gross_amount="300.10", rounding_amount="0.10")
            pdf = prepare_attachments([dict(entry)], OBJ, "auto", **FONT)
            self.assertIn("Matched order", pdf.pages[0].extract_text())
            self.assertIn("300,10", pdf.pages[0].extract_text())

    def test_pagination_for_long_extracts(self):
        items = [dict(order_id="123", item=str(i), description=f"Test product number {i}") for i in range(90)]
        for row in items:
            row["net_amount"] = "1"
        entries = [dict(indexes={0}, document=self.doc, error=None, source_paths=[self.source], page_count=5)
                   for _ in range(3)]
        with patch("report_attachments._verified_rows", return_value=items):
            pdf = prepare_attachments(entries, OBJ, "auto", **FONT)
        for i, entry in enumerate(entries, 1):
            self.assertIn(f"Bilaga {i} ", pdf.pages[entry["extract_page"]-1].extract_text())
        self.assertEqual(sum(p.extract_text().count("Test product number") for p in pdf.pages), 270)
