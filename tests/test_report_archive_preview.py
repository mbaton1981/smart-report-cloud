import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication, QPushButton, QWidget
from reportlab.pdfgen.canvas import Canvas

from report_archive_ui import PayrollPdfPreviewDialog, preview_full_report


class PreviewArchiveTests(unittest.TestCase):
    def test_fifteen_previews_leave_no_files_or_cloud_calls(self):
        app = QApplication.instance() or QApplication([])
        parent = QWidget()
        def inspect(dialog):
            self.assertIn("Сохранить в архив", [b.text() for b in dialog.findChildren(QPushButton)])
            dialog.reject()
        with tempfile.TemporaryDirectory() as root:
            with patch.object(PayrollPdfPreviewDialog, "exec", inspect), patch("report_archive_ui.archive_pdf") as upload, \
                    patch("report_archive_ui.QMessageBox.warning", side_effect=AssertionError):
                for _ in range(15):
                    temp = tempfile.TemporaryDirectory(dir=root)
                    path = Path(temp.name) / "report.pdf"
                    pdf = Canvas(str(path))
                    pdf.drawString(40, 40, "preview")
                    pdf.save()
                    preview_full_report(parent, dict(path=path, preview_dir=temp))
                    self.assertFalse(path.exists())
                upload.assert_not_called()
            self.assertEqual(list(Path(root).iterdir()), [])
