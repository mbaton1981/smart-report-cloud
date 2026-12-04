import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from expense_documents import ExtractionResult
from invoice_processing import recognize_invoice


class InvoiceProcessingTests(unittest.TestCase):
    def test_desktop_reuses_model_but_reads_each_image(self):
        import os
        import expense_documents as ed
        with patch.dict(os.environ, SMARTREPORT_EXPECTED_DATASET="isolated-test", RENDER=""), \
                patch.object(ed, "_desktop_ocr", None), patch.object(ed, "_create_local_ocr") as create:
            create.return_value.side_effect = ["first result", "second result"]
            self.assertEqual(ed._local_ocr_engine()("first image"), "first result")
            self.assertEqual(ed._local_ocr_engine()("second image"), "second result")
            create.assert_called_once_with()
            self.assertEqual([call.args for call in create.return_value.call_args_list],
                             [("first image",), ("second image",)])

    def test_receipt_candidate_uses_local_ocr_when_heading_is_missing_from_text(self):
        text = "\n".join((
            "Date 2026-11-12", "Transaction ID ch_123456789",
            "Description Amount", "Copilot Max $100.00 USD",
            "Copilot Usage $14.37 USD", "Total $114.37 USD*",
        ))
        extraction = ExtractionResult(
            text=text, method="текст PDF", confidence=1.0,
            pages=(text,), page_elements=((),),
        )
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "receipt.pdf"
            source.write_bytes(b"isolated test PDF placeholder")
            with patch("expense_documents.extract_local_document", return_value=extraction), \
                    patch("expense_documents.ocr_pdf_heading", return_value="Receipt") as ocr:
                result = recognize_invoice([source])

        ocr.assert_called_once_with(source)
        self.assertEqual(result["fields"]["document_type"], "receipt")
        self.assertEqual(result["fields"]["gross_amount"], "114.37")
        self.assertIsNone(result["fields"]["vat_amount"])
        self.assertIn("локальный OCR заголовка", result["methods"])


if __name__ == "__main__":
    unittest.main()
