"""Send the customer PDF or prepare a draft in the same Loopia mailbox."""
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
import re
from urllib.parse import urlencode

from PyQt6.QtCore import QEventLoop, Qt, QThreadPool, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QCompleter, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QProgressDialog,
)

import accountant_mail as mail
from accountant_mail_ui import loopia_account
import info_mail


def recent_recipients(settings, password):
    with info_mail._open_mailbox(settings, password) as client:
        counts = info_mail._select_readonly(client, settings.sent_folder)
        total = int(counts[0])
        if not total:
            return []
        headers = info_mail._require_ok(client.fetch(
            f"{max(1, total - 149)}:{total}", "(BODY.PEEK[HEADER.FIELDS (TO CC)])"
        ), "Не удалось получить адреса из отправленных писем.")
    contacts = {}
    for entry in reversed(headers):
        if not isinstance(entry, tuple) or not isinstance(entry[1], bytes):
            continue
        message = BytesParser(policy=policy.default).parsebytes(entry[1], headersonly=True)
        for name, addr in getaddresses([str(h) for h in message.get_all("To", []) + message.get_all("Cc", [])]):
            try:
                address = mail.address_value(addr)
            except ValueError:
                continue
            contacts.setdefault(address.casefold(), (name, address))
    return list(contacts.values())


def draft_folder(client):
    folders = info_mail._require_ok(client.list(), "Не удалось получить папки Loopia.")
    candidates = []
    for line in folders:
        if not isinstance(line, bytes):
            continue
        match = re.fullmatch(rb'\(([^)]*)\) (?:"[^"]*"|NIL) (.+)', line)
        if not match:
            continue
        flags = match[1].lower().split()
        token = match[2]
        if b"\\noselect" in flags:
            continue
        if b"\\drafts" in flags:
            return token
        if token.strip(b'"').lower() in (b"drafts", b"utkast", b"inbox.drafts", b"inbox/drafts"):
            candidates.append(token)
    if len(candidates) == 1:
        return candidates[0]
    raise ValueError("Не удалось определить папку черновиков Loopia. Откройте веб-почту и проверьте папку Utkast.")


def submit(settings, password, message, *, draft):
    if settings.host.strip().lower() != mail.MAIL_HOST:
        raise ValueError("Проверьте сервер ящика Loopia.")
    data = message.as_bytes(policy=policy.SMTP)
    if draft:
        appending = False
        try:
            with info_mail._open_mailbox(settings, password) as client:
                folder = draft_folder(client)
                appending = True
                status, _ = client.append(folder, r"(\Draft \Seen)", None, data)
                if status != "OK":
                    raise ValueError("Loopia отклонила черновик. Проверьте свободное место и размер PDF.")
        except info_mail.InfoMailError:
            if appending:
                raise ValueError("Связь прервалась. Перед повтором проверьте черновики Loopia.") from None
            raise
        return folder.strip(b'"').decode("ascii")
    recipient = mail.address_value(str(message["To"] or ""))
    _, error = mail.deliver_message(message, password, settings.email_address, recipient)
    if error:
        raise ValueError(error)
    try:
        with info_mail._open_mailbox(settings, password) as client:
            folder = '"' + settings.sent_folder.replace("\\", "\\\\").replace('"', '\\"') + '"'
            info_mail._require_ok(client.append(folder, r"(\Seen)", None, data), "Не удалось сохранить копию.")
    except Exception:
        return "Loopia приняла письмо, но сохранение копии в отправленных не подтверждено."
    return "Loopia приняла письмо. Копия сохранена в отправленных."


class ReportMessageDialog(QDialog):
    def contacts_loaded(self, _request, contacts, error):
        if error or not contacts:
            self.hint.setText("Введите адрес или выберите «Контакты Loopia…», чтобы открыть адресную книгу в веб-почте.")
            return
        self.addresses = {f"{name} <{address}>" if name else address: address for name, address in contacts}
        completer = QCompleter(list(self.addresses), self.recipient)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.recipient.setCompleter(completer)
        self.hint.setText("Подсказки — из отправленных писем. Полная адресная книга — в «Контакты Loopia…».")


def compose_report(parent, filename, pdf, subject, body, task_type):
    try:
        account = loopia_account(parent)
    except Exception as error:
        QMessageBox.warning(parent, "Почта Loopia", str(error))
        return
    if not account:
        return
    settings, password = account
    dialog = ReportMessageDialog(parent)
    dialog.setWindowTitle("Отправить отчёт через Loopia")
    dialog.resize(640, 380)
    form = QFormLayout(dialog)
    form.addRow("От кого", QLabel(settings.email_address))
    dialog.recipient = QLineEdit()
    dialog.recipient.setPlaceholderText("Имя или адрес получателя")
    dialog.addresses = {}
    form.addRow("Кому", dialog.recipient)
    dialog.hint = QLabel("Загружаются недавние адресаты Loopia…")
    dialog.hint.setWordWrap(True)
    form.addRow(dialog.hint)
    title = QLineEdit(subject)
    text = QPlainTextEdit(body)
    form.addRow("Тема", title)
    form.addRow("Письмо", text)
    form.addRow("Вложение", QLabel(filename))
    buttons = QDialogButtonBox()
    send = buttons.addButton("Отправить", QDialogButtonBox.ButtonRole.ActionRole)
    web = buttons.addButton("Контакты Loopia…", QDialogButtonBox.ButtonRole.ActionRole)
    web.setToolTip("Сохранить письмо с PDF в черновиках и выбрать получателей в веб-почте Loopia.")
    cancel = buttons.addButton("Отмена", QDialogButtonBox.ButtonRole.RejectRole)
    cancel.setDefault(True)
    for button in (send, web):
        button.setAutoDefault(False)
    form.addRow(buttons)
    message = None
    draft = False

    def prepare(as_draft):
        nonlocal message, draft
        value = dialog.recipient.text().strip()
        recipient = dialog.addresses.get(value, value)
        try:
            if not as_draft or recipient:
                recipient = mail.address_value(recipient)
            message = mail.pdf_message(settings.email_address, recipient, title.text(), text.toPlainText(), filename, pdf)
        except ValueError as error:
            QMessageBox.warning(dialog, "Письмо", str(error))
            return
        draft = as_draft
        dialog.accept()

    send.clicked.connect(lambda: prepare(False))
    web.clicked.connect(lambda: prepare(True))
    cancel.clicked.connect(dialog.reject)
    contacts_task = task_type(0, lambda _: recent_recipients(settings, password))
    contacts_task.signals.completed.connect(dialog.contacts_loaded)
    QThreadPool.globalInstance().start(contacts_task)
    accepted = dialog.exec()
    dialog.deleteLater()
    if not accepted:
        return
    progress = QProgressDialog("Сохраняю черновик Loopia…" if draft else "Отправляю через Loopia…", "", 0, 0, parent)
    progress.setCancelButton(None)
    progress.setWindowModality(Qt.WindowModality.ApplicationModal)
    loop = QEventLoop()
    outcome = []

    def done(_, result, error):
        outcome.append((result, error))
        loop.quit()

    task = task_type(0, lambda _: submit(settings, password, message, draft=draft))
    task.signals.completed.connect(done)
    progress.show()
    QThreadPool.globalInstance().start(task)
    loop.exec()
    progress.close()
    result, error = outcome[0]
    if error:
        QMessageBox.warning(parent, "Почта Loopia", error)
    elif draft:
        url = "https://webmail.loopia.se/?" + urlencode({"_task": "mail", "_mbox": result})
        opened = QDesktopServices.openUrl(QUrl(url))
        status = "В веб-почте откройте черновик" if opened else "Откройте Loopia → Черновики и выберите письмо"
        QMessageBox.information(parent, "Черновик сохранён", f"{status} «{message['Subject']}» в ящике {settings.email_address}. В поле «Кому» начните вводить имя.")
    else:
        QMessageBox.information(parent, "Отчёт отправлен", result)
