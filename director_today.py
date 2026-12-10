"""Read-only director's overview of active projects, submitted documents and hours."""
from contextlib import closing
from datetime import timedelta
from time import monotonic

from PyQt6.QtCore import QDate, QSignalBlocker, QThreadPool, QTimer, Qt
from PyQt6.QtWidgets import (QAbstractItemView, QHBoxLayout, QHeaderView, QLabel,
                             QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem,
                             QVBoxLayout, QWidget)
from requests import RequestException

from accountant_report import money, summarize_accountant
from assistant_attention import document_issues, hours_weekly_overview
from customer_billing import prepare_next_invoice
from desktop_theme import SectionHeading
from expense_documents import parse_decimal
from next_customer_invoice import accountant_payroll, zero_markup_categories
from payroll_management import swedish_workday_norm


def project_summary(report, entries, warnings, state):
    percent = state["material_terms"]["percent"]
    selected = [entry for entry in entries if entry["member"]["kind"] == "shift" or
                (entry["currency"] != "UNKNOWN" and parse_decimal(entry["allocation"].get("gross_amount")) is not None)]
    result = summarize_accountant(report, selected, material_percent=percent)
    checks = list(warnings)
    if entries and not state["batches"]:
        checks.append("Первый пакет · сверить с ранее выставленными счетами")
    if entries and result["total"] is None:
        checks.append("Уточнить стоимость или валюту в пакете")
    for category in zero_markup_categories(selected, percent, 0):
        checks.append(f"{category} · проверить наценку 0%")
    details = []
    if selected:
        details.append(f"{result['hours']:g} ч · расходов: {len(result['expenses'])}")
        if result["total"] is not None and len(selected) == len(entries):
            details.append(f"{money(result['total'])} без НДС")
    return " · ".join(details), list(dict.fromkeys(checks))


def load_today(host, desktop):
    today = desktop.stockholm_today()
    cutoff = today.isoformat()
    previous = today - timedelta(days=1)
    while not swedish_workday_norm(previous.isoformat(), previous.isoformat()):
        previous -= timedelta(days=1)
    day = previous.isoformat()
    ready, attention = [], []
    with closing(desktop.get_db_connection()) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        projects = [dict(row) for row in conn.execute(
            "SELECT id, server_id, sync_id, company, name, markning FROM objects "
            "WHERE is_active=1 AND COALESCE(service_type,'')='' AND COALESCE(service_builtin,0)=0 ORDER BY company,name")]
        employees = [dict(row) for row in conn.execute("SELECT name,is_active FROM employees")]
        shifts = [dict(row) for row in conn.execute(
            "SELECT employee,date,entry_type,hours FROM shifts WHERE date=?", (day,))]
    hours = hours_weekly_overview(employees, shifts, (day, day), today=today)
    for profile in hours["active"]:
        if previous not in profile["days"]:
            attention.append((profile["name"], f"{previous:%d.%m} · в журнале нет записи за день",
                              ("hours", (profile["name"], day))))
    capabilities = desktop.request_expense_api("GET", "/api/expense-documents/capabilities")
    if "customer_invoice_batches_v1" not in capabilities.get("features", []):
        raise ValueError("Сервер не предоставил историю выставленных позиций.")
    documents = desktop.fetch_all_expense_documents()
    review, unallocated = document_issues(documents, host._expense_register_status_key,
                                          host._expense_register_is_unallocated,
                                          host._expense_register_unallocated_amount)
    reasons = {}
    for item in review + unallocated:
        reasons.setdefault(item["id"], []).append(item["reason"])
    for doc in documents:
        if doc["id"] in reasons:
            reason = reasons[doc["id"]]
            if doc.get("currency_code") == "UNKNOWN":
                reason.append("валюта неизвестна")
            label = doc.get("supplier_name") or "Входящий документ"
            number = doc.get("invoice_number") or doc["id"]
            attention.append((f"{label} № {number}", " · ".join(dict.fromkeys(reason)), ("document", doc)))
    for obj in projects:
        title = " · ".join(filter(None, (obj["markning"], obj["name"], obj["company"])))
        action = ("invoice", obj)
        if obj["server_id"] is None:
            attention.append((title, "Объект ожидает синхронизации", None))
            continue
        try:
            state = desktop.request_expense_api("GET", "/api/customer-invoices",
                                                params={"object_id": obj["server_id"]})
            report = host.collect_invoice_report(selection=dict(
                company=obj["company"], object_id=obj["id"], sync_id=obj["sync_id"],
                date_from="1900-01-01", date_to=cutoff), journal_only=True)
            entries, warnings = prepare_next_invoice(report["journal_rows"], documents, obj["server_id"],
                                                      cutoff, state["members"], accountant=True)
            if not entries and not warnings:
                continue
            report["accountant_payroll"] = accountant_payroll(desktop, report, entries)
            details, checks = project_summary(report, entries, warnings, state)
        except RequestException:
            raise
        except (ValueError, KeyError, TypeError, RuntimeError) as error:
            attention.append((title, f"Расчёт недоступен · {error}", action))
            continue
        if checks:
            attention.append((title, " · ".join(filter(None, [details, *checks])), action))
        else:
            ready.append((title, details, action))
    return ready, attention


class DirectorToday(QWidget):
    def __init__(self, host, desktop):
        super().__init__()
        self.host = host
        self.desktop = desktop
        self.task = None
        self.last_read = None
        self.pending_refresh = False
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        title = QLabel("Сегодня")
        font = title.font()
        font.setPointSize(font.pointSize() + 6)
        font.setBold(True)
        title.setFont(font)
        top.addWidget(title)
        top.addStretch()
        self.refresh_button = QPushButton("Обновить")
        self.refresh_button.clicked.connect(self.refresh)
        top.addWidget(self.refresh_button)
        layout.addLayout(top)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.sections = []
        for caption, section in (("Можно выставить", "balance"), ("Нужно проверить", "expenses")):
            banner = SectionHeading(section, caption)
            layout.addWidget(banner)
            heading = banner.findChild(QLabel, "smartreportSectionTitle")
            table = QTreeWidget()
            table.setRootIsDecorated(False)
            table.setHeaderLabels(["Объект или запись", "Подробности"])
            table.setWordWrap(True)
            table.setAlternatingRowColors(True)
            table.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
            table.setColumnWidth(0, 330)
            table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            table.itemActivated.connect(self.open_row)
            layout.addWidget(table, 1)
            open_button = QPushButton("Открыть")
            open_button.setEnabled(False)
            open_button.clicked.connect(lambda _, t=table: self.open_row(t.currentItem()))
            table.itemSelectionChanged.connect(lambda t=table, b=open_button: b.setEnabled(
                bool(t.currentItem() and t.currentItem().data(0, Qt.ItemDataRole.UserRole))))
            layout.addWidget(open_button, alignment=Qt.AlignmentFlag.AlignRight)
            self.sections.append((caption, heading, table))

    def showEvent(self, event):
        super().showEvent(event)
        if self.last_read is None or monotonic() - self.last_read > 120:
            QTimer.singleShot(0, self.refresh)

    def invalidate(self):
        self.last_read = None
        if self.task:
            self.pending_refresh = True
        elif self.isVisible():
            self.refresh()

    def refresh(self):
        if self.task or not self.isVisible():
            return
        self.refresh_button.setEnabled(False)
        self.status.setText("Проверяем активные объекты, реестр расходов и журнал часов…")
        for caption, heading, table in self.sections:
            heading.setText(caption)
            table.clear()
        self.task = self.desktop.ObjectOverviewTask(0, lambda: load_today(self.host, self.desktop))
        self.task.signals.completed.connect(self.received)
        QThreadPool.globalInstance().start(self.task)

    def received(self, _serial, result, error):
        self.task = None
        self.refresh_button.setEnabled(True)
        if self.pending_refresh:
            self.pending_refresh = False
            self.last_read = None
            if self.isVisible():
                self.refresh()
            return
        if error:
            self.status.setText(f"Сводка недоступна · {error}")
            self.last_read = None
            return
        self.last_read = monotonic()
        self.status.setText("Пакеты за весь период по сегодня · серверные расходы и часы этого компьютера")
        for (caption, heading, table), rows in zip(self.sections, result):
            heading.setText(f"{caption} · {len(rows)}")
            for label, detail, action in rows:
                item = QTreeWidgetItem(table, [label, detail])
                item.setToolTip(1, detail)
                item.setData(0, Qt.ItemDataRole.UserRole, action)
            if not rows:
                QTreeWidgetItem(table, ["Нет позиций", ""])

    def open_row(self, item, _column=0):
        action = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if not action:
            return
        kind, data = action
        host = self.host
        if kind == "document":
            host._reveal_analytics_expense(data)
            self.invalidate()
        elif kind == "invoice":
            host.tabs.setCurrentIndex(4)
            host.inv_comp_cb.setCurrentText(data["company"])
            host.load_invoice_objects(data["company"])
            index = host.inv_obj_cb.findData(data["id"])
            if index < 0 or host.inv_obj_cb.itemData(index, Qt.ItemDataRole.UserRole + 1) != data["sync_id"]:
                QMessageBox.information(host, "Сегодня", "Объект изменился. Обновите сводку.")
                return
            host.inv_obj_cb.setCurrentIndex(index)
            host.open_next_customer_invoice()
            self.invalidate()
        elif kind == "hours":
            employee, day = data
            host.tabs.setCurrentIndex(0)
            index = host.filter_emp.findText(employee)
            if index < 0:
                QMessageBox.information(host, "Сегодня", "Сотрудник отсутствует в журнале.")
                return
            blockers = [QSignalBlocker(w) for w in (host.filter_comp, host.filter_obj, host.filter_emp,
                        host.filter_status, host.filter_date_from, host.filter_date_to)]
            host.filter_comp.setCurrentIndex(0)
            with closing(self.desktop.get_db_connection()) as conn:
                host._refresh_shift_object_filter(conn.cursor())
            host.filter_obj.setCurrentIndex(0)
            host.filter_status.setCurrentIndex(0)
            host.filter_emp.setCurrentIndex(index)
            date = QDate.fromString(day, "yyyy-MM-dd")
            host.filter_date_from.setDate(date)
            host.filter_date_to.setDate(date)
            del blockers
            host.apply_shifts_filters()
            self.invalidate()
