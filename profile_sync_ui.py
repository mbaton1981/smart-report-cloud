"""Desktop controls for profile sync and on-demand report downloads."""

from pathlib import Path, PureWindowsPath
import json
import re

from PyQt6.QtCore import QThread, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QInputDialog, QMessageBox

from profile_sync import atomic_write, sha


class ProfileWorker(QThread):
    completed = pyqtSignal(object, str)

    def __init__(self, parent, job):
        super().__init__(parent)
        self.job = job

    def run(self):
        try:
            result = self.job()
        except Exception as error:
            self.completed.emit(None, str(error))
        else:
            self.completed.emit(result, "")


def show_reports(window, client):
    with client.state() as db:
        row = db.execute("SELECT records FROM state WHERE name='reports'").fetchone()
    items = json.loads(row[0]) if row else {}
    if not items:
        QMessageBox.information(
            window, "Сохранённые отчёты", "Дождитесь синхронизации профиля. Список отчётов пока пуст."
        )
        return
    labels = {}
    for key, ref in items.items():
        name, digest = json.loads(key)
        labels[f"{name}  ·  {digest[:10]}"] = name, ref
    choice, ok = QInputDialog.getItem(
        window, "Сохранённые отчёты", "Открыть файл", sorted(labels, key=str.casefold), 0, False
    )
    if not ok:
        return
    name, ref = labels[choice]
    suffix = Path(name).suffix.lower()
    if suffix not in (".pdf", ".png"):
        raise ValueError("Этот тип отчёта не поддерживается.")

    def get():
        rel = PureWindowsPath(name)
        if rel.drive or rel.root or ".." in rel.parts or any(":" in p for p in rel.parts):
            raise ValueError("Некорректное имя отчёта.")
        candidate = (client.reports / name).resolve()
        if (
            candidate.is_relative_to(client.reports.resolve())
            and candidate.is_file()
            and sha(candidate.read_bytes()) == ref[0]
        ):
            return candidate
        # Generate the local filename from verified content, never a remote path.
        if not re.fullmatch("[a-f0-9]{64}", ref[0]):
            raise ValueError("Некорректная контрольная сумма отчёта.")
        path = client.root / "opened-reports" / (ref[0] + suffix)
        if path.is_file() and sha(path.read_bytes()) == ref[0]:
            return path
        data = client.download(ref)
        atomic_write(path, data)
        return path

    def opened(path, error):
        if error:
            QMessageBox.warning(window, "Сохранённые отчёты", error)
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            QMessageBox.warning(window, "Сохранённые отчёты", "Не удалось открыть файл.")

    worker = ProfileWorker(window, get)
    worker.completed.connect(opened)
    worker.finished.connect(worker.deleteLater)
    worker.start()
