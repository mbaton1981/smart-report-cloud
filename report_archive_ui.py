"""Review generated PDFs locally and manage explicitly archived report versions."""
from datetime import datetime
import json
from pathlib import Path
import re

from PyQt6.QtCore import QEventLoop, Qt
from PyQt6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QLabel,
                             QMessageBox, QProgressDialog, QPushButton, QTreeWidget,
                             QTreeWidgetItem, QVBoxLayout)

from payroll_preview import PayrollPdfPreviewDialog
from profile_sync import CHUNK, MAX_FILE, sha
from profile_sync_ui import ProfileWorker


def transfer(parent, title, job):
    progress = QProgressDialog(title, "", 0, 0, parent)
    progress.setCancelButton(None)
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
    loop = QEventLoop()
    result = []
    worker = ProfileWorker(parent, job)
    def completed(value, error):
        result.extend((value, error))
        loop.quit()
    worker.completed.connect(completed)
    progress.show()
    worker.start()
    loop.exec()
    worker.wait()
    worker.deleteLater()
    progress.close()
    if result[1]:
        raise RuntimeError(result[1])
    return result[0]


def report_group(name):
    """The generated filename ends in a reporting period and an optional copy number."""
    match = re.fullmatch(r"(Full-object-report_.+_(?:\d{4}-\d{2}-\d{2}|all-period))(?:_(\d+))?\.pdf",
                         name, re.I)
    return (match[1], int(match[2] or 1)) if match else (name, 0)


def report_name(item):
    return json.loads(item["key"])[0]


def load_items(client):
    snapshot = client.http("GET", "/archive").json()
    with client.state() as db:
        dates = { (Path(p), h): stamp / 1e9 for p, h, stamp in
                  db.execute("SELECT path,hash,mtime FROM scanned") }
    for item in snapshot["items"]:
        if not item["saved"]:
            item["saved"] = dates.get((client.reports / report_name(item), item["ref"][0]))
    return snapshot


def archive_pdf(dialog, client, path):
    snapshot = transfer(dialog, "Проверяем архив…", lambda: load_items(client))
    group, _ = report_group(path.name)
    prior = [i for i in snapshot["items"] if not i["removed"] and report_group(report_name(i))[0] == group]
    keys = []
    if prior:
        latest = max(prior, key=lambda i: (i["saved"] or 0, report_group(report_name(i))[1]))
        decision = QMessageBox(dialog)
        decision.setWindowTitle("Сохранить в архив")
        decision.setText("В архиве есть отчёт по этому объекту за тот же период.\n" + report_name(latest))
        replace = None
        if not latest["protected"]:
            replace = decision.addButton("Заменить предыдущий", QMessageBox.ButtonRole.AcceptRole)
            decision.setDefaultButton(replace)
        keep = decision.addButton("Оставить обе версии", QMessageBox.ButtonRole.ActionRole)
        decision.addButton(QMessageBox.StandardButton.Cancel)
        decision.exec()
        chosen = decision.clickedButton()
        if chosen is None or chosen not in (replace, keep):
            return False
        if chosen is replace:
            keys = [latest["key"]]

    def save():
        if path.stat().st_size > MAX_FILE:
            raise ValueError("Размер отчёта превышает 100 МБ.")
        data = path.read_bytes()
        parts = []
        for offset in range(0, len(data), CHUNK):
            block = data[offset:offset + CHUNK]
            digest = sha(block)
            client.http("PUT", "/chunks/" + digest, data=block)
            parts.append(digest)
        client.http("POST", "/archive", json=dict(action="save", version=snapshot["version"],
                    keys=keys, name=path.name, ref=[sha(data), parts]))
    transfer(dialog, "Сохраняем отчёт…", save)
    return True


def preview_full_report(window, result):
    path = Path(result["path"])
    try:
        def save(dialog):
            try:
                saved = archive_pdf(dialog, window._profile_client(), path)
                if saved:
                    window._start_profile_sync(force=True)
                return saved
            except Exception as error:
                QMessageBox.warning(dialog, "Сохранить в архив", str(error))
                return False
        # Keep the PDF in memory while it is displayed, including print and Save As.
        dialog = PayrollPdfPreviewDialog(path.read_bytes(), Path.home() / path.name, window, archive_report=save)
        dialog.setWindowTitle("Полный отчёт по объекту · Предпросмотр")
        dialog.source = Path(path.name)
        dialog.update_page(0)
        if result.get("incomplete_reasons"):
            label = QLabel("Пакет неполный. " + " ".join(result["incomplete_reasons"]))
            label.setWordWrap(True)
            dialog.layout().insertWidget(0, label)
        dialog.exec()
    except Exception as error:
        QMessageBox.warning(window, "Предпросмотр PDF", str(error))
    finally:
        result["preview_dir"].cleanup()


def manage(parent, client):
    dialog = QDialog(parent)
    dialog.setWindowTitle("Разобрать архив")
    dialog.resize(1040, 640)
    layout = QVBoxLayout(dialog)
    trash = QCheckBox("Корзина · 30 дней")
    layout.addWidget(trash)
    tree = QTreeWidget()
    tree.setHeaderLabels(["Отчёт и версии", "Дата файла", "Размер", "Состояние"])
    tree.setColumnWidth(0, 610)
    layout.addWidget(tree)
    actions = QHBoxLayout()
    older = QPushButton("Отметить старые версии группы")
    view = QPushButton("Открыть")
    apply = QPushButton("В корзину")
    for button in (older, view, apply):
        actions.addWidget(button)
    layout.addLayout(actions)
    state = {}
    groups = {}
    def refresh():
        try:
            snapshot = transfer(dialog, "Загружаем архив…", lambda: load_items(client))
        except Exception as error:
            QMessageBox.warning(dialog, "Архив", str(error))
            return
        state.update(snapshot)
        tree.clear()
        groups.clear()
        for item in sorted(state["items"], key=lambda i: (report_name(i).casefold(), i["saved"] or 0)):
            if bool(item["removed"]) != trash.isChecked():
                continue
            name = report_name(item)
            group, _ = report_group(name)
            if group not in groups:
                head = QTreeWidgetItem(tree, [group])
                groups[group] = head
            when = item["saved"]
            date = datetime.fromtimestamp(when).strftime("%d.%m.%Y %H:%M") if when else "—"
            row = QTreeWidgetItem(groups[group], [name, date, f"{item['size']/1024:,.0f} КБ",
                    "Связан с документом" if item["protected"] else ""])
            row.setData(0, Qt.ItemDataRole.UserRole, item)
            if trash.isChecked() or not item["protected"]:
                row.setCheckState(0, Qt.CheckState.Unchecked)
        tree.expandAll()
        older.setEnabled(not trash.isChecked())
        apply.setText("Восстановить" if trash.isChecked() else "В корзину")
    def check_older():
        head = tree.currentItem()
        if head is None:
            return
        head = head.parent() or head
        rows = [head.child(i) for i in range(head.childCount())]
        ordered = sorted(rows, key=lambda r: (r.data(0, Qt.ItemDataRole.UserRole)["saved"] or 0,
                                               report_group(r.text(0))[1]), reverse=True)
        for row in ordered[1:]:
            if not row.data(0, Qt.ItemDataRole.UserRole)["protected"]:
                row.setCheckState(0, Qt.CheckState.Checked)
    def change():
        keys = [r.data(0, Qt.ItemDataRole.UserRole)["key"] for head in groups.values()
                for r in (head.child(i) for i in range(head.childCount())) if r.checkState(0)==Qt.CheckState.Checked]
        if not keys:
            QMessageBox.information(dialog, "Архив", "Отметьте нужные версии галочками.")
            return
        restore = trash.isChecked()
        if not restore and QMessageBox.question(dialog, "Переместить в корзину?",
                f"Выбрано отчётов: {len(keys)}. Их можно восстановить в течение 30 дней.") != QMessageBox.StandardButton.Yes:
            return
        try:
            transfer(dialog, "Обновляем архив…", lambda: client.http("POST", "/archive",
                     json=dict(version=state["version"], keys=keys, action="restore" if restore else "trash")))
            parent._start_profile_sync(force=True)
        except Exception as error:
            QMessageBox.warning(dialog, "Архив", str(error))
        refresh()
    def open_item():
        row = tree.currentItem()
        if not row or not row.parent():
            return
        item = row.data(0, Qt.ItemDataRole.UserRole)
        try:
            data = transfer(dialog, "Открываем отчёт…", lambda: client.download(item["ref"]))
            name = Path(report_name(item)).name
            if name.lower().endswith(".png"):
                from PyQt6.QtGui import QPixmap
                from PyQt6.QtWidgets import QScrollArea
                photo = QDialog(dialog)
                photo.setWindowTitle(name)
                label = QLabel()
                bitmap = QPixmap()
                if not bitmap.loadFromData(data, "PNG"):
                    raise ValueError("Не удалось открыть PNG.")
                label.setPixmap(bitmap)
                area = QScrollArea()
                area.setWidget(label)
                QVBoxLayout(photo).addWidget(area)
                photo.resize(900, 650)
                photo.exec()
            else:
                preview = PayrollPdfPreviewDialog(data, Path.home()/name, dialog)
                preview.setWindowTitle(name)
                preview.exec()
        except Exception as error:
            QMessageBox.warning(dialog, "Архив", str(error))
    view.clicked.connect(open_item)
    tree.itemDoubleClicked.connect(lambda *_: open_item())
    older.clicked.connect(check_older)
    apply.clicked.connect(change)
    trash.toggled.connect(refresh)
    refresh()
    dialog.exec()
