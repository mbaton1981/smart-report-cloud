"""Review generated PDFs locally and manage explicitly archived report versions."""
from datetime import datetime
import json
from pathlib import Path
import re

from PyQt6.QtCore import QEventLoop, Qt
from PyQt6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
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


def older_versions(items):
    groups = {}
    for item in items:
        if not item["removed"]:
            group, seq = report_group(report_name(item))
            groups.setdefault(group, []).append((item, seq))
    result = set()
    for entries in groups.values():
        latest_date = max((item["saved"] or 0 for item, _ in entries), default=0)
        latest_number = max(seq for _, seq in entries)
        for item, seq in entries:
            if latest_date:
                older = item["saved"] is not None and item["saved"] < latest_date
            else:
                older = seq < latest_number
            if older and not item["protected"]:
                result.add(item["key"])
    return result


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
        if result.get("attachment_review"):
            message = QLabel(result["attachment_review"])
            message.setWordWrap(True)
            dialog.layout().insertWidget(0, message)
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
    only_old = QCheckBox("Только старые версии")
    filters = QHBoxLayout()
    search = QLineEdit()
    search.setPlaceholderText("Поиск по объекту или имени отчёта")
    filters.addWidget(search, 1)
    filters.addWidget(only_old)
    filters.addWidget(trash)
    layout.addLayout(filters)
    tree = QTreeWidget()
    tree.setHeaderLabels(["Отчёт и версии", "Дата файла", "Размер", "Состояние"])
    tree.setColumnWidth(0, 610)
    tree.setRootIsDecorated(False)
    layout.addWidget(tree)
    actions = QHBoxLayout()
    select_all = QPushButton("Выбрать все показанные")
    summary = QLabel()
    layout.addWidget(summary)
    view = QPushButton("Открыть")
    apply = QPushButton("В корзину")
    for button in (select_all, view, apply):
        actions.addWidget(button)
    layout.addLayout(actions)
    state = {}
    rows = []
    suggested = set()
    def checked(row):
        return row.checkState(0) == Qt.CheckState.Checked
    def available():
        return [r for r in rows if not r.isHidden() and r.data(0, Qt.ItemDataRole.CheckStateRole) is not None]
    def update_counts():
        visible = available()
        selected = [r for r in visible if checked(r)]
        size = sum(r.data(0, Qt.ItemDataRole.UserRole)["size"] for r in selected)
        summary.setText(f"Выбрано: {len(selected)} · {size / 1024 ** 2:.1f} МБ".replace(".", ","))
        select_all.setEnabled(bool(visible))
        select_all.setText("Снять выбор" if visible and len(selected) == len(visible) else "Выбрать все показанные")
        apply.setEnabled(bool(selected))
        view.setEnabled(tree.currentItem() is not None and not tree.currentItem().isHidden())
    def filter_rows():
        query = search.text().strip().casefold()
        for row in rows:
            key = row.data(0, Qt.ItemDataRole.UserRole)["key"]
            row.setHidden(query not in row.text(0).casefold() or (only_old.isChecked() and key not in suggested))
        update_counts()
    def toggle_all():
        visible = available()
        new_state = Qt.CheckState.Unchecked if all(checked(r) for r in visible) else Qt.CheckState.Checked
        tree.blockSignals(True)
        for row in visible:
            row.setCheckState(0, new_state)
        tree.blockSignals(False)
        update_counts()
    def refresh():
        try:
            snapshot = transfer(dialog, "Загружаем архив…", lambda: load_items(client))
        except Exception as error:
            rows.clear()
            tree.clear()
            update_counts()
            QMessageBox.warning(dialog, "Архив", str(error))
            return
        state.update(snapshot)
        rows.clear()
        tree.blockSignals(True)
        tree.clear()
        suggested.clear()
        suggested.update(older_versions(state["items"]))
        for item in sorted(state["items"], key=lambda i: (i["key"] not in suggested, report_name(i).casefold(), -(i["saved"] or 0))):
            if bool(item["removed"]) != trash.isChecked():
                continue
            name = report_name(item)
            when = item["saved"]
            date = datetime.fromtimestamp(when).strftime("%d.%m.%Y %H:%M") if when else "—"
            status = "Связан с документом" if item["protected"] else ("Старая версия" if item["key"] in suggested else "")
            row = QTreeWidgetItem(tree, [name, date, f"{item['size']/1024:,.0f} КБ", status])
            rows.append(row)
            row.setToolTip(0, name)
            row.setData(0, Qt.ItemDataRole.UserRole, item)
            if trash.isChecked() or not item["protected"]:
                row.setCheckState(0, Qt.CheckState.Checked if item["key"] in suggested else Qt.CheckState.Unchecked)
        tree.blockSignals(False)
        only_old.setEnabled(bool(suggested) and not trash.isChecked())
        only_old.setChecked(only_old.isEnabled())
        filter_rows()
        apply.setText("Восстановить" if trash.isChecked() else "В корзину")
    def change():
        keys = [r.data(0, Qt.ItemDataRole.UserRole)["key"] for r in available() if checked(r)]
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
        if not row or row.isHidden():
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
    select_all.clicked.connect(toggle_all)
    only_old.toggled.connect(filter_rows)
    search.textChanged.connect(filter_rows)
    tree.itemChanged.connect(update_counts)
    tree.itemSelectionChanged.connect(update_counts)
    apply.clicked.connect(change)
    trash.toggled.connect(refresh)
    refresh()
    dialog.exec()
