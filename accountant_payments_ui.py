import sqlite3

from PyQt6.QtCore import QDate, QLocale, QSignalBlocker, Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QDateEdit, QDialogButtonBox, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from company_debts import ledger, new_record_id
from company_debts_ui import DebtMetric, amount_box, editor, money


class AccountantPaymentsPage(QWidget):
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.payments = []
        layout = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        toolbar.addWidget(QLabel("Период"))
        self.period = QComboBox()
        toolbar.addWidget(self.period)
        toolbar.addStretch()
        add = QPushButton("Записать выплату…")
        toolbar.addWidget(add)
        layout.addLayout(toolbar)

        cards = QHBoxLayout()
        self.total = DebtMetric("Выплачено за период", "#254c39", "#d5f5e3", 24)
        self.count = DebtMetric("Количество выплат", "#2a313d", "#e2e8f0", 20)
        self.latest = DebtMetric("Последняя выплата за период", "#24445f", "#dbeafe", 20)
        for card in (self.total, self.count, self.latest):
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Дата выплаты", "Сумма", "Примечание"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table)
        self.edit = QPushButton("Исправить выплату…")
        self.edit.setEnabled(False)
        layout.addWidget(self.edit, alignment=Qt.AlignmentFlag.AlignLeft)
        self.period.currentIndexChanged.connect(self.render)
        self.table.itemSelectionChanged.connect(
            lambda: self.edit.setEnabled(bool(self.table.selectedItems())))
        add.clicked.connect(lambda: self.payment_dialog())
        self.edit.clicked.connect(lambda: self.payment_dialog(self.table.item(self.table.currentRow(), 0)
                                                              .data(Qt.ItemDataRole.UserRole)))

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def refresh(self, month=None):
        try:
            with ledger(self.path) as db:
                self.payments = [dict(row) for row in db.execute(
                    "SELECT id,day,amount,memo FROM accountant_payments ORDER BY day DESC,id DESC")]
        except sqlite3.Error as error:
            QMessageBox.warning(self, "Бухгалтер", str(error))
            return
        current = QDate.currentDate().toString("yyyy-MM")
        if month is None:
            month = self.period.currentData() if self.period.count() else current
        months = {row["day"][:7] for row in self.payments} | {current}
        locale = QLocale(QLocale.Language.Russian)
        with QSignalBlocker(self.period):
            self.period.clear()
            self.period.addItem("За всё время", "")
            for key in sorted(months, reverse=True):
                day = QDate.fromString(key + "-01", "yyyy-MM-dd")
                self.period.addItem(f"{locale.standaloneMonthName(day.month()).capitalize()} {day.year()}", key)
            self.period.setCurrentIndex(max(0, self.period.findData(month)))
        self.render()

    def render(self):
        month = self.period.currentData()
        rows = [row for row in self.payments if not month or row["day"].startswith(month)]
        self.total.value.setText(money(sum(row["amount"] for row in rows)))
        self.count.value.setText(str(len(rows)))
        self.latest.value.setText(self.display_date(rows[0]["day"]) if rows else "—")
        self.table.clearSelection()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            day = QTableWidgetItem(self.display_date(row["day"]))
            day.setData(Qt.ItemDataRole.UserRole, row)
            self.table.setItem(index, 0, day)
            self.table.setItem(index, 1, QTableWidgetItem(money(row["amount"])))
            self.table.setItem(index, 2, QTableWidgetItem(row["memo"]))
        for col in (0, 1):
            self.table.resizeColumnToContents(col)

    @staticmethod
    def display_date(day):
        return QDate.fromString(day, "yyyy-MM-dd").toString("dd.MM.yyyy")

    def payment_dialog(self, row=None):
        dlg, form, buttons = editor(self, "Исправить выплату" if row else "Записать выплату бухгалтеру")
        day = QDateEdit(QDate.fromString(row["day"], "yyyy-MM-dd") if row else QDate.currentDate())
        day.setDisplayFormat("dd.MM.yyyy")
        day.setCalendarPopup(True)
        amount = amount_box(row["amount"] if row else 0)
        memo = QLineEdit(row["memo"] if row else "")
        form.addRow("Дата выплаты", day)
        form.addRow("Выплачено", amount)
        form.addRow("Примечание", memo)
        form.addRow(buttons)
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setEnabled(amount.value() > 0)
        amount.valueChanged.connect(lambda value: save.setEnabled(value > 0))
        if not dlg.exec():
            return
        date_text = day.date().toString("yyyy-MM-dd")
        values = (date_text, round(amount.value() * 100), memo.text().strip())
        try:
            with ledger(self.path) as db:
                if row is None:
                    db.execute("INSERT INTO accountant_payments(id,day,amount,memo) VALUES(?,?,?,?)", (new_record_id(db), *values))
                else:
                    result = db.execute("""UPDATE accountant_payments SET day=?,amount=?,memo=?
                        WHERE id=? AND day=? AND amount=? AND memo=?""",
                        (*values, row["id"], row["day"], row["amount"], row["memo"]))
                    if not result.rowcount:
                        raise ValueError("Запись изменилась. Откройте её заново.")
        except (sqlite3.Error, ValueError) as error:
            QMessageBox.warning(self, "Бухгалтер", str(error))
            self.refresh()
            return
        self.refresh(date_text[:7] if self.period.currentData() else "")
