"""Desktop workflow for the next customer invoice and its immutable membership."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import logging
import re
from time import monotonic
import uuid
import tempfile

from PyQt6.QtCore import QEventLoop, QThreadPool, Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QProgressDialog, QInputDialog,
)

from customer_billing import prepare_next_invoice, priced_expense_member
from desktop_ui import ReviewGrid
from report_attachment_ui import attachment_selector, confirm_originals
import desktop_theme
from expense_documents import parse_decimal
from expense_categories import (
    CATEGORY_MATERIALS, CATEGORY_EQUIPMENT_RENTAL, CATEGORY_SUBCONTRACTOR_WORK,
    CATEGORY_SUBCONTRACTOR_MIXED, CATEGORY_OTHER, CATEGORY_UNCLASSIFIED, confirmed_expense_category,
)
from object_package_report import collect_object_expenses, expense_document_key, _recover_report_share_tax
from accountant_report import TIME_LABELS, accountant_pdf_filename, line_details, summarize_accountant, write_accountant_report
import payroll_auto
import payroll_history
import payroll_ui


WORK_CATEGORY = "Наши часы и поездки"
CATEGORY_ORDER = (
    CATEGORY_MATERIALS, CATEGORY_EQUIPMENT_RENTAL, CATEGORY_SUBCONTRACTOR_WORK,
    CATEGORY_SUBCONTRACTOR_MIXED, CATEGORY_OTHER, CATEGORY_UNCLASSIFIED, WORK_CATEGORY,
)


def zero_markup_categories(selection, material_percent, subcontract_percent):
    categories = {
        confirmed_expense_category(entry["allocation"].get("expense_category"),
                                   entry["allocation"].get("expense_category_source"))[0]
        for entry in selection if entry["member"]["kind"] == "expense"
    }
    return [category for category, percent in ((CATEGORY_MATERIALS, material_percent),
            (CATEGORY_SUBCONTRACTOR_WORK, subcontract_percent)) if category in categories and percent == 0]


def accountant_originals(download, documents, folder, progress):
    if not documents or download is None:
        return {}, {}
    if len(documents) == 1:
        return download(documents, folder, progress)
    paths, errors = {}, {}
    # Each document has a unique key in the selection and its own output filenames.
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(download, [doc], folder, lambda _message: None) for doc in documents]
        for done, job in enumerate(as_completed(jobs), 1):
            doc_paths, doc_errors = job.result()
            paths.update(doc_paths)
            errors.update(doc_errors)
            progress(f"Получены оригиналы: {done}/{len(documents)}…")
    return paths, errors


def accountant_payroll(desktop, report, entries):
    selected = defaultdict(list)
    for entry in entries:
        if entry["member"]["kind"] == "shift":
            selected[entry["row"]["employee"]].append(entry["row"])
    if not selected:
        return {}
    settings = payroll_ui.read_auto_settings(desktop)
    conn = desktop.get_db_connection()
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        _, zones, _ = payroll_history.state(payroll_history.events(conn.cursor()))
        classified = {}
        for employee, rows in selected.items():
            start = min(row["date"] for row in rows)
            end = (date.fromisoformat(max(row["date"] for row in rows)) + timedelta(days=1)).isoformat()
            sources = {row["sync_id"]: (row, saved) for row, saved in
                       payroll_history.source_rows(conn.cursor(), "shifts", employee, start, end)}
            for row in rows:
                saved = report.get("journal_segments", {}).get(row["sync_id"], [])
                sources[row["sync_id"]] = (row, [{"segment_date": row["date"], **part} for part in saved])
            result = payroll_auto.classify(list(sources.values()), employee, zones,
                                           desktop.swedish_public_holidays, settings)
            classified.update((row["sync_id"], result[row["sync_id"]]) for row in rows)
        return classified
    finally:
        conn.close()


def edit_accountant_rates(parent, rates, use_saved_terms, report, selection, include_trips):
    dialog = QDialog(parent)
    dialog.setWindowTitle("Тарифы для этого пакета")
    layout = QVBoxLayout(dialog)
    note = QLabel("Автоматически — по клиентской ставке смены и стандартной надбавке. "
                  "Выберите полную цену в SEK или надбавку к базе в %. "
                  "Например, при базе 425 SEK/ч надбавка 100% даёт 850 SEK/ч. Изменения действуют в этом пакете.")
    note.setWordWrap(True)
    layout.addWidget(note)
    saved = QCheckBox("Применять сохранённые особые условия клиента")
    saved.setChecked(use_saved_terms)
    saved.setToolTip("При ручном изменении часовой ставки отметка снимается для всего пакета. Fast pris сохраняется.")
    layout.addWidget(saved)
    grid = QGridLayout()
    layout.addLayout(grid)
    for column, title in enumerate(("Вид работ", "Как считать", "Значение", "Цена выбранных строк, SEK")):
        grid.addWidget(QLabel(title), 0, column)
    fields = {}
    for key, label in [*TIME_LABELS.items(), ("trip", "Поездка")]:
        if key == "unknown":
            continue
        mode = QComboBox()
        mode.addItem("Автоматически", "auto")
        unit = "SEK/поездка" if key == "trip" else "SEK/ч"
        mode.addItem("Полная цена · " + unit, "price")
        if payroll_auto.PREMIUM.get(key):
            mode.addItem("Надбавка · %", "percent")
            label += f" (авто +{payroll_auto.PREMIUM[key]:.0%})"
        edit = QLineEdit()
        edit.setMaximumWidth(110)
        effective = QLabel()
        row = len(fields) + 1
        for column, widget in enumerate((QLabel(label), mode, edit, effective)):
            grid.addWidget(widget, row, column)
        rate_key = key + "_percent" if key + "_percent" in rates else key
        if rate_key in rates:
            mode.setCurrentIndex(mode.findData("percent" if rate_key != key else "price"))
            edit.setText(str(rates[rate_key]))
        fields[key] = (mode, edit, effective)
    status = QLabel()
    status.setWordWrap(True)
    layout.addWidget(status)
    actions = QHBoxLayout()
    apply = QPushButton("Применить")
    close = QPushButton("Отмена")
    actions.addWidget(apply)
    actions.addWidget(close)
    layout.addLayout(actions)
    shifts = [entry for entry in selection if entry["member"]["kind"] == "shift"]
    result = {}

    def refresh():
        result.clear()
        for key, (mode, edit, _) in fields.items():
            choice = mode.currentData()
            if choice == "auto":
                continue
            text = edit.text().strip().replace(",", ".")
            if choice == "percent":
                text = text.removesuffix("%").strip()
            if not re.fullmatch(r"[+]?[0-9]{1,6}(?:\.[0-9]{1,2})?", text) or Decimal(text) > 100000:
                status.setText(f"{TIME_LABELS.get(key, 'Поездка')} — введите число от 0 до 100 000, до двух знаков после запятой.")
                for _, _, effective in fields.values():
                    effective.setText("—")
                    effective.setToolTip("")
                apply.setEnabled(False)
                return
            result[key + "_percent" if choice == "percent" else key] = Decimal(text)
        summary = summarize_accountant(report, shifts, rates=result, use_saved_terms=saved.isChecked(),
                                       include_trips=include_trips)
        by_label = defaultdict(set)
        for label, _, _, rate, _ in summary["lines"]:
            by_label[label].add(rate)
        for key, (_, _, effective) in fields.items():
            values = by_label["Resor" if key == "trip" else TIME_LABELS[key]]
            parts = [f"{value:.2f}".replace(".", ",") for value in sorted(v for v in values if v is not None)]
            if None in values:
                parts.append("уточнить цену")
            display = parts if len(parts) <= 2 else [*parts[:2], "…"]
            effective.setText(" / ".join(display) or "—")
            effective.setToolTip(" / ".join(parts))
        if summary["stored_terms"]:
            status.setText("В пакете есть особые условия или Fast pris. Полный состав строк виден в PDF.")
        elif not saved.isChecked():
            status.setText("Сохранённые особые условия отключены для всего пакета.")
        else:
            status.setText("Прочерк означает, что такой строки в выбранном составе нет.")
        apply.setEnabled(True)

    def changed_mode(key):
        mode, edit, _ = fields[key]
        edit.clear()
        manual = mode.currentData() != "auto"
        edit.setEnabled(manual)
        if manual:
            if key != "trip":
                saved.setChecked(False)
            edit.setFocus()
        refresh()

    for key, (mode, edit, _) in fields.items():
        edit.setEnabled(mode.currentData() != "auto")
        mode.currentIndexChanged.connect(lambda _, key=key: changed_mode(key))
        if key != "trip":
            edit.textEdited.connect(lambda _: saved.setChecked(False))
        edit.textChanged.connect(refresh)
    saved.toggled.connect(refresh)
    refresh()
    apply.clicked.connect(dialog.accept)
    close.clicked.connect(dialog.reject)
    return (result, saved.isChecked()) if dialog.exec() == QDialog.DialogCode.Accepted else None


def edit_material_terms(parent, obj, api):
    try:
        if obj.get("server_id") is None:
            raise ValueError("Сначала синхронизируйте объект с сервером.")
        state = api("GET", "/api/customer-invoices", params={"object_id": obj["server_id"]})
        terms = state.get("material_terms")
        if terms is None or not state.get("custom_invoice_markup"):
            raise ValueError("Для выбора ставки наценки требуется обновление сервера.")
        percent, accepted = QInputDialog.getInt(
            parent, "Наценка на материалы",
            f"{obj.get('markning') or ''} {obj['name']}\n"
            "Наценка на материалы без НДС для следующих счетов, % (0 — без наценки)",
            terms["percent"], 0, 100,
        )
        if not accepted:
            return None
        updated = api("PUT", "/api/customer-invoices", json={
            "object_id": obj["server_id"], "percent": percent, "revision": terms["revision"],
        })
        return updated["material_terms"]
    except Exception as error:
        QMessageBox.warning(parent, "Условия объекта", str(error))
        return None


def open_next_invoice(host):
    import app as desktop

    object_id = host.inv_obj_cb.currentData()
    if object_id is None:
        QMessageBox.information(host, "Следующий счёт", "Выберите объект.")
        return
    connection = desktop.get_db_connection()
    try:
        row = connection.execute("SELECT * FROM objects WHERE id=?", (object_id,)).fetchone()
        if row is None:
            raise ValueError("Объект исчез из справочника.")
        obj = dict(row)
    finally:
        connection.close()
    tab_cutoff = host.inv_date_to.date().toString("yyyy-MM-dd")
    today = desktop.stockholm_today().isoformat()
    month_start, month_end = desktop.stockholm_month_bounds()
    previous_start, previous_end = desktop.stockholm_month_bounds(-1)
    periods = [
        ("За весь проект", None, today),
        ("Этот месяц", month_start, month_end),
        ("Прошлый месяц", previous_start, previous_end),
        ("По дату отчёта", None, tab_cutoff),
    ]
    latest = max(end for _, _, end in periods)

    def fetch():
        started = monotonic()
        report = host.collect_invoice_report(selection={
            "company": obj["company"], "object_id": obj["id"], "sync_id": obj["sync_id"],
            "date_from": "1900-01-01", "date_to": latest,
        }, journal_only=True)
        journal_read = monotonic()
        capabilities = desktop.request_expense_api("GET", "/api/expense-documents/capabilities")
        supported = "accountant_invoice_batches_v1" in capabilities.get("features", [])
        if obj.get("server_id") is None:
            raise ValueError("Сначала синхронизируйте объект с сервером.")
        state = (desktop.request_expense_api("GET", "/api/customer-invoices", params={"object_id": obj["server_id"]})
                 if "customer_invoice_batches_v1" in capabilities.get("features", []) else {"members": {}, "batches": []})
        documents = desktop.fetch_all_expense_documents(object_id=obj["server_id"])
        billed_documents = {m["document_id"] for m in state["members"].values() if m.get("kind") == "expense"}
        if billed_documents.difference(doc["id"] for doc in documents):
            # A previously billed allocation may have moved to another project.
            documents = desktop.fetch_all_expense_documents()
        registry_read = monotonic()
        entries, warnings = prepare_next_invoice(report["journal_rows"], documents, obj["server_id"], latest,
                                                 state["members"], accountant=True)
        report["accountant_payroll"] = accountant_payroll(desktop, report, entries)
        classified = monotonic()
        needed = {entry["document"]["id"]: entry["document"] for entry in entries
                  if entry["member"]["kind"] == "expense" and entry.get("net") is None}
        download = getattr(host, "_download_object_report_originals", None)
        if needed and download:
            recovered, _excluded = collect_object_expenses(list(needed.values()), obj["server_id"])
            with tempfile.TemporaryDirectory(prefix="smartreport-accountant-originals-") as directory:
                paths, errors = accountant_originals(download, list(needed.values()), directory, lambda _message: None)
                _recover_report_share_tax({"object": dict(obj, id=obj["server_id"]), "expenses": recovered}, paths, errors)
            by_part = {(doc["id"], index): allocation for doc in recovered
                       for index, allocation in zip(doc["object_allocation_indexes"], doc["object_allocations"])}
            for entry in entries:
                if entry["member"]["kind"] == "expense":
                    entry["display_allocation"] = by_part.get((entry["document"]["id"], entry["member"]["index"]), entry["allocation"])
        logging.info("Accountant preparation: journal %.2fs, server reads %.2fs, classification %.2fs, "
                     "original recovery %.2fs", journal_read-started, registry_read-journal_read,
                     classified-registry_read, monotonic()-classified)
        return report, entries, warnings, state, supported

    loop = QEventLoop()
    outcome = []
    task = desktop.ObjectOverviewTask(0, fetch)

    def ready(_request_id, result, error):
        outcome.append((result, error))
        loop.quit()

    task.signals.completed.connect(ready)
    progress = QProgressDialog("Готовим часы, поездки и расходы…", "", 0, 0, host)
    progress.setCancelButton(None)
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.show()
    QThreadPool.globalInstance().start(task)
    loop.exec()
    progress.close()
    result, error = outcome[0]
    if error:
        QMessageBox.warning(host, "Следующий счёт", error)
        return
    report, entries, warnings, state, supported = result
    groups = defaultdict(list)
    for entry in entries:
        if entry["member"]["kind"] == "shift":
            category = WORK_CATEGORY
        else:
            allocation = entry["allocation"]
            category, _ = confirmed_expense_category(
                allocation.get("expense_category"), allocation.get("expense_category_source"),
            )
        entry["category"] = category
        groups[category].append(entry)
    dialog = QDialog(host)
    dialog.setWindowTitle(f"Документы бухгалтеру к следующему счёту · {obj['name']}")
    dialog.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
    dialog.resize(1180, 760)
    layout = QVBoxLayout(dialog)
    period_bar = QHBoxLayout()
    period_buttons = QButtonGroup(dialog)
    for index, (label, start, end) in enumerate(periods):
        button = QPushButton(label)
        button.setCheckable(True)
        button.setToolTip(f"{start} — {end}" if start else f"Все невыставленные позиции по {end} включительно")
        desktop_theme.apply_style(button, "QPushButton:checked { background-color: #24445f; color: #dbeafe; }")
        period_buttons.addButton(button, index)
        period_bar.addWidget(button)
    period_buttons.button(0).setChecked(True)
    period_bar.addStretch()
    layout.addLayout(period_bar)
    note = QLabel()
    note.setObjectName("accountantInvoicePeriodNote")
    note.setWordWrap(True)
    layout.addWidget(note)
    if not supported:
        warnings.insert(0, "Пробный просмотр. Для сохранения состава требуется обновление сервера.")
    if not state["batches"]:
        warnings.insert(0, "Это первый состав. Сверьте расходы с прежними клиентскими счетами; история их выставления ещё не записана.")
    warnings_label = QLabel("\n".join(warnings))
    warnings_label.setWordWrap(True)
    layout.addWidget(warnings_label)
    if state["batches"]:
        history = QLabel("Сохранённые фактуры · " + " · ".join(
            f"№{item['invoice_number']} от {item['invoice_date']}" for item in state["batches"]
        ))
        history.setWordWrap(True)
        layout.addWidget(history)
    total_label = QLabel()
    total_label.setObjectName("nextInvoiceCategoryTotals")
    total_label.setWordWrap(True)
    font = total_label.font()
    font.setBold(True)
    total_label.setFont(font)
    layout.addWidget(total_label)
    options = QHBoxLayout()
    include_trips = QCheckBox("Включить поездки")
    include_trips.setChecked(True)
    include_journal = QCheckBox("Включить Dagbok")
    include_journal.setChecked(True)
    rate_button = QPushButton("Тарифы пакета…")
    rate_button.setToolTip("Клиентские ставки для PDF и выбор сохранённых особых условий.")
    terms = state.get("material_terms", {"percent": 0, "revision": 0})
    invoice_percent = terms["percent"]
    subcontract_percent = 0
    markup_button = QPushButton()
    markup_button.setEnabled(bool(state.get("custom_invoice_markup")))
    markup_button.setToolTip("Одна ставка на выбранные материалы этого счёта."
                             if state.get("custom_invoice_markup") else "Для выбора ставки обновите сервер.")
    subcontract_button = QPushButton()
    subcontract_button.setToolTip("Одна ставка на выбранные работы подрядчиков этого счёта.")
    for control in (include_trips, include_journal, rate_button, markup_button, subcontract_button):
        options.addWidget(control)
    jump = QPushButton("Перейти к разделу…")
    jump.setObjectName("accountantInvoiceGroupNavigation")
    sections = QMenu(jump)
    jump.setMenu(sections)
    options.addWidget(jump)
    options.addStretch()
    layout.addLayout(options)
    attachments = attachment_selector(layout)
    table = ReviewGrid(len(entries) + len(groups), 7)
    table.setHorizontalHeaderLabels(["Включить", "Дата", "Категория", "Часы / OB / документ", "Сумма документа", "Состояние", "Приложение"])
    table.horizontalHeaderItem(6).setToolTip("Включить эту долю в приложение по выбранному режиму.")
    attachments.currentIndexChanged.connect(lambda: table.setColumnHidden(6, attachments.currentData() == "none"))
    table.setColumnWidth(0, 80)
    table.setColumnWidth(1, 115)
    table.setColumnWidth(2, 190)
    table.setColumnWidth(3, 285)
    table.setColumnWidth(4, 155)
    table.setColumnWidth(5, 175)
    table.setColumnWidth(6, 112)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    table.verticalHeader().hide()
    table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.verticalScrollBar().setSingleStep(24)
    empty = QLabel("Нет позиций к выставлению за выбранный период.")
    empty.setWordWrap(True)
    layout.addWidget(empty)
    layout.addWidget(table, 1)

    entry_rows = {}
    headings = {}
    next_row = 0
    heading_font = table.font()
    heading_font.setBold(True)
    for category in CATEGORY_ORDER:
        group = groups.get(category)
        if not group:
            continue
        heading = QTableWidgetItem(f"{category} · {len(group)}")
        heading.setFlags(Qt.ItemFlag.ItemIsEnabled)
        heading.setFont(heading_font)
        heading.setBackground(desktop_theme.color("#26394b"))
        heading.setForeground(desktop_theme.color("#dbeafe"))
        table.setSpan(next_row, 0, 1, table.columnCount())
        table.setItem(next_row, 0, heading)
        action = sections.addAction(category)
        action.triggered.connect(
            lambda _checked=False, item=heading: table.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtTop)
        )
        headings[category] = heading, action
        for index, entry in enumerate(group, start=next_row + 1):
            entry_rows[entry["member"]["key"]] = index
        next_row += len(group) + 1

    for entry in entries:
        index = entry_rows[entry["member"]["key"]]
        item = QTableWidgetItem()
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
        shift = entry["member"]["kind"] == "shift"
        allocation = entry.get("display_allocation", entry.get("allocation", {}))
        available = shift or (parse_decimal(allocation.get("gross_amount")) is not None and entry["currency"] != "UNKNOWN")
        if not available:
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        item.setCheckState(Qt.CheckState.Checked if available else Qt.CheckState.Unchecked)
        table.setItem(index, 0, item)
        description = entry["label"]
        if shift:
            row = entry["row"]
            description += f"\nПоездки · {row.get('transport') or 0:g}"
            description += "\n" + line_details(report, row)
        net = parse_decimal(allocation.get("net_amount"))
        gross = parse_decimal(allocation.get("gross_amount"))
        amount_text = "—" if shift else (
            f"{net:,.2f} {entry['currency']} без НДС" if net is not None else
            f"{gross:,.2f} {entry['currency']} с НДС" if gross is not None else "Сумма не указана")
        for column, text in enumerate((entry["date"], entry["category"], description,
                                       amount_text, "К передаче бухгалтеру" if available else "Нет суммы документа или валюты"), 1):
            table.setItem(index, column, QTableWidgetItem(text))
        copy = QTableWidgetItem()
        if not shift:
            copy.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            document = entry["document"]
            has_copy = document.get("has_original") or document.get("attachments") or document.get("local_attachment_paths")
            copy.setCheckState(Qt.CheckState.Checked if has_copy else Qt.CheckState.Unchecked)
        else:
            copy.setFlags(Qt.ItemFlag.NoItemFlags)
        table.setItem(index, 6, copy)
    table.resizeRowsToContents()
    form = QFormLayout()
    number = QLineEdit()
    number.setPlaceholderText("Номер фактуры, которую вы выставили клиенту")
    invoice_date = desktop.create_date_field(today)
    form.addRow("Номер клиентской фактуры", number)
    form.addRow("Дата фактуры", invoice_date)
    layout.addLayout(form)
    reviewed = QCheckBox("Сверил состав и прежние счета клиенту")
    reviewed.setObjectName("accountantInvoiceReviewed")
    layout.addWidget(reviewed)
    markup_note = QLabel()
    markup_note.setObjectName("invoiceMarkupReminder")
    markup_note.setWordWrap(True)
    desktop_theme.apply_style(markup_note, "QLabel { background: #4a3b24; color: #f6ad55;"
                                           " border-radius: 4px; padding: 6px 10px; }")
    layout.addWidget(markup_note)
    actions = QHBoxLayout()
    pdf_button = QPushButton("Предварительный PDF")
    mail_button = QPushButton("Отправить бухгалтеру…")
    history_button = QPushButton("История отправок…")
    save_button = QPushButton("Сохранить как выставленное")
    close = QPushButton("Закрыть")
    for button in (pdf_button, mail_button, history_button, save_button, close):
        actions.addWidget(button)
    layout.addLayout(actions)
    close.clicked.connect(dialog.reject)
    operation_id = uuid.uuid4().hex
    committed = False
    submitted_payload = None
    rates = {}
    use_saved_terms = True
    visible_entries = []

    def selected():
        return [entry for entry in visible_entries
                if table.item(entry_rows[entry["member"]["key"]], 0).checkState() == Qt.CheckState.Checked]

    def refresh(*_):
        categories = {}
        selection = selected()
        missing = zero_markup_categories(selection, invoice_percent, subcontract_percent)
        markup_note.setText("Проверьте наценку перед отправкой. Сейчас 0% — " + ", ".join(missing).lower() + ".")
        markup_note.setVisible(bool(missing))
        summary = summarize_accountant(report, selection, include_trips=include_trips.isChecked(),
                                       rates=rates, use_saved_terms=use_saved_terms, material_percent=invoice_percent,
                                       subcontract_percent=subcontract_percent)
        markup_button.setText(f"Наценка на материалы · {invoice_percent}%…")
        subcontract_button.setText(f"Наценка на субподряд · {subcontract_percent}%…")
        for entry in selection:
            if entry["member"]["kind"] == "shift":
                continue
            allocation = entry.get("display_allocation", entry["allocation"])
            net = parse_decimal(allocation.get("net_amount"))
            amount = net if net is not None else parse_decimal(allocation.get("gross_amount"))
            if amount is not None:
                key = (entry["category"], entry["currency"], "без НДС" if net is not None else "с НДС")
                categories[key] = categories.get(key, Decimal(0)) + amount
        hours, trips, total = summary["hours"], summary["trips"], summary["total"]
        lines = [f"Часы · {hours:g} ч" + (f" · Поездки · {trips:g}" if include_trips.isChecked() else "")]
        lines.append(
            f"К выставлению · {total:,.2f} SEK без НДС" if total is not None else
            f"К выставлению · требуется сверка · известная часть {summary['known']:,.2f} SEK без НДС"
        )
        if summary["stored_terms"]:
            lines.append("В расчёте есть сохранённые особые условия клиента.")
        amounts = sorted(categories.items(), key=lambda item: (CATEGORY_ORDER.index(item[0][0]), item[0]))
        lines += [f"{category} · {value:,.2f} {currency} {basis}"
                  for (category, currency, basis), value in amounts]
        for (category, currency), item in sorted(summary["markups"].items()):
            percent = subcontract_percent if category == CATEGORY_SUBCONTRACTOR_WORK else invoice_percent
            if item["count"]:
                lines.append(f"{category} без НДС · закупка {item['base']:,.2f} + наценка {percent}% "
                             f"({item['markup']:,.2f}) = клиенту {item['base'] + item['markup']:,.2f} {currency}")
            if item["missing"]:
                lines.append(f"{category} · требуется сверка нетто по долям ({item['missing']}).")
        can_save_markup = not subcontract_percent or state.get("subcontract_invoice_markup")
        if not can_save_markup:
            lines.append("Для сохранения выставленного счёта с наценкой на субподряд требуется обновление сервера.")
        total_label.setText("\n".join(lines))
        valid = bool(selection)
        save_button.setEnabled(bool(supported and can_save_markup) and valid and reviewed.isChecked()
                               and not any(item["missing"] for item in summary["markups"].values())
                               and bool(number.text().strip()) and not committed)
        pdf_button.setEnabled(valid)
        mail_button.setEnabled(valid)

    table.itemChanged.connect(refresh)
    number.textChanged.connect(refresh)
    reviewed.toggled.connect(refresh)
    include_trips.toggled.connect(refresh)

    def apply_period(index):
        _label, start, end = periods[index]
        note.setText(
            f"Позиции к выставлению за {start} — {end}." if start else
            f"Все невыставленные позиции по {end} включительно."
        )
        counts = defaultdict(int)
        visible_entries.clear()
        signals_blocked = table.blockSignals(True)
        try:
            for entry in entries:
                day = entry["date"]
                visible = (start is None or day >= start) and day <= end
                table.setRowHidden(entry_rows[entry["member"]["key"]], not visible)
                if visible:
                    visible_entries.append(entry)
                    counts[entry["category"]] += 1
            for category, (heading, action) in headings.items():
                count = counts.get(category, 0)
                heading.setText(f"{category} · {count}")
                table.setRowHidden(heading.row(), not count)
                action.setVisible(bool(count))
        finally:
            table.blockSignals(signals_blocked)
        jump.setVisible(len(counts) > 1)
        empty.setVisible(not visible_entries)
        table.scrollToTop()
        if reviewed.isChecked():
            reviewed.setChecked(False)
        else:
            refresh()

    period_buttons.idToggled.connect(lambda index, checked: apply_period(index) if checked else None)

    def change_rates():
        nonlocal rates, use_saved_terms
        updated = edit_accountant_rates(dialog, rates, use_saved_terms, report, selected(), include_trips.isChecked())
        if updated is not None:
            rates, use_saved_terms = updated
            refresh()

    rate_button.clicked.connect(change_rates)

    def change_markup():
        nonlocal invoice_percent
        percent, accepted = QInputDialog.getInt(
            dialog, "Наценка этого счёта",
            f"Ставка объекта по умолчанию: {terms['percent']}%\n"
            "Наценка на выбранные материалы без НДС, % (0 — без наценки)",
            invoice_percent, 0, 100,
        )
        if accepted and percent != invoice_percent:
            invoice_percent = percent
            reviewed.setChecked(False)
            refresh()

    markup_button.clicked.connect(change_markup)

    def change_subcontract_markup():
        nonlocal subcontract_percent
        percent, accepted = QInputDialog.getInt(
            dialog, "Наценка на субподряд",
            "Наценка на выбранные работы подрядчиков без НДС, % (0 — без наценки)",
            subcontract_percent, 0, 100,
        )
        if accepted and percent != subcontract_percent:
            subcontract_percent = percent
            reviewed.setChecked(False)
            refresh()

    subcontract_button.clicked.connect(change_subcontract_markup)

    sent_package = None

    def package_choices():
        return (period_buttons.checkedId(), tuple(
            (entry["member"]["key"], table.item(entry_rows[entry["member"]["key"]], 6).checkState()
             if entry["member"]["kind"] == "expense" else None) for entry in selected()),
            include_trips.isChecked(), include_journal.isChecked(), dict(rates), use_saved_terms, invoice_percent,
            subcontract_percent, attachments.currentData())

    def export_pdf(*, email=False):
        nonlocal sent_package, invoice_percent, subcontract_percent
        selection = selected()
        missing = zero_markup_categories(selection, invoice_percent, subcontract_percent)
        if email and missing:
            prompt = QMessageBox(QMessageBox.Icon.Warning, "Проверить наценку",
                                 "В этом счёте наценка 0% — " + ", ".join(missing).lower() + ".", parent=dialog)
            apply_rate = None
            if CATEGORY_MATERIALS not in missing or markup_button.isEnabled():
                apply_rate = prompt.addButton("Поставить 12% и проверить итог", QMessageBox.ButtonRole.ActionRole)
            proceed = prompt.addButton("Продолжить с 0%", QMessageBox.ButtonRole.AcceptRole)
            back = prompt.addButton("Вернуться к счёту", QMessageBox.ButtonRole.RejectRole)
            prompt.setDefaultButton(back)
            prompt.setEscapeButton(back)
            prompt.exec()
            clicked = prompt.clickedButton()
            if apply_rate is not None and clicked == apply_rate:
                if CATEGORY_MATERIALS in missing:
                    invoice_percent = 12
                if CATEGORY_SUBCONTRACTOR_WORK in missing:
                    subcontract_percent = 12
                reviewed.setChecked(False)
                refresh()
            if clicked != proceed:
                return
        _label, period_start, cutoff = periods[period_buttons.checkedId()]
        mode = attachments.currentData()
        copies = {}
        copy_indexes = defaultdict(set)
        for entry in selection:
            if mode == "none" or entry["member"]["kind"] != "expense":
                continue
            index = entry_rows[entry["member"]["key"]]
            if table.item(index, 6).checkState() == Qt.CheckState.Checked:
                document = entry["document"]
                copies[expense_document_key(document)] = document
                copy_indexes[expense_document_key(document)].add(entry["member"]["index"])
        if copies and mode == "original" and not confirm_originals(dialog):
            return
        settings = dict(include_trips=include_trips.isChecked(), include_journal=include_journal.isChecked(),
                        rates=dict(rates), use_saved_terms=use_saved_terms, material_percent=invoice_percent,
                        subcontract_percent=subcontract_percent)
        try:
            from payroll_preview import open_preview
            translations = {}
            if settings["include_journal"]:
                journal_rows = [entry["row"] for entry in selection
                                if entry["member"]["kind"] == "shift" and (entry["row"].get("comment") or "").strip()]
                if journal_rows:
                    started = monotonic()
                    translations = host._collect_journal_translations(
                        {"journal_rows": journal_rows}, parent=dialog, preview=not email,
                    )
                    logging.info("Accountant journal translation and user review %.2fs", monotonic()-started)
                    if translations is None:
                        return
            draft = settings["include_journal"] and any(
                row["sync_id"] not in translations for row in journal_rows
            )
            if draft and email:
                raise ValueError("Перед отправкой заполните пропуски в переводе журнала.")
            pdf_report = {**report, "journal_translations": translations, "translation_draft": draft}
            if email:
                filename = f"Faktureringsunderlag-{obj['server_id']}-{cutoff}.pdf"
            else:
                filename = accountant_pdf_filename(obj, cutoff, period_start=period_start, draft=draft)
            with tempfile.TemporaryDirectory(prefix="SmartReport-accountant-preview-") as folder:
                path = Path(folder) / filename
                def build(update):
                    started = monotonic()
                    documents = list(copies.values())
                    download = getattr(host, "_download_object_report_originals", None)
                    sources, errors = accountant_originals(download, documents, folder, update)
                    downloaded = monotonic()
                    review = write_accountant_report(path, obj, selection, pdf_report, cutoff,
                                            attachment_mode=mode, copy_indexes=copy_indexes,
                                            period_start=period_start, copy_documents=documents,
                                            source_paths=sources, source_errors=errors,
                                            font=desktop.DEFAULT_FONT, bold_font=desktop.DEFAULT_FONT_BOLD, **settings)
                    logging.info("Accountant PDF: original downloads %.2fs, PDF build %.2fs, documents %d",
                                 downloaded-started, monotonic()-downloaded, len(documents))
                    return review

                build_loop = QEventLoop()
                result = []
                task = desktop.ObjectPackageTask(0, build)
                progress = QProgressDialog("Собираем PDF для бухгалтера…", "", 0, 0, dialog)
                progress.setCancelButton(None)
                progress.setWindowModality(Qt.WindowModality.WindowModal)
                task.signals.progress.connect(lambda _, message: progress.setLabelText(message))

                def finished(_, _value, error):
                    result.extend((error, _value))
                    build_loop.quit()

                task.signals.completed.connect(finished)
                progress.show()
                QThreadPool.globalInstance().start(task)
                build_loop.exec()
                progress.close()
                if result[0]:
                    raise RuntimeError(result[0])
                if email:
                    if result[1] and QMessageBox.question(
                            dialog, "Проверка приложений", result[1] + "\nПродолжить к письму?",
                            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                            QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Yes:
                        return
                    from accountant_mail_ui import compose
                    start = period_start or min(entry["date"] for entry in selection)
                    ref = compose(dialog, obj, f"{start} – {cutoff}", path, desktop)
                    if ref:
                        sent_package = (package_choices(), ref)
                else:
                    open_preview(path, (Path(desktop.REPORTS_DIR) / filename).resolve(), dialog,
                                 title="Предпросмотр документа бухгалтеру", notice=result[1])
        except Exception as error:
            QMessageBox.warning(dialog, "Отправка бухгалтеру" if email else "PDF не сформирован", str(error))

    def commit():
        nonlocal committed, submitted_payload
        members = []
        for entry in selected():
            member = entry["member"]
            if member["kind"] == "expense":
                allocation = entry.get("display_allocation", entry["allocation"])
                member = priced_expense_member(entry["document"], member["index"], invoice_percent,
                                              allocation.get("net_amount"), subcontract_percent)
            members.append(member)
        payload = {"operation_id": operation_id, "object_id": obj["server_id"], "purpose": "accountant",
                   "invoice_number": number.text().strip(), "invoice_date": invoice_date.date().toString("yyyy-MM-dd"),
                   "members": members}
        selection = selected()
        _, start, end = periods[period_buttons.checkedId()]
        summary = summarize_accountant(report, selection, include_trips=include_trips.isChecked(),
                                       rates=rates, use_saved_terms=use_saved_terms, material_percent=invoice_percent,
                                       subcontract_percent=subcontract_percent)
        payload["history_summary"] = {
            "start": start or min(entry["date"] for entry in selection), "end": end,
            "total_sek": str(summary["total"]) if summary["total"] is not None else None,
            "include_trips": include_trips.isChecked(),
            "expense_details": {entry["member"]["key"]: {
                "fingerprint": entry["member"]["fingerprint"], "date": entry["date"], "label": entry["label"],
                "category": entry["category"],
                "net": str(entry.get("display_allocation", entry["allocation"]).get("net_amount", "")),
            } for entry in selection if entry["member"]["kind"] == "expense"},
            "work_lines": [[label, str(quantity) if quantity is not None else None, unit,
                            str(amount) if amount is not None else None]
                           for label, quantity, unit, _rate, amount in summary["lines"]],
        }
        if sent_package and sent_package[0] == package_choices():
            payload["history_summary"]["sent_pdf_ref"] = sent_package[1]
        if "material_terms" in state:
            payload["material_markup_percent"] = invoice_percent
        if subcontract_percent:
            payload["subcontract_markup_percent"] = subcontract_percent
        if state.get("custom_invoice_markup"):
            payload["material_terms_revision"] = terms["revision"]
        if submitted_payload is not None and submitted_payload != payload:
            QMessageBox.warning(dialog, "Проверьте результат предыдущей попытки", "Закройте окно и откройте следующий счёт заново для проверки сохранённого состава.")
            return
        if QMessageBox.question(dialog, "Сохранить состав фактуры?",
                                f"Фактура №{payload['invoice_number']} · строк {len(payload['members'])}.\n"
                                "Эти строки будут исключены из следующего счёта.",
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        submitted_payload = payload
        save_button.setEnabled(False)
        try:
            desktop.request_expense_api("POST", "/api/customer-invoices", json=payload)
            committed = True
            synchronize = getattr(host, "background_sync_with_cloud", None)
            if synchronize:
                synchronize()
            QMessageBox.information(dialog, "Состав сохранён", "Часы и расходы связаны с клиентской фактурой. Обновите данные для отображения статуса часов.")
            dialog.accept()
        except Exception as error:
            QMessageBox.warning(dialog, "Сохранение требует проверки", str(error))
            refresh()

    pdf_button.clicked.connect(export_pdf)
    mail_button.clicked.connect(lambda: export_pdf(email=True))
    def history_clicked():
        from accountant_mail_ui import show_history
        try:
            show_history(dialog, obj, desktop.REPORTS_DIR)
        except Exception as error:
            QMessageBox.warning(dialog, "История отправок", str(error))
    history_button.clicked.connect(history_clicked)
    save_button.clicked.connect(commit)
    apply_period(period_buttons.checkedId())
    dialog.exec()
