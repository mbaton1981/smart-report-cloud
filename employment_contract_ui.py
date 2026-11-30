"""Staff contract editor and immutable PDF copies in the existing protected document store."""
import base64
from datetime import datetime
import json

from PyQt6.QtCore import QDate, Qt
from PyQt6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
                             QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
                             QPushButton, QScrollArea, QTabWidget, QVBoxLayout, QWidget)

from employee_document_preview import DocumentThumbnail
from desktop_auth import app_data_dir
from employment_contract import (ARCHIVE_PREFIX, CONTINUATION, EMPLOYER, KINDS, PERSON, TERMS, TRIAL,
                                 agreement_pdf, new_agreement, read_agreement)
from payroll_preview import open_preview


def template_for(kind):
    root = app_data_dir()
    employer = {"company": "Bygger och renoverar i Sthlm AB"}
    company_file = root / "contract-employer.json"
    if company_file.exists():
        employer.update(json.loads(company_file.read_text(encoding="utf-8-sig")))
    return (TRIAL if kind == "trial" else CONTINUATION), employer


class ContractEditor(QDialog):
    def __init__(self, kind, values, parent):
        super().__init__(parent)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setWindowTitle("Условия договора · " + KINDS[kind])
        self.resize(750, 620)
        outer = QVBoxLayout(self)
        tabs = QTabWidget()
        outer.addWidget(tabs)
        self.fields = {}
        for title, keys in (("Условия", TERMS), ("Сотрудник", PERSON), ("Работодатель", EMPLOYER)):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            page = QWidget()
            form = QFormLayout(page)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            for key, label in keys.items():
                if key == "period_to" and kind == "continuation":
                    continue
                if key in ("form", "duties", "place", "pay", "hours", "holiday", "insurance", "notice", "other"):
                    field = QPlainTextEdit()
                    field.setPlainText(values[key])
                    field.setFixedHeight(110 if key == "duties" else 64)
                else:
                    field = QLineEdit(values[key])
                    field.setMaxLength(500)
                self.fields[key] = field
                form.addRow(label, field)
            scroll.setWidget(page)
            tabs.addTab(scroll, title)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        preview = buttons.addButton("Посмотреть PDF", QDialogButtonBox.ButtonRole.ActionRole)
        def show_preview():
            try:
                open_preview(agreement_pdf(kind, self.values()), "Anställningsavtal.pdf", self, title="Договор")
            except Exception:
                QMessageBox.warning(self, "Договор", "Не удалось сформировать PDF. Проверьте внесённые условия.")
        preview.clicked.connect(show_preview)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить версию в карточке")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def values(self):
        values = {key: (field.toPlainText() if isinstance(field, QPlainTextEdit) else field.text()).strip()
                  for key, field in self.fields.items()}
        values.setdefault("period_to", "")
        return values


class EmploymentContractTab(QWidget):
    def __init__(self, client, employee_id, current_record):
        super().__init__()
        self.client, self.current_record = client, current_record
        self.path = f"/{employee_id}/documents"
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        layout.addLayout(top)
        self.milestone = QLabel()
        layout.addWidget(self.milestone)
        self.kind = QComboBox()
        for key, title in KINDS.items():
            self.kind.addItem(title, key)
        top.addWidget(self.kind)
        create = QPushButton("Создать договор…")
        create.clicked.connect(self.create_contract)
        top.addWidget(create)
        blank = QPushButton("Бланк PDF…")
        blank.clicked.connect(self.blank)
        top.addWidget(blank)
        layout.addWidget(QLabel("Сохранённые договоры сотрудника"))
        self.listing = QListWidget()
        versions = QHBoxLayout()
        layout.addLayout(versions, 1)
        versions.addWidget(self.listing, 1)
        self.thumbnail = DocumentThumbnail(client, self.path, self.listing)
        versions.addWidget(self.thumbnail)
        self.note = QLabel()
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.open = QPushButton("Открыть, скачать или напечатать…")
        self.open.clicked.connect(self.open_saved)
        actions.addWidget(self.open)
        self.revise = QPushButton("Изменить условия…")
        self.revise.clicked.connect(self.revise_saved)
        actions.addWidget(self.revise)
        self.listing.itemSelectionChanged.connect(self.update_buttons)
        self.listing.itemDoubleClicked.connect(self.open_saved)
        self.update_buttons()

    def update_buttons(self):
        selected = bool(self.listing.selectedItems())
        self.open.setEnabled(selected)
        self.revise.setEnabled(selected)

    def refresh(self, selected_id=None):
        self.listing.clear()
        start = QDate.fromString(self.current_record()["card"]["start_date"], Qt.DateFormat.ISODate)
        if start.isValid():
            six_months = start.addMonths(6)
            label = "Шесть месяцев работы исполнилось" if six_months <= QDate.currentDate() else "Шесть месяцев работы исполнится"
            self.milestone.setText(f"{label} {six_months.toString('dd.MM.yyyy')}.")
        else:
            self.milestone.clear()
        try:
            for doc in self.client.request("GET", self.path)["documents"]:
                if doc["kind"] == "other" and doc["name"].startswith(ARCHIVE_PREFIX) and doc["name"].endswith(".pdf"):
                    item = QListWidgetItem(doc["name"][len(ARCHIVE_PREFIX):-4], self.listing)
                    item.setData(Qt.ItemDataRole.UserRole, doc)
                    if doc["id"] == selected_id:
                        self.listing.setCurrentItem(item)
            if self.listing.count() and self.listing.currentRow() == -1:
                self.listing.setCurrentRow(0)
            self.note.setText("" if self.listing.count() else "У сотрудника пока нет сохранённых договоров.")
        except ValueError as error:
            self.note.setText(str(error))

    def initial(self, blank=False):
        kind = self.kind.currentData()
        template, employer = template_for(kind)
        values = new_agreement(kind, template, employer, None if blank else self.current_record())
        start = QDate.fromString(values["period_from"], Qt.DateFormat.ISODate)
        if kind == "trial" and start.isValid() and not values["period_to"]:
            values["period_to"] = start.addMonths(6).addDays(-1).toString(Qt.DateFormat.ISODate)
        return kind, values

    def blank(self):
        try:
            kind, values = self.initial(blank=True)
            open_preview(agreement_pdf(kind, values), "Anställningsavtal-blankett.pdf", self, title="Бланк договора")
        except (ValueError, OSError, RuntimeError) as error:
            QMessageBox.warning(self, "Бланк договора", str(error))

    def create_contract(self):
        try:
            self.edit(*self.initial())
        except (ValueError, OSError, RuntimeError) as error:
            QMessageBox.warning(self, "Договор", str(error))

    def saved_pdf(self):
        doc = self.listing.currentItem().data(Qt.ItemDataRole.UserRole)
        result = self.client.request("GET", f"{self.path}/{doc['id']}")
        return doc["name"], base64.b64decode(result["content"], validate=True)

    def open_saved(self):
        if self.listing.currentItem() is None:
            return
        try:
            name, raw = self.saved_pdf()
            open_preview(raw, name, self, title="Сохранённый договор")
        except (ValueError, OSError, RuntimeError) as error:
            QMessageBox.warning(self, "Договор", str(error))

    def revise_saved(self):
        if self.listing.currentItem() is None:
            return
        try:
            _, raw = self.saved_pdf()
            self.edit(*read_agreement(raw))
        except (ValueError, OSError, RuntimeError) as error:
            QMessageBox.warning(self, "Условия договора", str(error))

    def edit(self, kind, values):
        editor = ContractEditor(kind, values, self)
        try:
            while editor.exec() == QDialog.DialogCode.Accepted:
                values = editor.values()
                if not values["employee"] or not values["company"]:
                    QMessageBox.warning(self, "Договор", "Заполните имена сотрудника и работодателя.")
                    continue
                missing = [TERMS[k] for k in ("start", "period_from", "form", "pay", "notice")
                           if not values[k] or "________" in values[k]]
                if missing and QMessageBox.question(
                    self, "Сохранить с пустыми полями?", "Проверьте поля: " + ", ".join(missing) + ". Сохранить эту версию?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
                ) != QMessageBox.StandardButton.Yes:
                    continue
                try:
                    raw = agreement_pdf(kind, values)
                    stamp = datetime.now().strftime("%Y-%m-%d %H.%M.%S")
                    label = "Provanställning" if kind == "trial" else "Tillsvidareanställning"
                    name = f"{ARCHIVE_PREFIX}{label} {stamp}.pdf"
                    result = self.client.request("POST", self.path, dict(kind="other", name=name,
                                                 content=base64.b64encode(raw).decode("ascii")))
                except Exception as error:
                    QMessageBox.warning(self, "Не удалось сохранить договор", str(error))
                    continue
                self.refresh(result["document"]["id"])
                return
        finally:
            editor.deleteLater()
