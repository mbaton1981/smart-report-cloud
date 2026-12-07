from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import sqlite3

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from offer_values import pdf_prices
import desktop_theme


FIELDS = (
    ("total_net", "Цена оферты до ROT, SEK"),
    ("material_sales_net", "Из неё материалы клиенту, SEK"),
    ("material_budget_net", "Ваш бюджет закупки материалов, SEK"),
    ("planned_hours", "План рабочих часов"),
)


def fmt(value):
    return f"{Decimal(str(value)):,.2f}".replace(",", " ").replace(".", ",") if value is not None else "—"


class OfferOverview(QGroupBox):
    changed = pyqtSignal()
    history_requested = pyqtSignal(int)
    documents_requested = pyqtSignal()

    def __init__(self):
        super().__init__("По согласованной оферте · за весь объект")
        layout = QVBoxLayout(self)
        self.source = QLabel()
        self.source.setTextFormat(Qt.TextFormat.PlainText)
        self.source.setWordWrap(True)
        layout.addWidget(self.source)
        self.grid_panel = QWidget()
        grid = QGridLayout(self.grid_panel)
        grid.setContentsMargins(0, 0, 0, 0)
        for col, title in enumerate(("Без НДС, SEK", "По плану", "Факт", "Остаток")):
            header = QLabel(title)
            if col:
                header.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            desktop_theme.apply_style(header, "color: #a0aec0; font-weight: 600;")
            grid.addWidget(header, 0, col)
        self.cells = []
        for row, name in enumerate(("Выставлено по объекту", "Материалы в счетах клиенту",
                                    "Закупки материалов", "Работа, ч"), 1):
            grid.addWidget(QLabel(name), row, 0)
            cells = []
            for col in range(1, 4):
                cell = QLabel("—")
                cell.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if col == 3:
                    font = cell.font()
                    font.setBold(True)
                    cell.setFont(font)
                grid.addWidget(cell, row, col)
                cells.append(cell)
            self.cells.append(cells)
        layout.addWidget(self.grid_panel)
        self.note = QLabel()
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        actions = QHBoxLayout()
        self.configure = QPushButton("Указать суммы оферты…")
        self.configure.clicked.connect(lambda: self.edit() if self.offers else self.documents_requested.emit())
        self.history = QPushButton("История счетов…")
        self.history.clicked.connect(lambda: self.history_requested.emit(self.local_id))
        actions.addWidget(self.configure)
        actions.addWidget(self.history)
        actions.addStretch()
        layout.addLayout(actions)
        self.hide()

    def select(self, store, key, local_id, documents):
        self.store, self.key, self.local_id = store, key, local_id
        self.offers = [d for d in documents if d["category"] == "Оферта" and d["offer_status"] == "Согласована"]
        self.plans = store.offer_plans(key) if self.offers else {}
        self.offer = next((d for d in self.offers if self.plans.get(d["id"], {}).get("active")), None)
        self.plan = self.plans[self.offer["id"]] if self.offer else {}
        self.source.setText(
            f"{self.offer['title']} · версия {self.offer['offer_version']} · все выставленные счета объекта" if self.offer else
            "Выберите оферту и сверьте её суммы." if self.offers else
            "Добавьте оферту в «Документы» и укажите статус «Согласована»."
        )
        self.configure.setText("Изменить условия оферты…" if self.plan else
                               "Указать суммы оферты…" if self.offers else "Открыть документы")
        self.grid_panel.setVisible(bool(self.offers))
        self.history_note = self.expense_note = ""
        for row, (field, _) in enumerate(FIELDS):
            self.set_row(row, field, None)
        self.note.setText("")
        self.setVisible(True)

    def set_row(self, row, field, actual, *, partial=False):
        target = self.plan.get(field)
        cells = self.cells[row]
        cells[0].setText(fmt(target))
        cells[1].setText("Уточнить *" if partial and not actual else fmt(actual) + (" *" if partial else ""))
        left = Decimal(target) - Decimal(str(actual)) if target is not None and actual is not None and not partial else None
        cells[2].setText(fmt(left))
        color = "#f6ad55" if left is not None and left < 0 else "#63b3ed"
        desktop_theme.apply_style(cells[2], f"color: {color}; font-weight: 700;")

    def show_history(self, result, error):
        if error:
            self.history_note = "История недоступна. " + str(error)
        else:
            total, material, missing_total, missing_material = result
            self.set_row(0, "total_net", total, partial=bool(missing_total))
            self.set_row(1, "material_sales_net", material, partial=bool(missing_material))
            issues = list(dict.fromkeys(missing_total + missing_material))
            self.history_note = ("* В истории неполная сумма или разбивка: " + ", ".join(issues)) if issues else ""
        self.update_note()

    def show_costs(self, result):
        known = result["expense_linked"] and result["expense_snapshot_available"]
        self.set_row(2, "material_budget_net", result["material_net_sek"] if known else None,
                     partial=bool(result["material_incomplete"]))
        self.set_row(3, "planned_hours", result["hours"])
        self.expense_note = ("Снимок расходов недоступен." if not known else
                             "* Закупки неполны. Проверьте категории, валюту и нетто долей." if result["material_incomplete"] else "")
        if known and not result["expense_online"]:
            self.expense_note += " Расходы по последнему доступному снимку."
        self.update_note()

    def update_note(self):
        self.note.setText(" ".join(filter(None, (self.history_note, self.expense_note))))

    def edit(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Условия оферты для обзора")
        layout = QFormLayout(dialog)
        choice = QComboBox()
        for doc in self.offers:
            choice.addItem(f"{doc['title']} · v{doc['offer_version']}", doc["id"])
        if self.offer:
            choice.setCurrentIndex(choice.findData(self.offer["id"]))
        layout.addRow("Согласованная версия", choice)
        read = QPushButton("Взять суммы из PDF…")
        layout.addRow(read)
        hint = QLabel("Денежные суммы указываются без НДС. Учитываются все выставленные счета этого объекта.")
        hint.setWordWrap(True)
        layout.addRow(hint)
        edits = {}
        for key, label in FIELDS:
            edits[key] = QLineEdit()
            edits[key].setPlaceholderText("Обязательно" if key == "total_net" else "Если известно")
            layout.addRow(label, edits[key])

        def load():
            saved = self.plans.get(choice.currentData(), {})
            for key, field in edits.items():
                field.setText(saved.get(key) or "")
            read.setEnabled(Path(self.offers[choice.currentIndex()]["relative_path"] or "").suffix.lower() == ".pdf")

        def read_pdf():
            from pypdf import PdfReader
            doc = self.offers[choice.currentIndex()]
            try:
                path = self.store.file_path(doc["relative_path"], doc["sha256"])
                with path.open("rb") as stream:
                    prices = pdf_prices("\n".join(page.extract_text() or "" for page in PdfReader(stream).pages))
            except Exception as error:
                QMessageBox.warning(dialog, "Чтение оферты", str(error))
                return
            if not prices:
                QMessageBox.information(dialog, "Оферта", "Однозначный итог с пометкой НДС не найден. Введите суммы по оригиналу.")
                return
            review = QDialog(dialog)
            review.setWindowTitle("Сверьте строки оригинала")
            form = QFormLayout(review)
            for _, _, line in prices.values():
                label = QLabel(line)
                label.setWordWrap(True)
                label.setTextFormat(Qt.TextFormat.PlainText)
                form.addRow(label)
            vat = QComboBox()
            vat.addItem("Выберите ставку для этих строк", None)
            for rate in (25, 12, 6, 0):
                vat.addItem(f"{rate} %", rate)
            gross = any(p[1] for p in prices.values())
            if gross:
                form.addRow("НДС, включённый в цену", vat)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
            ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
            ok.setText("Подставить без НДС")
            ok.setEnabled(not gross)
            vat.currentIndexChanged.connect(lambda: ok.setEnabled(vat.currentData() is not None))
            buttons.accepted.connect(review.accept)
            buttons.rejected.connect(review.reject)
            form.addRow(buttons)
            if review.exec() == QDialog.DialogCode.Accepted:
                for key, (amount, includes_vat, _) in prices.items():
                    if includes_vat:
                        amount = (amount * 100 / (100 + vat.currentData())).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                    edits[key].setText(str(amount))

        def save():
            try:
                self.store.save_offer_plan(self.key, choice.currentData(), *(edits[key].text() for key, _ in FIELDS))
            except (ValueError, RuntimeError, OSError, sqlite3.Error) as error:
                QMessageBox.warning(dialog, "Условия оферты", str(error))
                return
            dialog.accept()

        choice.currentIndexChanged.connect(load)
        read.clicked.connect(read_pdf)
        load()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(save)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        dialog.resize(540, dialog.sizeHint().height())
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.changed.emit()
