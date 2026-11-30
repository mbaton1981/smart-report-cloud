from pathlib import Path
import tempfile
import unittest

from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from accountant_report import write_accountant_report
from expense_categories import CATEGORY_MATERIALS, CATEGORY_SUBCONTRACTOR_WORK


class AccountantCoverTests(unittest.TestCase):
    def test_customer_amounts_and_page_references_match_the_merged_originals(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            entries, documents, paths = [], [], {}
            for index, (category, net, pages) in enumerate([
                (CATEGORY_MATERIALS, "100", 2), (CATEGORY_MATERIALS, "50", 0),
                (CATEGORY_SUBCONTRACTOR_WORK, "25000", 1),
            ], 1):
                doc = dict(id=index, supplier_name=f"Supplier {index}", invoice_number=str(index))
                documents.append(doc)
                allocation = dict(expense_category=category, expense_category_source="user", net_amount=net)
                entries.append(dict(member={"kind": "expense"}, category=category, document=doc, label=doc["supplier_name"],
                                    currency="SEK", date="2026-11-30", allocation=allocation))
                if pages:
                    source = folder / f"original-{index}.pdf"
                    canvas = Canvas(str(source))
                    for page in range(pages):
                        canvas.drawString(50, 700, f"Original {index}, page {page + 1}")
                        canvas.showPage()
                    canvas.save()
                    paths[str(index)] = [source]
            output = folder / "report.pdf"
            write_accountant_report(output, {"name": "Test"}, entries, {}, "2026-11-30", material_percent=12,
                                    font="Helvetica", bold_font="Helvetica-Bold", copy_documents=documents,
                                    source_paths=paths)
            reader = PdfReader(output)
            cover = reader.pages[0].extract_text()
            for text in ("168,00 SEK", "25 000,00 SEK", "25 168,00 SEK", "Kopia saknas"):
                self.assertIn(text, cover)
            for index in (1, 3):
                actual = next(i for i, page in enumerate(reader.pages, 1)
                              if f"Original {index}, page 1" in page.extract_text())
                self.assertIn(f"{index} · s. {actual}", cover)
