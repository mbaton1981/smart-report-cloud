from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from PyQt6.QtCore import QDate, Qt, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from company_debts import add_entry, balance, import_mail, ledger
from document_preview import DocumentGalleryDialog


KINDS = {"cost": "Расход по сверке", "cover": "Компенсация по сверке",
         "charge": "Увеличение долга", "paid": "Погашение", "document": "Документ"}
STATES = {"pending": "На проверке", "posted": "Учтено", "void": "Отменено"}


def money(cents):
    return f"{cents / 100:,.2f}".replace(",", " ").replace(".", ",") + " SEK"


def amount_box(cents=0):
    box = QDoubleSpinBox()
    box.setRange(0, 999999999.99)
    box.setDecimals(2)
    box.setValue(cents / 100)
    box.setSuffix(" SEK")
    return box


def editor(parent, title):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    form = QFormLayout(dialog)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    return dialog, form, buttons


class DebtsPage(QWidget):
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.case = None
        self.job = None
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.names = QComboBox()
        header.addWidget(QLabel("Должник фирмы"))
        header.addWidget(self.names, 1)
        new = QPushButton("Новая карточка…")
        header.addWidget(new)
        layout.addLayout(header)
        self.total = QLabel()
        self.total.setObjectName("balanceTotal")
        self.notes = QLabel()
        self.notes.setWordWrap(True)
        self.notes.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.total)
        layout.addWidget(self.notes)
        controls = QHBoxLayout()
        self.add = QPushButton("Добавить операцию или PDF…")
        self.mail = QPushButton("Проверить папку в почте")
        self.filter = QCheckBox("Только на проверке")
        for w in (self.add, self.mail, self.filter):
            controls.addWidget(w)
        controls.addStretch()
        layout.addLayout(controls)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Дата", "Операция", "Сумма", "Состояние", "Основание"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table)
        actions = QHBoxLayout()
        self.open = QPushButton("Открыть PDF")
        self.confirm = QPushButton("Проверить и учесть…")
        self.void = QPushButton("Отменить запись…")
        for w in (self.open, self.confirm, self.void):
            actions.addWidget(w)
        actions.addStretch()
        layout.addLayout(actions)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        new.clicked.connect(lambda: self.run(self.new_case))
        self.names.currentIndexChanged.connect(lambda: self.run(self.refresh))
        self.filter.toggled.connect(lambda: self.run(self.refresh))
        self.add.clicked.connect(lambda: self.run(self.new_entry))
        self.confirm.clicked.connect(lambda: self.run(self.confirm_entry))
        self.void.clicked.connect(lambda: self.run(self.void_entry))
        self.open.clicked.connect(lambda: self.run(self.open_pdf))
        self.table.itemSelectionChanged.connect(self.buttons)
        self.mail.clicked.connect(self.check_mail)
        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.mail_result)

    def run(self, action):
        try:
            action()
        except (ValueError, sqlite3.Error, OSError, RuntimeError) as error:
            QMessageBox.warning(self, "Нам должны", str(error))

    def showEvent(self, event):
        super().showEvent(event)
        self.run(self.load_cases)

    def load_cases(self, select=None):
        with ledger(self.path) as db:
            rows = db.execute("SELECT id,name FROM cases ORDER BY id").fetchall()
        previous = select or self.names.currentData()
        self.names.blockSignals(True)
        self.names.clear()
        for row in rows:
            self.names.addItem(row["name"], row["id"])
        self.names.setCurrentIndex(max(0, self.names.findData(previous)))
        self.names.blockSignals(False)
        self.refresh()

    def refresh(self):
        self.table.setRowCount(0)
        case_id = self.names.currentData()
        self.add.setEnabled(case_id is not None)
        self.mail.hide()
        self.case = None
        self.buttons()
        if case_id is None:
            self.total.setText("Пока нет карточек долгов")
            self.notes.clear()
            return
        with ledger(self.path) as db:
            self.case = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
            total, cost, cover = balance(db, case_id)
            rows = db.execute("""SELECT id,day,kind,amount,status,memo,pdf IS NOT NULL AS attached
                FROM movements WHERE case_id=? ORDER BY day DESC,id DESC""", (case_id,)).fetchall()
        self.total.setText(("Остаток долга   " if total >= 0 else "Переплата   ") + money(abs(total)))
        notes = ["Начальный долг   " + money(self.case["principal"]), self.case["terms"]]
        if self.case["due"]:
            due = QDate.fromString(self.case["due"], "yyyy-MM-dd")
            overdue = due.daysTo(QDate.currentDate())
            notes.append(f"Срок возврата: {due.toString('dd.MM.yyyy')}" +
                         (f" · просрочено дней: {overdue}" if overdue > 0 and total > 0 else ""))
        if self.case["pooled"]:
            notes.append(f"Подтверждённые расходы: {money(cost)}   ·   Покрытие: {money(cover)}"
                         f"   ·   В долг включено: {money(max(cost - cover, 0))}")
            drafts = [r for r in rows if r["kind"] == "cost" and r["status"] == "pending"]
            if drafts:
                potential = max(cost + sum(r["amount"] or 0 for r in drafts) - cover, 0)
                notes.append(f"Расходов на проверке: {len(drafts)}. Превышение после их подтверждения: "
                             + (money(potential) if all(r["amount"] is not None for r in drafts) else "уточните суммы"))
        self.notes.setText("\n".join(filter(None, notes)))
        self.mail.setVisible(bool(self.case["folder"]))
        self.mail.setEnabled(self.job is None)
        for row in rows:
            if self.filter.isChecked() and row["status"] != "pending":
                continue
            n = self.table.rowCount()
            self.table.insertRow(n)
            values = [row["day"], KINDS[row["kind"]], "—" if row["kind"] == "document" else
                      (money(row["amount"]) if row["amount"] is not None else "Уточнить"),
                      STATES[row["status"]], row["memo"]]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, dict(row))
                self.table.setItem(n, col, item)
        for col in range(4):
            self.table.resizeColumnToContents(col)

    def selection(self):
        item = self.table.item(self.table.currentRow(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else {}

    def buttons(self):
        row = self.selection()
        self.open.setEnabled(bool(row.get("attached")))
        self.confirm.setEnabled(row.get("status") == "pending")
        self.void.setEnabled(bool(row) and row.get("status") != "void")

    def new_case(self):
        dlg, form, buttons = editor(self, "Новый долг перед фирмой")
        name, amount, terms = QLineEdit(), amount_box(), QLineEdit()
        has_due = QCheckBox("Указать срок возврата")
        due = QDateEdit(QDate.currentDate())
        due.setDisplayFormat("dd.MM.yyyy")
        due.setCalendarPopup(True)
        due.setEnabled(False)
        has_due.toggled.connect(due.setEnabled)
        pool = QCheckBox("Включать в долг только превышение расходов над компенсацией")
        for label, field in (("Должник",name),("Начальный долг",amount),("Условия",terms)):
            form.addRow(label, field)
        form.addRow(pool)
        form.addRow(has_due,due)
        form.addRow(buttons)
        if dlg.exec() and name.text().strip():
            with ledger(self.path) as db:
                case_id = db.execute("INSERT INTO cases(name,principal,terms,pooled,due) VALUES(?,?,?,?,?)",
                                     (name.text().strip(),round(amount.value()*100),terms.text(),int(pool.isChecked()),
                                      due.date().toString("yyyy-MM-dd") if has_due.isChecked() else None)).lastrowid
            self.load_cases(case_id)

    def new_entry(self):
        dlg, form, buttons = editor(self, "Добавить запись · " + self.names.currentText())
        kind, day, value, memo = QComboBox(), QDateEdit(QDate.currentDate()), amount_box(), QLineEdit()
        day.setCalendarPopup(True)
        day.setDisplayFormat("yyyy-MM-dd")
        for key, label in KINDS.items():
            if self.case["pooled"] or key not in ("cost","cover"):
                kind.addItem(label, key)
        file_button = QPushButton("Прикрепить PDF…")
        def choose():
            filename = QFileDialog.getOpenFileName(dlg, "Документ", "", "PDF (*.pdf)")[0]
            if filename:
                file_button.setProperty("path", filename)
                file_button.setText(Path(filename).name)
        file_button.clicked.connect(choose)
        kind.currentIndexChanged.connect(lambda: value.setEnabled(kind.currentData() != "document"))
        for label, field in (("Операция",kind),("Дата",day),("Сумма",value),("Основание",memo),("Документ",file_button)):
            form.addRow(label, field)
        form.addRow(buttons)
        if not dlg.exec():
            return
        source = file_button.property("path")
        if source and Path(source).stat().st_size > 30 * 1024**2:
            raise ValueError("Максимальный размер PDF — 30 МБ.")
        if kind.currentData() == "document" and not source:
            raise ValueError("Прикрепите PDF.")
        with ledger(self.path) as db:
            inserted = add_entry(db,self.case["id"],day.date().toString("yyyy-MM-dd"),kind.currentData(),
                                 0 if kind.currentData()=="document" else round(value.value()*100),
                                 memo.text().strip() or (Path(source).name if source else ""),
                                 "pending" if kind.currentData()=="cost" else "posted",
                                 Path(source).name if source else "", Path(source).read_bytes() if source else None)
        self.status.setText("Запись добавлена." if inserted else "Этот документ уже есть в карточке.")
        self.refresh()

    def confirm_entry(self):
        row = self.selection()
        dlg, form, buttons = editor(self,"Подтвердить оплаченный расход")
        amount = amount_box(row["amount"] or 0)
        form.addRow(QLabel(row["memo"]))
        form.addRow("Оплачено за должника",amount)
        form.addRow(buttons)
        if dlg.exec():
            cents = round(amount.value()*100)
            if not cents:
                raise ValueError("Введите оплаченную сумму.")
            with ledger(self.path) as db:
                db.execute("UPDATE movements SET amount=?,status='posted' WHERE id=? AND status='pending'",
                           (cents,row["id"]))
            self.refresh()

    def void_entry(self):
        row = self.selection()
        if QMessageBox.question(self,"Отменить запись",row["memo"]+"\nИсключить эту запись из расчёта?") == QMessageBox.StandardButton.Yes:
            with ledger(self.path) as db:
                db.execute("UPDATE movements SET status='void' WHERE id=?", (row["id"],))
            self.refresh()

    def open_pdf(self):
        with ledger(self.path) as db:
            row = db.execute("SELECT pdf,filename FROM movements WHERE id=?", (self.selection()["id"],)).fetchone()
        with TemporaryDirectory() as folder:
            file = Path(folder)/"document.pdf"
            file.write_bytes(row["pdf"])
            dlg = DocumentGalleryDialog([file],row["filename"],self)
            dlg.exec()

    def check_mail(self):
        if self.job is not None:
            return
        self.mail.setEnabled(False)
        self.status.setText("Проверяем папку " + self.case["folder"] + "…")
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.job = self.executor.submit(import_mail,self.path,self.case["id"])
        self.timer.start()

    def mail_result(self):
        if self.job.done():
            self.timer.stop()
            try:
                self.status.setText(f"Новых документов на проверке: {self.job.result()}.")
            except Exception as error:
                self.status.setText("Проверка почты прервана. " + str(error))
            finally:
                self.executor.shutdown(wait=False)
                self.job = None
            self.run(self.refresh)
