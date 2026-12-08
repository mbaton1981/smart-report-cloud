from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                             QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
                             QPushButton, QVBoxLayout)

from analytics_ui import _run_correction
from fortnox_expenses import Fortnox, export_files, imported_ids, import_originals, load_connection, save_connection
from incoming_documents import IncomingStore


def connection_settings(parent, path):
    try:
        current = load_connection(path)
    except ValueError:
        current = {}
    dialog = QDialog(parent)
    dialog.setWindowTitle("Подключение Fortnox")
    form = QFormLayout(dialog)
    help_text = QLabel('Зарегистрируйте частную интеграцию в '
                       '<a href="https://www.fortnox.se/developer/developer-portal">Fortnox Developer Portal</a> '
                       'и разрешите доступ к документам фирмы через Service Account. '
                       'Параметры сохраняются в защищённом виде для текущего пользователя Windows.')
    help_text.setOpenExternalLinks(True)
    help_text.setWordWrap(True)
    form.addRow(help_text)
    inputs = {}
    for key, label in (("tenant", "Tenant ID фирмы"), ("client", "Client ID интеграции"),
                       ("secret", "Client Secret интеграции")):
        inputs[key] = QLineEdit(current.get(key, ""))
        if key == "secret":
            inputs[key].setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow(label, inputs[key])
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
    form.addRow(buttons)
    buttons.rejected.connect(dialog.reject)

    def save():
        credentials = {k: v.text().strip() for k, v in inputs.items()}
        if not all(credentials.values()) or not credentials["tenant"].isascii() or not credentials["tenant"].isdigit():
            QMessageBox.warning(dialog, "Подключение", "Заполните три поля. Tenant ID состоит из цифр.")
            return
        try:
            _run_correction(dialog, "Проверяем доступ к фирме…", lambda: bool(Fortnox(credentials)))
            save_connection(path, credentials)
        except (ValueError, OSError, RuntimeError) as error:
            QMessageBox.warning(dialog, "Подключение Fortnox", str(error))
            return
        dialog.accept()
    buttons.accepted.connect(save)
    return bool(dialog.exec())


def open_import(host):
    root = host._incoming_documents_root()
    settings_path = root.parent / (root.name + "-fortnox.dat")
    dialog = QDialog(host)
    dialog.setWindowTitle("Расходы из Fortnox")
    dialog.resize(780, 500)
    layout = QVBoxLayout(dialog)
    status = QLabel("Проверьте доступные оригиналы в Fortnox или выберите выгрузку PDF, фото или ZIP.")
    status.setWordWrap(True)
    status.setTextFormat(Qt.TextFormat.PlainText)
    layout.addWidget(status)
    actions = QHBoxLayout()
    fetch = QPushButton("Проверить Fortnox")
    local = QPushButton("Импорт из файлов…")
    setup = QPushButton("Подключение…")
    for button in (fetch, local, setup):
        actions.addWidget(button)
    layout.addLayout(actions)
    files = QListWidget()
    layout.addWidget(files)
    buttons = QHBoxLayout()
    select_all = QPushButton("Выбрать все")
    import_button = QPushButton("Загрузить выбранные на проверку")
    import_button.setEnabled(False)
    close = QPushButton("Закрыть")
    for button in (select_all, import_button, close):
        buttons.addWidget(button)
    layout.addLayout(buttons)
    close.clicked.connect(dialog.accept)
    client = None

    def configure():
        nonlocal client
        if connection_settings(dialog, settings_path):
            client = None
            files.clear()
            import_button.setEnabled(False)
            status.setText("Подключение сохранено. Нажмите «Проверить Fortnox».")

    def listing():
        nonlocal client
        files.clear()
        import_button.setEnabled(False)
        try:
            credentials = load_connection(settings_path)
            if not credentials:
                configure()
                credentials = load_connection(settings_path)
            if not credentials:
                return

            def work():
                connection = Fortnox(credentials)
                rows, errors = connection.list_files()
                root.parent.mkdir(parents=True, exist_ok=True)
                store = IncomingStore(root, None)
                try:
                    done = imported_ids(store, connection.tenant)
                finally:
                    store.conn.close()
                return connection, [row for row in rows if row.file_id not in done], errors

            client, rows, errors = _run_correction(dialog, "Ищем фактуры и вложения проводок…", work)
            for entry in rows:
                item = QListWidgetItem(f"{entry.group} · {entry.name}")
                item.setData(Qt.ItemDataRole.UserRole, entry)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Unchecked)
                files.addItem(item)
            status.setText(f"Доступно для проверки: {len(rows)}." + ("\n" + "\n".join(errors) if errors else ""))
        except (RuntimeError, ValueError, OSError) as error:
            status.setText(str(error))

    def checked():
        return [files.item(i) for i in range(files.count()) if files.item(i).checkState() == Qt.CheckState.Checked]

    def toggle():
        state = Qt.CheckState.Unchecked if files.count() == len(checked()) else Qt.CheckState.Checked
        files.blockSignals(True)
        for i in range(files.count()):
            files.item(i).setCheckState(state)
        files.blockSignals(False)
        import_button.setEnabled(bool(checked()))

    def ingest(paths=None):
        items = [row.data(Qt.ItemDataRole.UserRole) for row in checked()]
        if not paths and (not items or client is None):
            return
        try:
            try:
                snapshot = host.incoming_register_snapshot()
                notice = ""
            except ValueError:
                snapshot = []
                notice = " Полный реестр недоступен. Сверка с ним потребуется при подтверждении."
            def work():
                if paths:
                    return import_originals(root, export_files(paths), snapshot)
                entries = ((row, lambda entry=row: client.download(entry)) for row in items)
                return import_originals(root, entries, snapshot, client.tenant)
            added, skipped, errors = _run_correction(dialog, "Загружаем и распознаём оригиналы…", work)
            status.setText(f"Добавлено на проверку: {added}. Уже встречались: {skipped}. Ошибок: {len(errors)}." + notice)
            if added:
                host.incoming_review_changed()
            if not paths and not errors:
                for item in reversed(checked()):
                    files.takeItem(files.row(item))
                import_button.setEnabled(False)
            if errors:
                box = QMessageBox(QMessageBox.Icon.Warning, "Импорт Fortnox", status.text(), parent=dialog)
                box.setDetailedText("\n".join(errors))
                box.exec()
        except (ValueError, OSError, RuntimeError) as error:
            status.setText(str(error))

    def pick():
        paths, _ = QFileDialog.getOpenFileNames(dialog, "Выгрузка Fortnox", "",
                                                "Документы (*.pdf *.jpg *.jpeg *.png *.zip)")
        if paths:
            ingest(paths)

    local.clicked.connect(pick)
    setup.clicked.connect(configure)
    fetch.clicked.connect(listing)
    select_all.clicked.connect(toggle)
    files.itemChanged.connect(lambda: import_button.setEnabled(bool(checked())))
    import_button.clicked.connect(lambda: ingest())
    dialog.exec()
