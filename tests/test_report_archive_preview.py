import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QCheckBox, QDialog, QLineEdit, QMessageBox, QPushButton, QTreeWidget, QWidget
from reportlab.pdfgen.canvas import Canvas

from report_archive_ui import PayrollPdfPreviewDialog, manage, older_versions, preview_full_report


class PreviewArchiveTests(unittest.TestCase):
    def test_bulk_cleanup_across_objects_and_only_visible_selection(self):
        qt = QApplication.instance() or QApplication([])
        parent = QWidget()
        parent._start_profile_sync = Mock()
        def item(name, date, protected=False):
            return dict(key=json.dumps([name, str(date)]), saved=date, protected=protected, removed=None, size=1024)
        items = []
        for obj in ["Alpha", "Beta"]:
            stem = "Full-object-report_" + obj + "_all-period"
            items.extend([item(stem+".pdf", 1), item(stem+"_2.pdf", 2, True), item(stem+"_3.pdf", 3)])
        items.append(item("third.pdf", None))
        client = Mock()
        def exercise(dialog):
            tree = dialog.findChild(QTreeWidget)
            rows = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
            def selected():
                return [r.text(0) for r in rows if not r.isHidden() and r.checkState(0)==Qt.CheckState.Checked]
            def button(label):
                return next(b for b in dialog.findChildren(QPushButton) if b.text()==label)
            self.assertEqual(len(selected()), 2)
            client.http.assert_not_called()
            next(c for c in dialog.findChildren(QCheckBox) if c.text()=="Только старые версии").click()
            self.assertEqual(sum(not r.isHidden() for r in rows), 7)
            dialog.findChild(QLineEdit).setText("Alpha")
            button("Выбрать все показанные").click()
            self.assertEqual(len(selected()), 2)
            self.assertTrue(all("Alpha" in name and "_2.pdf" not in name for name in selected()))
            button("Снять выбор").click()
            self.assertFalse(button("В корзину").isEnabled())
            dialog.findChild(QLineEdit).setText("Beta")
            button("В корзину").click()
            self.assertEqual(client.http.call_args.kwargs["json"]["keys"], [items[3]["key"]])
        with patch("report_archive_ui.load_items", return_value={"version":1,"items":items}), \
                patch("report_archive_ui.transfer", side_effect=lambda _, title, job: job()), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QDialog, "exec", exercise):
            manage(parent, client)
        self.assertFalse(older_versions([item("same.pdf", None), item("same.pdf", 3)]))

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
