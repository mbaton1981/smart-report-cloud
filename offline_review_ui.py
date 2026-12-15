"""Offline-only test desktop; never imports app.py or connects to mail/API."""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from decimal import Decimal
from html import escape
from pathlib import Path

from PyQt6.QtCore import QEventLoop, QThread, Qt
from PyQt6.QtGui import QColor, QPalette, QBrush
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QProgressDialog, QPushButton, QScrollArea, QSplitter, QTextEdit,
    QVBoxLayout, QWidget, QTableWidget, QTableWidgetItem, QHeaderView, QSizePolicy,
    QStyledItemDelegate, QStyle,
)
from pypdf.errors import PyPdfError

from document_preview import DocumentGalleryDialog
from invoice_split_ui import InvoiceSplitView
from expense_categories import (
    CATEGORY_UNCLASSIFIED, EXPENSE_CATEGORIES, confirmed_expense_category, suggest_expense_category,
)
from expense_documents import (
    DocumentExtractionError, extract_local_document, match_objects,
    object_marker_evidence, object_marking_matches,
    pages_with_insufficient_text, parse_invoice_pages, parse_invoice_money, decimal_text,
)
from offline_review import EDITABLE, OfflineReviewStore, ReviewError, current_classification
from invoice_currency import cached_invoices, currency_label, review_currency
from object_picker import ObjectPickerComboBox
import desktop_theme


LABELS = {
    "supplier_name": "Поставщик / продавец", "invoice_number": "Номер фактуры / чека",
    "payment_reference": "OCR / reference / Transaction ID", "document_date": "Дата документа",
    "due_date": "Срок оплаты", "currency_code": "Валюта",
    "net_amount": "Нетто", "vat_amount": "НДС", "gross_amount": "Итог до округления / итог чека",
    "rounding_amount": "Указанное округление", "amount_due": "Долг / к оплате (не для чека)",
}
TYPES = {"invoice": "Фактура", "receipt": "Чек", "unclassified": "Тип не установлен",
         "tax_decision": "Решение о транспортном налоге", "order_confirmation": "Подтверждение заказа",
         "credit_note": "Кредитная фактура", "proforma": "Проформа", "manual": "Вручную"}


class InvoiceRecognitionThread(QThread):
    def __init__(self, paths, *, allow_ai=True):
        super().__init__()
        self.paths = paths
        self.allow_ai = allow_ai
        self.result = None

    def run(self):
        from invoice_processing import recognize_invoice

        try:
            self.result = recognize_invoice(self.paths, allow_ai=self.allow_ai)
        except Exception as error:
            logging.error("Invoice re-recognition failed: %s", type(error).__name__)


def recognize_review_originals(parent, paths, *, allow_ai=True):
    progress = QProgressDialog("Распознаём оригинал…", "", 0, 0, parent)
    progress.setCancelButton(None)
    progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.setWindowTitle("Повторное распознавание")
    worker = InvoiceRecognitionThread(paths, allow_ai=allow_ai)
    loop = QEventLoop()
    worker.finished.connect(loop.quit, Qt.ConnectionType.QueuedConnection)
    try:
        progress.show()
        worker.start()
        loop.exec()
    finally:
        worker.wait()
        progress.close()
        progress.deleteLater()
    return worker.result


class IncomingDocumentDelegate(QStyledItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        accounted = index.data(Qt.ItemDataRole.BackgroundRole) == QColor("#b9efc6")
        excluded = index.data(Qt.ItemDataRole.BackgroundRole) == QColor("#e5e7eb")
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        background = QColor("#b9efc6" if accounted else "#e5e7eb" if excluded else "#f7fafc")
        if selected:
            background = QColor("#92cfaa" if accounted else "#d1d5db" if excluded else "#bdd9ef")
        elif hovered:
            background = QColor("#a9dfba" if accounted else "#d1d5db" if excluded else "#e2edf7")
        foreground = QColor("#12351f" if accounted else "#6b7280" if excluded else "#17202a")
        manager = getattr(QApplication.instance(), "_smartreport_theme", None)
        if manager is not None and manager.name == "dark":
            background = QColor("#1c4532" if accounted else "#3b414b" if excluded else "#28303d")
            if selected:
                background = QColor("#28573d" if accounted else "#4b5563" if excluded else "#2d567c")
            elif hovered:
                background = QColor("#224e38" if accounted else "#4b5563" if excluded else "#303c4b")
            foreground = QColor("#c6f6d5" if accounted else "#9ca3af" if excluded else "#e2e8f0")
        option.backgroundBrush = QBrush(background)
        palette = QPalette(option.palette)
        for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
            palette.setColor(group, QPalette.ColorRole.Text, foreground)
            palette.setColor(group, QPalette.ColorRole.HighlightedText, foreground)
            palette.setColor(group, QPalette.ColorRole.Base, background)
            palette.setColor(group, QPalette.ColorRole.Highlight, background)
        option.palette = palette


class OfflineReviewWindow(QDialog):
    def __init__(self, store: OfflineReviewStore, *, integrated=False, document_id=None):
        super().__init__()
        self.store = store
        self.integrated = integrated
        self.explicit_document_id = document_id
        self.gallery = None
        self.preview_document_id = None
        self.original_error = None
        self.partial_proposal_candidate = None
        self.full_invoice_proposal = None
        self.inputs, self.origins = {}, {}
        self._validation_styles = {}
        self.setWindowTitle("SmartReport — Входящие документы" if integrated
                            else "SmartReport — ЛОКАЛЬНЫЙ ТЕСТ: входящие PDF")
        self.resize(1450, 940)
        self.setMinimumSize(600, 480)
        layout = QVBoxLayout(self)
        banner = QLabel(
            ("Сверьте оригинал, исправьте данные и выберите назначение суммы. "
             "«Учесть как расход» сохранит одну запись в общем реестре."
             if integrated else
             f"ОТДЕЛЬНЫЙ ТЕСТОВЫЙ ПРОФИЛЬ. Почта, рабочая база и синхронизация отключены.\nПрофиль: {store.root}"))
        banner.setWordWrap(True)
        layout.addWidget(banner)
        if integrated:
            self.show_all_states = QCheckBox("Все документы (включая учтённые и исключённые)")
            self.show_all_states.toggled.connect(lambda _checked: self.reload_documents())
            layout.addWidget(self.show_all_states)
        self.selector = QComboBox()
        if integrated:
            self.selector._smartreport_delegate = IncomingDocumentDelegate(self.selector.view())
            self.selector.view().setMouseTracking(True)
            desktop_theme.apply_style(self.selector,
                "QComboBox { background: #28303d; color: #e2e8f0; }"
                "QComboBox QAbstractItemView { background: #28303d; color: #e2e8f0;"
                " selection-background-color: #2b6cb0; selection-color: #ffffff; }"
            )
        self._label_signatures = {}
        self._label_token = None
        for doc in self._visible_documents():
            self.selector.addItem("", doc["id"])
        if integrated or document_id is not None:
            self.selector.setCurrentIndex(self.selector.findData(document_id))
        layout.addWidget(self.selector)
        if integrated:
            self.queue_summary = QLabel()
            self.queue_summary.setWordWrap(True)
            layout.addWidget(self.queue_summary)
        self.classification = QLabel()
        self.classification.setWordWrap(True)
        layout.addWidget(self.classification)
        self.order_number_label = QLabel()
        self.order_number_label.setWordWrap(True)
        layout.addWidget(self.order_number_label)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(9)
        layout.addWidget(self.splitter, 1)
        self.preview_host = QWidget()
        self.preview_host.setMinimumWidth(220)
        self.preview_layout = QVBoxLayout(self.preview_host)
        self.empty_state = QLabel()
        self.empty_state.setObjectName("incomingEmptyState")
        self.empty_state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state.setWordWrap(True)
        desktop_theme.apply_style(
            self.empty_state,
            "QLabel { color: #a0aec0; background-color: #242933; "
            "border: 1px dashed #4a5568; border-radius: 8px; padding: 18px; }",
        )
        self.preview_layout.addWidget(self.empty_state)
        self.splitter.addWidget(self.preview_host)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(0)
        details = QWidget()
        form = QFormLayout(details)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        if integrated:
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.kind = QComboBox()
        self.kind.addItem("Не подтверждён — сверьте оригинал", None)
        self.kind.addItem("Подтверждаю: фактура", "invoice")
        self.kind.addItem("Подтверждаю: чек", "receipt")
        if not integrated:
            form.addRow("Подтверждённый тип:", self.kind)
        else:
            self.kind.hide()
        self.receipt_paid = QCheckBox("Сверил: чек полностью оплачен; долг поставщику не создаётся.\n"
                                     "Возмещение сотруднику этим действием не оформляется.")
        if not integrated:
            form.addRow(self.receipt_paid)
        else:
            self.receipt_paid.hide()

        def clear_input_error(field_key):
            return lambda: self._clear_validation_field(field_key)

        self.field_labels = {}
        for key, label in LABELS.items():
            if integrated and key in ("due_date", "amount_due"):
                continue
            if integrated and key == "gross_amount":
                label = "Сумма к оплате по документу"
            if integrated and key == "supplier_name":
                label = "Поставщик / организация / получатель сбора"
            if integrated and key in ("invoice_number", "vat_amount", "net_amount"):
                label += " (если указан)"
            row = QWidget()
            box = QVBoxLayout(row)
            box.setContentsMargins(0, 0, 0, 0)
            field = QLineEdit()
            field.setObjectName("review_" + key)
            placeholders = {
                "document_date": "Укажите дату документа",
                "currency_code": "Выберите валюту",
                "gross_amount": "Сумма не определена — нужна проверка",
            }
            field.setPlaceholderText(placeholders.get(key, "Не указано / не распознано"))
            self._validation_styles[key] = field.styleSheet()
            origin = QLabel()
            origin.setWordWrap(True)
            box.addWidget(field)
            box.addWidget(origin)
            if integrated:
                origin.hide()
            label_widget = QLabel(label + ":")
            form.addRow(label_widget, row)
            self.field_labels[key] = label_widget
            self.inputs[key], self.origins[key] = field, origin
            field.textChanged.connect(self.update_origins)
            field.textChanged.connect(clear_input_error(key))
        self.amount_choices = QComboBox()
        self.amount_choices.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.amount_choices.setMinimumContentsLength(28)
        if integrated:
            self.amount_label = QLabel("Найденные суммы — выберите по оригиналу:")
            form.addRow(self.amount_label, self.amount_choices)
        else:
            self.amount_choices.hide()
        self.amount_choices.currentIndexChanged.connect(self.choose_amount)
        self.object = ObjectPickerComboBox()
        self.object.setObjectName("review_object")
        self.object.set_object_choices(
            store.objects(), placeholder="Обязательно выберите объект",
        )
        self.show_archived_objects = QCheckBox("Показать архивные")
        self.show_archived_objects.toggled.connect(self.refresh_objects)
        form.addRow(self.show_archived_objects)
        if integrated:
            self.object.hide()
            self.allocations = QTableWidget(0, 4)
            self.allocations.setAutoScroll(False)
            self.allocations.setObjectName("review_allocations")
            self.allocations.setHorizontalHeaderLabels(["Назначение", "Сумма с НДС", "", "Категория"])
            header = self.allocations.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
            metrics = self.allocations.fontMetrics()
            self.allocations.setColumnWidth(1, max(135, metrics.horizontalAdvance("9 999 999,99") + 38))
            self.allocations.setColumnWidth(2, max(100, QPushButton("Убрать").sizeHint().width() + 10))
            self.allocations.setColumnWidth(3, max(178, metrics.horizontalAdvance("Материалы и закупки") + 64))
            self.allocations.verticalHeader().hide()
            self.allocations.setMinimumHeight(190)
            self.allocations.setMinimumWidth(0)
            self.allocations.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.proposal_summary_label = QLabel()
            self.proposal_summary_label.setObjectName("proposal_summary")
            self.proposal_summary_label.setWordWrap(True)
            self.proposal_summary_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            form.addRow(self.proposal_summary_label)
            self.proposal_details_button = QPushButton("Подробности проверки")
            self.proposal_details_button.setObjectName("proposal_details_toggle")
            self.proposal_details_button.setCheckable(True)
            self.proposal_label = QLabel()
            self.proposal_label.setWordWrap(True)
            self.proposal_label.setTextFormat(Qt.TextFormat.RichText)
            self.proposal_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            self.proposal_label.setVisible(False)
            self.proposal_details_button.toggled.connect(self.proposal_label.setVisible)
            self.proposal_details_button.toggled.connect(
                lambda checked: self.proposal_details_button.setText(
                    "Скрыть подробности" if checked else "Подробности проверки"
                )
            )
            form.addRow(self.proposal_details_button)
            form.addRow(self.proposal_label)
            self.apply_proposal_button = QPushButton("Заполнить форму предложением")
            self.apply_proposal_button.setObjectName("apply_allocation_proposal")
            self.apply_proposal_button.setToolTip(
                "Только заполнит форму данными из маркеров и позиций PDF. "
                "Проверьте результат и нажмите «Учесть как расход»; до этого ничего не сохранено.")
            self.apply_proposal_button.clicked.connect(self.apply_proposal)
            form.addRow(self.apply_proposal_button)
            self.payment_receipt = QComboBox()
            self.payment_receipt.setObjectName("payment_receipt_choice")
            self.payment_receipt_open = QPushButton("Открыть выбранный чек")
            self.payment_receipt_open.clicked.connect(
                lambda: self.open_registered_original(self, self.payment_receipt.currentData())
            )
            self.payment_receipt.currentIndexChanged.connect(
                lambda: self.payment_receipt_open.setEnabled(self.payment_receipt.currentData() is not None)
            )
            self.payment_balance = QLabel()
            self.payment_balance.setWordWrap(True)
            form.addRow(self.payment_balance)
            form.addRow(self.payment_receipt)
            form.addRow(self.payment_receipt_open)
            self.payment_receipt.hide()
            self.payment_receipt_open.hide()
            self.payment_balance.hide()
            form.addRow(QLabel("Назначение и распределение:"))
            allocation_help = QLabel(
                "Назначение показывает, к какому объекту или к фирме относится расход. "
                "Категория показывает, что купили или за что заплатили."
            )
            allocation_help.setWordWrap(True)
            allocation_help.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            form.addRow(allocation_help)
            self.invoice_split = InvoiceSplitView()
            form.addRow(self.invoice_split)
            form.addRow(self.allocations)
            self.add_allocation_button = QPushButton("Разделить между объектами")
            self.add_allocation_button.setToolTip(
                "Добавит отдельную строку, не меняя введённые суммы. Для учёта суммы частей "
                "должны совпасть с итогом документа; НДС распределяется по долям."
            )
            self.add_allocation_button.clicked.connect(self.start_split_allocation)
            form.addRow(self.add_allocation_button)
            self.allocation_total = QLabel()
            self.allocation_total.setWordWrap(True)
            self.allocation_total.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            form.addRow(self.allocation_total)
            self.allocations.itemChanged.connect(self.update_allocation_total)
            self.inputs["gross_amount"].textChanged.connect(self.update_allocation_total)
            for key in ("currency_code", "net_amount", "vat_amount", "rounding_amount"):
                self.inputs[key].textChanged.connect(self.update_allocation_total)
        else:
            form.addRow("Объект:", self.object)
        self.checked = QCheckBox("Сверил оригинал, назначение и категории" if integrated else "Сверил оригинал")
        self.checked.setObjectName("review_original_checked")
        form.addRow(self.checked)
        self.original_check_help = QLabel(
            "Эта отметка обязательна перед учётом расхода: откройте PDF и сверьте реквизиты, "
            "сумму, валюту, назначение и отсутствие повторной покупки. Сама отметка не создаёт расход."
        )
        self.original_check_help.setWordWrap(True)
        form.addRow(self.original_check_help)
        self.checked.toggled.connect(lambda: self.checked.setStyleSheet(""))
        self.diagnostics_button = QPushButton("Диагностика")
        self.diagnostics_button.setCheckable(True)
        form.addRow(self.diagnostics_button)
        self.diagnostics = QWidget()
        self.diagnostics_layout = QVBoxLayout(self.diagnostics)
        profile_label = QLabel(f"Профиль: {store.root}")
        profile_label.setWordWrap(True)
        profile_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.diagnostics_layout.addWidget(profile_label)
        self.history = QTextEdit()
        self.history.setReadOnly(True)
        self.history.setMaximumHeight(120)
        self.diagnostics_layout.addWidget(QLabel("История правок:"))
        self.diagnostics_layout.addWidget(self.history)
        form.addRow(self.diagnostics)
        self.diagnostics.hide()
        self.diagnostics_button.toggled.connect(self.diagnostics.setVisible)
        scroll.setWidget(details)
        self.financial_panel = scroll
        self.splitter.addWidget(scroll)
        desktop_theme.adapt_splitter(
            self, self.splitter, compact_width=1020,
            wide_sizes=(650, 760), compact_sizes=(480, 480),
        )
        self.splitter.setSizes([800, 600])
        self.save_button = QPushButton(
            "Сохранить черновик — не включать в расходы" if integrated
            else "Сохранить исправления — без расхода")
        self.save_button.setToolTip("Сохранит исправленные поля, но не создаст расход и не изменит аналитику.")
        self.transfer_button = QPushButton("Подтвердить и перенести")
        self.registry_button = QPushButton("Тестовый реестр")
        if integrated:
            self.registry_button.setText("Журнал подтверждённых передач")
            self.transfer_button.setText("Учесть как расход")
            self.reassign_button = QPushButton("Открыть актуальное распределение")
            self.reassign_button.clicked.connect(self.refresh_distribution)
            self.diagnostics_layout.addWidget(self.reassign_button)
            actions = QHBoxLayout()
            self.ignore_button = QPushButton("Не учитывать — не фактура")
            self.restore_button = QPushButton("Восстановить документ")
            self.later_button = QPushButton("Разобрать позже")
            self.next_button = QPushButton("Следующий документ")
            self.next_button.hide()
            self.next_button.clicked.connect(self.advance_document)
            self.expense_button = self.transfer_button
            self.ignore_button.clicked.connect(lambda: self.set_action("ignore"))
            self.restore_button.clicked.connect(lambda: self.set_action("expense"))
            self.later_button.clicked.connect(lambda: self.set_action("later"))
            for button in (self.ignore_button, self.restore_button, self.later_button, self.expense_button,
                           self.next_button):
                actions.addWidget(button)
            layout.addLayout(actions)
            draft_actions = QHBoxLayout()
            self.rerecognition_button = QPushButton("Повторно распознать и сравнить")
            self.rerecognition_button.setToolTip(
                "Сравнит новый разбор с черновиком. Обновление полей и подтверждение расхода — отдельные действия.")
            self.rerecognition_button.clicked.connect(self.preview_rerecognition)
            draft_actions.addWidget(self.rerecognition_button)
            draft_actions.addWidget(self.save_button)
            layout.addLayout(draft_actions)
            self.diagnostics_layout.addWidget(self.registry_button)
        else:
            buttons = QHBoxLayout()
            buttons.addWidget(self.save_button)
            buttons.addWidget(self.transfer_button)
            buttons.addWidget(self.registry_button)
            layout.addLayout(buttons)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.selector.currentIndexChanged.connect(self.change_document)
        self.save_button.clicked.connect(self.save_edits)
        self.transfer_button.clicked.connect(self.confirm_transfer)
        self.registry_button.clicked.connect(self.show_registry)
        self.select_document()
        self.refresh_document_labels()

    def _visible_documents(self):
        documents = self.store.documents()
        if not self.integrated:
            return documents
        if self.show_all_states.isChecked():
            return sorted(documents, key=lambda item: item["id"], reverse=True)
        documents = sorted(documents, key=lambda item: (
            self.store.action(item["id"])[1] == "later", -item["id"]))
        return [
            document for document in documents
            if document["id"] == self.explicit_document_id
            or (document["id"] == getattr(self, "document_id", None)
                and hasattr(self, "next_button") and not self.next_button.isHidden())
            or self.store.attention_reasons(document["id"])
        ]

    def payload(self):
        result = {**(getattr(self, "loaded_review", {}) if self.integrated else {}),
                **{key: widget.text().strip() or None for key, widget in self.inputs.items()},
                "confirmed_type": (getattr(self, "loaded_review", {}).get("confirmed_type")
                                   if self.integrated else self.kind.currentData()),
                "object_id": self.object.currentData(),
                "original_checked": self.checked.isChecked(),
                "settlement_status": getattr(self, "loaded_review", {}).get("settlement_status") if self.integrated else
                    "prepaid" if self.receipt_paid.isChecked() else None}
        if self.integrated:
            from expense_documents import parse_invoice_money, decimal_text
            result["payment_receipt_id"] = self.payment_receipt.currentData()
            net = parse_invoice_money(result.get("net_amount"))
            vat = parse_invoice_money(result.get("vat_amount"))
            gross = parse_invoice_money(result.get("gross_amount"))
            loaded_review = getattr(self, "loaded_review", {}) or {}
            original_parts = self.store.allocations(loaded_review)
            parts = []
            for row in range(self.allocations.rowCount()):
                destination, object_id = self.allocation_target(row)
                gross_amount = self.allocations.item(row, 1).text().strip() or None
                part = {"destination": destination, "object_id": object_id,
                        "gross_amount": gross_amount}
                original = self.allocations.cellWidget(row, 0).property("reviewOriginalPart")
                if original:
                    if "note" in original:
                        part["note"] = original["note"]
                    if parse_invoice_money(original.get("gross_amount")) == parse_invoice_money(gross_amount):
                        for key in ("allocation_id", "net_amount", "vat_amount", "rounding_amount"):
                            if key in original:
                                part[key] = original[key]
                    if original in original_parts and "expense_category" in original:
                        part["expense_category"] = original["expense_category"]
                category = self.allocations.cellWidget(row, 3)
                selected_category = category.currentData()
                old_category, old_source = confirmed_expense_category(
                    (original or {}).get("expense_category"), (original or {}).get("expense_category_source"),
                )
                category_chosen = category.property("categoryChosen")
                if selected_category != CATEGORY_UNCLASSIFIED and (
                    category_chosen or old_source != "user" and self.checked.isChecked()
                    or old_source == "user" and self.server_version is None
                ):
                    part.update(expense_category=selected_category, expense_category_source="user",
                                expense_category_evidence=category.toolTip())
                elif category_chosen and old_category != CATEGORY_UNCLASSIFIED:
                    part.update(expense_category=CATEGORY_UNCLASSIFIED, expense_category_source="unclassified",
                                expense_category_evidence="")
                if (original in original_parts and len(original_parts) == 1 and self.allocations.rowCount() == 1
                      and parse_invoice_money(original_parts[0].get("gross_amount"))
                          != parse_invoice_money(gross_amount)
                      and parse_invoice_money(gross_amount) == gross
                      and net is not None and vat is not None):
                    part.update(net_amount=decimal_text(net), vat_amount=decimal_text(vat),
                                rounding_amount=result.get("rounding_amount"))
                parts.append(part)
            if parts:
                result["allocations"] = parts
            elif self.object.currentData() is None:
                result["allocations"] = []
            if getattr(self, "server_version", None) is not None:
                result["server_version"] = self.server_version
        return result

    def allocation_target(self, row):
        value = self.allocations.cellWidget(row, 0).currentData()
        if isinstance(value, int):
            return "object", value
        if value == "company":
            return "company", None
        return "unselected", None

    def add_allocation(self, part=None, *, suggest_category=False):
        part = dict(part or {})
        if "rounding" in part:
            part["rounding_amount"] = part.pop("rounding")
        if part.get("orders") and not part.get("note"):
            part["note"] = ("Заказы " + ", ".join(part["orders"]))[:500]
        row = self.allocations.rowCount()
        self.allocations.insertRow(row)
        combo = ObjectPickerComboBox()
        combo.setProperty("reviewOriginalPart", part or None)
        combo.setMinimumWidth(110)
        combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        selected = part.get("object_id")
        destination = part.get("destination") or ("object" if selected is not None else "unselected")
        selected_data = "company" if destination == "company" else selected
        combo.set_object_choices(
            self.store.objects(), selected=selected_data,
            show_archived=self.show_archived_objects.isChecked(),
            placeholder=("Выберите объект или общие расходы"
                         if selected is None and not part.get("object_options")
                         else "Выберите назначение"),
            include_company=True,
        )
        def update_assignment_style():
            unselected = combo.currentData() in (None, "unselected")
            highlight = "background-color: #fff3cd; border: 1px solid #d39e00;" if unselected else ""
            combo.setStyleSheet("QComboBox { combobox-popup: 0; " + highlight + " }")
        combo.currentIndexChanged.connect(update_assignment_style)
        combo.currentIndexChanged.connect(self.update_allocation_total)
        combo.currentTextChanged.connect(lambda _text: update_assignment_style())
        update_assignment_style()
        combo.view().setAutoScroll(False)
        combo.setToolTip(combo.currentText())
        combo.currentTextChanged.connect(combo.setToolTip)
        self.allocations.setCellWidget(row, 0, combo)
        self.allocations.setItem(row, 1, QTableWidgetItem(str(part.get("gross_amount") or "")))
        remove = QPushButton("Убрать")
        def remove_row():
            for index in range(self.allocations.rowCount()):
                if self.allocations.cellWidget(index, 2) is remove:
                    self.allocations.removeRow(index)
                    break
            self.update_allocation_total()
        remove.clicked.connect(remove_row)
        self.allocations.setCellWidget(row, 2, remove)
        category = QComboBox()
        category.setStyleSheet("QComboBox { combobox-popup: 0; }")
        category.view().setAutoScroll(False)
        category.setObjectName("incoming_expense_category")
        category.setMinimumContentsLength(12)
        category.addItems(EXPENSE_CATEGORIES)
        for index in range(category.count()):
            category.setItemData(index, category.itemText(index))
        current, source = confirmed_expense_category(part.get("expense_category"), part.get("expense_category_source"))
        evidence = part.get("expense_category_evidence") or ""
        if (source != "user" and part.get("expense_category_source") == "suggested"
                and part.get("content") and part.get("expense_category") in EXPENSE_CATEGORIES[:-1]):
            current = part["expense_category"]
        elif source != "user" and suggest_category:
            base = self.store.base(self.document_id)
            current, evidence = suggest_expense_category({**base, "recognized_text": base.get("raw_text")}, part)
        category.setCurrentText(current)
        category.setProperty("categoryChosen", False)
        category.setToolTip(evidence or "Выберите категорию по содержанию оригинала.")

        def category_changed(_index):
            changed = category.currentData() != current
            category.setProperty("categoryChosen", changed or source != "user")
            category.setToolTip(
                "Категория выбрана пользователем после сверки оригинала."
                if changed else evidence or "Выберите категорию по содержанию оригинала."
            )

        category.activated.connect(category_changed)
        self.allocations.setCellWidget(row, 3, category)
        self.allocations.setRowHeight(row, max(combo.sizeHint().height(), remove.sizeHint().height(),
                                               self.allocations.fontMetrics().height() + 18) + 8)
        self.update_allocation_total()

    def _object_marker_suggestions(self):
        extraction = extract_local_document(self.store.original(self.document_id))
        from expense_highlight import preview_pages
        self._highlight_pages = preview_pages(extraction)
        page_texts = tuple((text or "").strip() for text in extraction.pages)
        self.original_page_texts = page_texts
        if not page_texts:
            raise DocumentExtractionError("В оригинале не найдены страницы для проверки маркировок.")
        page_elements = extraction.page_elements or tuple(() for _ in page_texts)
        self.original_pages = tuple(
            {
                "page": number,
                "text": text,
                "elements": page_elements[number - 1] if number <= len(page_elements) else (),
            }
            for number, text in enumerate(page_texts, 1)
        )
        marker_evidence = object_marker_evidence(page_texts)
        unreadable_pages = pages_with_insufficient_text(page_texts)
        if unreadable_pages:
            pages = ", ".join(map(str, unreadable_pages))
            return (
                marker_evidence,
                [],
                f"На страницах {pages} не удалось проверить полный текст.",
            )
        return marker_evidence, match_objects(page_texts, self.store.objects()), None

    def _single_project_total_proposal(self, proposal, marker_evidence, object_suggestions, marker_warning):
        base = self.store.base(self.document_id)
        if (marker_warning or proposal["parts"] or base.get("order_proposals")
                or base.get("document_type") not in {"invoice", "receipt"}):
            return None
        markers = {item.get("normalized") for item in marker_evidence if item.get("normalized")}
        labels = {str(item.get("label") or "").casefold().rstrip(".") for item in marker_evidence}
        project_labels = {"projektnamn", "rekvisitionsnr"}
        if (len(markers) != 1 or not labels.intersection(project_labels)
                or not labels.issubset(project_labels)):
            return None
        marker = next(item["value"] for item in marker_evidence if item.get("normalized") in markers)
        candidates = {
            item["object_id"]: item for item in object_suggestions
            if item.get("score") == 100
            and isinstance(item.get("object_id"), int)
            and object_marking_matches(marker, str(item.get("markning") or ""))
        }
        if len(candidates) != 1:
            return None
        candidate = next(iter(candidates.values()))
        if str(candidate.get("is_active", 1)).strip().casefold() in {"0", "false", "no"}:
            return None
        page_texts = getattr(self, "original_page_texts", ())
        if not page_texts or pages_with_insufficient_text(page_texts):
            return None
        fields = parse_invoice_pages(getattr(self, "original_pages", ()))
        money = {
            key: parse_invoice_money(fields.get(key))
            for key in ("net_amount", "vat_amount", "gross_amount", "rounding_amount", "amount_due")
        }
        rounding_is_explicit = money["rounding_amount"] is not None
        rounding = money["rounding_amount"] if rounding_is_explicit else Decimal("0.00")
        if (any(money[key] is None or not money[key].is_finite()
                for key in ("net_amount", "vat_amount", "gross_amount", "amount_due"))
                or rounding_is_explicit and not money["rounding_amount"].is_finite()
                or money["net_amount"] < 0 or money["vat_amount"] < 0
                or money["gross_amount"] != money["net_amount"] + money["vat_amount"]
                or money["net_amount"] + money["vat_amount"] + rounding != money["amount_due"]):
            return None
        sources = fields.get("field_sources") or {}
        for key in ("net_amount", "vat_amount"):
            if not sources.get(key) or not any(
                source.get("kind") in {"invoice_total", "fiscal_summary_total"}
                for source in sources[key]
            ):
                return None
        if rounding_is_explicit and not any(
            source.get("kind") in {"invoice_total", "fiscal_summary_total"}
            for source in sources.get("rounding_amount", [])
        ):
            return None
        if not sources.get("amount_due") or not any(
            source.get("kind") == "invoice_total" for source in sources["amount_due"]
        ):
            return None
        part = {
            "marker": marker, "object_id": candidate["object_id"],
            "object_name": candidate["name"], "object_options": [{
                "id": candidate["object_id"], "name": candidate["name"],
                "markning": candidate.get("markning") or "",
                "company": candidate.get("company") or "", "is_active": True,
            }],
            "warning": "", "net_amount": decimal_text(money["net_amount"]),
            "vat_amount": decimal_text(money["vat_amount"]),
            "before_rounding": decimal_text(money["gross_amount"]),
            "rounding": decimal_text(rounding),
            "rounding_explicit": rounding_is_explicit,
            "gross_amount": decimal_text(money["amount_due"]),
            "pages": sorted({
                int(item["page"]) for item in marker_evidence if item.get("page")
            } | {
                int(source["page"])
                for key in (
                    "net_amount", "vat_amount", "amount_due",
                    *(("rounding_amount",) if rounding_is_explicit else ()),
                )
                for source in sources.get(key, []) if source.get("page")
            }),
            "orders": [],
        }
        return {
            **proposal, "parts": [part], "warnings": [], "errors": [],
            "rounding": decimal_text(rounding),
            "rounding_explicit": rounding_is_explicit,
            "total": decimal_text(money["amount_due"]),
        }

    def _partial_marker_candidate(self, proposal, marker_evidence, object_suggestions, marker_warning):
        if (marker_warning or proposal["parts"] or self.store.card(self.document_id)
                or self.store.base(self.document_id).get("document_type") not in {"invoice", "receipt"}
                or self.store.base(self.document_id).get("order_proposals")):
            return None
        markers = {item.get("normalized") for item in marker_evidence if item.get("normalized")}
        if len(markers) != 1:
            return None
        marker = next(item["value"] for item in marker_evidence if item.get("normalized") in markers)
        candidates = {
            item["object_id"]: item for item in object_suggestions
            if item.get("score") == 100
            and isinstance(item.get("object_id"), int)
            and object_marking_matches(marker, str(item.get("markning") or ""))
        }
        if len(candidates) != 1:
            return None
        candidate = next(iter(candidates.values()))
        if str(candidate.get("is_active", 1)).strip().casefold() in {"0", "false", "no"}:
            return None
        return {
            "marker": marker,
            "object_id": candidate["object_id"],
            "name": candidate["name"],
        }

    def show_proposal(self):
        self._highlight_pages = None
        self.proposal = self.store.allocation_proposal(self.document_id)
        proposal = self.proposal
        self.full_invoice_proposal = None
        infrastructure_fee = (
            self.store.base(self.document_id).get("document_subtype") == "infrastructure_fee_decision")
        lines = ["<b>Предложение по маркировкам и позициям на страницах PDF. "
                 "Это не подтверждённое распределение.</b>"]
        try:
            marker_evidence, object_suggestions, marker_warning = self._object_marker_suggestions()
        except (
            DocumentExtractionError, ImportError, OSError, PyPdfError, ReviewError, ValueError,
        ) as error:
            lines.append(
                "<b>Маркировки объекта:</b> не удалось проверить оригинал: "
                + escape(str(error))
            )
            self.original_page_texts = ()
            self.original_pages = ()
            marker_evidence, object_suggestions, marker_warning = [], [], str(error)
        else:
            evidence_text = "; ".join(dict.fromkeys(
                f"{escape(item['value'])} — {escape(item['label'])}"
                + (f", стр. {item['page']}" if item.get("page") else "")
                for item in marker_evidence
            ))
            if marker_warning:
                lines.append(
                    "<b>Не удалось проверить все страницы:</b> "
                    + escape(marker_warning)
                    + " Кандидат не предлагается; сверьте оригинал."
                )
                if evidence_text:
                    lines.append(
                        "<b>Маркировки на читаемых страницах:</b> "
                        + evidence_text
                        + ". Сверьте их с остальными страницами."
                    )
            elif len({item["normalized"] for item in marker_evidence}) > 1:
                lines.append(
                    "<b>Найдены разные маркировки — сверьте по страницам:</b> "
                    + evidence_text
                    + ". Объект и сумма автоматически не распределены."
                )
            elif evidence_text:
                lines.append(
                    "<b>Основание маркировки:</b> " + evidence_text
                    + ". Объект и сумма автоматически не распределены."
                )
            if object_suggestions:
                lines.append("<b>Кандидаты (не назначены):</b>")
                for item in object_suggestions:
                    candidate = f"{item['name']} ({item.get('markning') or 'без маркировки'})"
                    lines.append(
                        f"{escape(candidate)} — {escape(item['reason'])}. "
                        "Объект не выбран."
                    )
            elif marker_evidence and not marker_warning:
                lines.append("Совпадение с объектами не найдено; выберите вручную.")
        complete_proposal = self._single_project_total_proposal(
            proposal, marker_evidence, object_suggestions, marker_warning)
        if complete_proposal is not None:
            proposal = complete_proposal
            self.proposal = proposal
            self.full_invoice_proposal = proposal
        partial_candidate = self._partial_marker_candidate(
            proposal, marker_evidence, object_suggestions, marker_warning)
        self.partial_proposal_candidate = partial_candidate
        for part in proposal["parts"]:
            options = ", ".join(
                f"{item['name']} ({item['markning'] or 'без маркировки'})"
                + (f" · {item['company']}" if item["company"] else "")
                + (" [Архив]" if not item.get("is_active", 1) else "")
                for item in part.get("object_options", [])
            )
            selected = next((item for item in part.get("object_options", [])
                             if item["id"] == part.get("object_id")), None)
            suggestion = (f"Подставлен: {selected['name']} — проверьте назначение."
                          if selected else
                          f"Варианты: {options}; выберите вручную."
                          if options else
                          "Выберите объект или общие расходы.")
            marker_label = part["marker"] or "Без маркировки — заказ " + ", ".join(part["orders"])
            rounding_text = (
                part["rounding"] if part.get("rounding_explicit", True)
                else "не указано в документе"
            )
            lines.append(
                f"{escape(marker_label)} — {escape(suggestion)}: "
                f"<b>{part['gross_amount']}</b>; до округления {part['before_rounding']}, "
                f"доля округления {rounding_text}; стр. {', '.join(map(str, part['pages']))}"
                + (f" — <b>{escape(part['warning'])}</b>" if part["warning"] else ""))
        if proposal["total"]:
            if infrastructure_fee:
                lines.append(
                    f"Сумма к оплате распределена без изменения исходного итога: {proposal['total']} SEK.")
            elif proposal.get("rounding_explicit") is False:
                lines.append(
                    "Округление в документе не указано; итог совпадает с нетто + НДС. "
                    f"Итог: {proposal['total']} SEK. Нетто и НДС не изменяются.")
            else:
                lines.append(f"Округление документа: {proposal['rounding']} SEK. Распределено пропорционально "
                             "суммам с НДС, остаточные эре — по наибольшим дробным долям. "
                             f"Итог: {proposal['total']} SEK. Нетто и НДС не изменяются.")
        if complete_proposal is not None:
            part = complete_proposal["parts"][0]
            rounding_text = (
                f"округление {part['rounding']} SEK" if part["rounding_explicit"]
                else "округление в документе не указано"
            )
            lines.append(
                f"<b>Проверенные итоги документа:</b> нетто {part['net_amount']} SEK; "
                f"НДС {part['vat_amount']} SEK; {rounding_text}; "
                f"к оплате {part['gross_amount']} SEK."
            )
        if partial_candidate:
            lines.append(
                f"<b>Частичное предложение:</b> маркировка «{escape(partial_candidate['marker'])}» "
                f"однозначно указывает на «{escape(partial_candidate['name'])}», но подтверждённая сумма "
                "по заказу или доле отсутствует. Кнопка заполнит только объект; укажите сумму части вручную "
                "по оригиналу. Общий итог фактуры не считается суммой этой доли.")
        lines.extend(escape(text) for text in proposal["errors"])
        self.proposal_label.setText("<br>".join(lines))
        if complete_proposal is not None:
            part = complete_proposal["parts"][0]
            marker = next(
                (item for item in marker_evidence if item.get("normalized") == part["marker"]),
                marker_evidence[0],
            )
            label = str(marker.get("label") or "").casefold().rstrip(".")
            basis = "реквизиции" if label == "rekvisitionsnr" else "маркировке"
            page = f", стр. {marker['page']}" if marker.get("page") else ""
            self.proposal_summary_label.setText(
                f"Найден объект {part['object_name']} по {basis} {marker['value']}{page}. "
                "Подтвердите, относится ли к нему вся покупка."
            )
            amount = parse_invoice_money(complete_proposal["total"])
            amount_label = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
            currency = currency_label(self.inputs["currency_code"].text().strip().upper())
            self.apply_proposal_button.setText(
                f"Вся фактура на {part['object_name']} — {amount_label} {currency} с НДС"
            )
        elif partial_candidate:
            marker = next(
                (item for item in marker_evidence
                 if item.get("normalized") == partial_candidate["marker"]),
                marker_evidence[0],
            )
            label = str(marker.get("label") or "маркировке").casefold().rstrip(".")
            basis = "реквизиции" if label == "rekvisitionsnr" else "маркировке"
            page = f", стр. {marker['page']}" if marker.get("page") else ""
            self.proposal_summary_label.setText(
                f"Найден объект {partial_candidate['name']} по {basis} "
                f"{marker['value']}{page}. Проверьте сумму доли по оригиналу."
            )
            self.apply_proposal_button.setText(
                f"Назначить строку объекту {partial_candidate['name']}"
            )
        elif marker_warning:
            self.proposal_summary_label.setText(
                "Не удалось проверить все страницы. Автоматическое распределение не предложено."
            )
            self.apply_proposal_button.setText("Заполнить форму предложением")
        elif proposal["parts"] and not proposal["errors"]:
            needs_destination = any(part.get("object_id") is None for part in proposal["parts"])
            self.proposal_summary_label.setText(
                "Суммы заказов распознаны. Заполните форму и выберите назначение для строк без объекта."
                if needs_destination else
                "Найдено распределение по позициям. Проверьте сумму и основание в подробностях.")
            self.apply_proposal_button.setText("Заполнить форму предложением")
        elif len({item.get("normalized") for item in marker_evidence
                  if item.get("normalized")}) > 1:
            self.proposal_summary_label.setText(
                "Найдено несколько маркировок. Причина остановки распределения указана в подробностях проверки."
            )
            self.apply_proposal_button.setText("Заполнить форму предложением")
        else:
            self.proposal_summary_label.setText(
                "Уверенное распределение не предложено. Проверьте оригинал и суммы."
            )
            self.apply_proposal_button.setText("Заполнить форму предложением")
        self.proposal_details_button.setChecked(False)
        full_proposal = bool(proposal["parts"]) and not proposal["errors"]
        self.apply_proposal_button.setToolTip(
            "Назначит объект этой строке, сохранив введённую сумму. Сумму доли проверьте по оригиналу; "
            "ничего не сохраняется."
            if partial_candidate else
            "Только заполнит форму данными из маркеров и позиций PDF. "
            "Проверьте результат и нажмите «Учесть как расход»; до этого ничего не сохранено.")
        self.apply_proposal_button.setEnabled(
            not self.store.card(self.document_id) and (full_proposal or partial_candidate is not None))

    def apply_proposal(self):
        from expense_documents import parse_invoice_money
        proposal = self.store.allocation_proposal(self.document_id)
        if self.store.card(self.document_id):
            QMessageBox.warning(self, "Предложение недоступно",
                                "Расход уже создан. Откройте актуальное распределение.")
            return
        if not proposal["parts"]:
            try:
                marker_evidence, object_suggestions, marker_warning = self._object_marker_suggestions()
            except (
                DocumentExtractionError, ImportError, OSError, PyPdfError, ReviewError, ValueError,
            ) as error:
                self.original_page_texts = ()
                marker_evidence, object_suggestions, marker_warning = [], [], str(error)
            complete_proposal = self._single_project_total_proposal(
                proposal, marker_evidence, object_suggestions, marker_warning)
            if complete_proposal is not None:
                proposal = complete_proposal
                self.proposal = proposal
            else:
                partial_candidate = self._partial_marker_candidate(
                    proposal, marker_evidence, object_suggestions, marker_warning)
                if partial_candidate is not None:
                    if self.partial_proposal_matches_form(partial_candidate):
                        self.status.setText(
                            "Объект уже выбран. Сумма строки сохранена; сверьте её с оригиналом. "
                            "Ничего не сохранено."
                        )
                        return
                    if self.allocations.rowCount() > 1:
                        QMessageBox.warning(
                            self, "Распределение уже разделено",
                            "Существующие строки и суммы оставлены без изменений. "
                            "Выберите объект в нужной строке вручную.",
                        )
                        return
                    if not self.allocations.rowCount():
                        self.add_allocation({
                            "object_id": partial_candidate["object_id"],
                            "gross_amount": None,
                        })
                    else:
                        combo = self.allocations.cellWidget(0, 0)
                        destination, object_id = self.allocation_target(0)
                        if destination != "unselected" and object_id != partial_candidate["object_id"]:
                            message = (
                                "Будет изменено назначение строки 1:\n"
                                f"{self._allocation_row_description(0)}\n"
                                f"Новое назначение: {partial_candidate['name']}. "
                                "Введённая сумма останется без изменений; сохранение — отдельной кнопкой."
                            )
                            if QMessageBox.question(
                                self, "Изменить назначение строки?", message,
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No,
                            ) != QMessageBox.StandardButton.Yes:
                                return
                        target_index = combo.findData(partial_candidate["object_id"])
                        if target_index < 0:
                            QMessageBox.warning(
                                self, "Объект не выбран",
                                "Предложенный объект больше не доступен. Обновите список объектов.",
                            )
                            return
                        combo.setCurrentIndex(target_index)
                    self.partial_proposal_candidate = partial_candidate
                    amount_item = self.allocations.item(0, 1)
                    amount_text = amount_item.text().strip() if amount_item else ""
                    amount_status = (
                        f"Сумма {amount_text} сохранена; проверьте, относится ли к объекту вся покупка."
                        if amount_text else
                        "Сумму части укажите вручную по оригиналу."
                    )
                    self.status.setText(
                        f"Объект выбран в форме. {amount_status} Ничего не сохранено и не учтено."
                    )
                    return
                QMessageBox.warning(
                    self, "Предложение недоступно",
                    "\n".join(proposal["errors"]) or
                    "Нет однозначной активной маркировки без конфликта страниц. "
                    "Распределите сумму вручную по оригиналу.",
                )
                return
        if proposal["errors"]:
            QMessageBox.warning(self, "Предложение недоступно", "\n".join(proposal["errors"]))
            return
        base = self.store.base(self.document_id)
        for key in ("net_amount", "vat_amount"):
            if parse_invoice_money(self.inputs[key].text()) != parse_invoice_money(base.get(key)):
                QMessageBox.warning(self, "Нужна проверка", "Нетто или НДС изменены вручную. Предложение исходного PDF не применено.")
                return
        if self.proposal_matches_form(proposal):
            for row, part in enumerate(proposal["parts"]):
                category = self.allocations.cellWidget(row, 3)
                if (category.currentData() == CATEGORY_UNCLASSIFIED and not category.property("categoryChosen")
                        and part.get("expense_category") in EXPENSE_CATEGORIES[:-1]
                        and part.get("content") and part.get("expense_category_evidence")):
                    category.setCurrentText(part["expense_category"])
                    category.setToolTip(part["expense_category_evidence"])
                    self.checked.setChecked(False)
            self.status.setText(
                "Предложение уже заполнено в форме. Проверьте объекты, суммы и категории; ничего не сохранено."
            )
            return
        total = parse_invoice_money(proposal["total"])
        current_total = parse_invoice_money(self.inputs["gross_amount"].text())
        if self.allocations.rowCount() == 1 and len(proposal["parts"]) == 1:
            amount_item = self.allocations.item(0, 1)
            row_total = parse_invoice_money(amount_item.text()) if amount_item else None
            if row_total == total:
                combo = self.allocations.cellWidget(0, 0)
                destination, object_id = self.allocation_target(0)
                target_id = proposal["parts"][0].get("object_id")
                replacing_target = destination != "unselected" and object_id != target_id
                replacing_total = current_total != total
                if replacing_target or replacing_total:
                    message = self._proposal_replacement_message(proposal)
                    if QMessageBox.question(
                        self, "Применить предложение?", message,
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                    ) != QMessageBox.StandardButton.Yes:
                        return
                target_index = combo.findData(target_id)
                if target_index < 0:
                    QMessageBox.warning(
                        self, "Объект не выбран",
                        "Предложенный объект больше не доступен. Обновите список объектов.",
                    )
                    return
                combo.setCurrentIndex(target_index)
                self.inputs["gross_amount"].setText(proposal["total"])
                self.partial_proposal_candidate = None
                self.status.setText(
                    "Объект назначен в форме; введённая сумма строки сохранена. "
                    "Нетто, НДС и округление не изменены. Ничего не сохранено."
                )
                return
        if self.allocations.rowCount() or current_total != total:
            message = self._proposal_replacement_message(proposal)
            if QMessageBox.question(
                self, "Применить предложение?", message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        self.partial_proposal_candidate = None
        self.allocations.setRowCount(0)
        for part in proposal["parts"]:
            self.add_allocation(part, suggest_category=len(proposal["parts"]) == 1)
        self.inputs["gross_amount"].setText(proposal["total"])
        self.status.setText(
            "Предложение заполнено только в форме. Проверьте объекты и суммы; ничего не сохранено. "
            "Расход появится в итогах только после «Учесть как расход».")

    def partial_proposal_matches_form(self, candidate):
        if candidate is None or self.allocations.rowCount() != 1:
            return False
        destination, object_id = self.allocation_target(0)
        return destination == "object" and object_id == candidate["object_id"]

    @staticmethod
    def _format_proposal_amount(value):
        amount = parse_invoice_money(value)
        if amount is None:
            return str(value or "не указана")
        return f"{amount:,.2f}".replace(",", " ").replace(".", ",")

    def _allocation_row_description(self, row):
        combo = self.allocations.cellWidget(row, 0)
        item = self.allocations.item(row, 1)
        amount = item.text().strip() if item else ""
        currency = self.inputs["currency_code"].text().strip().upper() or "валюта не указана"
        description = (
            f"Строка {row + 1}: {combo.currentText()} — "
            f"{self._format_proposal_amount(amount)} {currency}"
        )
        original = combo.property("reviewOriginalPart") or {}
        if original.get("expense_category"):
            description += f"; категория: {original['expense_category']}"
        if original.get("note"):
            description += f"; примечание: {original['note']}"
        return description

    def _proposal_replacement_message(self, proposal):
        currency = currency_label(self.inputs["currency_code"].text().strip().upper())
        lines = ["Будет заменено:"]
        if self.allocations.rowCount():
            lines.extend(
                self._allocation_row_description(row)
                for row in range(self.allocations.rowCount())
            )
        else:
            lines.append(
                "Строк распределения нет; итог в форме: "
                f"{self._format_proposal_amount(self.inputs['gross_amount'].text())} {currency}"
            )
        lines.append("Новый вариант:")
        for part in proposal["parts"]:
            target = part.get("object_name") or "назначение не указано"
            lines.append(
                f"{target} — {self._format_proposal_amount(part.get('gross_amount'))} {currency}"
            )
        if proposal.get("rounding_explicit") is False:
            lines.append(
                "Нетто и НДС взяты из проверенных итогов. Округление в документе не указано; "
                "расчётный остаток 0,00 не считается распознанной строкой."
            )
        else:
            lines.append(
                "Нетто, НДС и округление нового варианта взяты из проверенных итогов документа."
            )
        lines.append("Изменение останется в форме; сохранение и учёт — отдельные действия.")
        return "\n".join(lines)

    def start_split_allocation(self):
        if not self.allocations.rowCount():
            proposal = self.full_invoice_proposal or self.proposal
            parts = proposal.get("parts", []) if not proposal.get("errors") else []
            for part in parts:
                self.add_allocation(part)
            while self.allocations.rowCount() < 2:
                self.add_allocation()
        else:
            self.add_allocation()

    def proposal_matches_form(self, proposal):
        from expense_documents import parse_invoice_money
        if (self.allocations.rowCount() != len(proposal["parts"])
                or parse_invoice_money(self.inputs["gross_amount"].text())
                != parse_invoice_money(proposal["total"])):
            return False
        for row, part in enumerate(proposal["parts"]):
            destination, object_id = self.allocation_target(row)
            expected_id = part.get("object_id")
            expected_destination = "object" if expected_id is not None else "unselected"
            amount = self.allocations.item(row, 1)
            if (destination != expected_destination or object_id != expected_id or amount is None
                    or parse_invoice_money(amount.text()) != parse_invoice_money(part["gross_amount"])):
                return False
        return True

    def update_allocation_total(self, *_):
        if not self.integrated or not hasattr(self, "allocation_total"):
            return
        from decimal import Decimal
        from expense_documents import parse_invoice_money, decimal_text
        amounts = [parse_invoice_money(self.allocations.item(row, 1).text())
                   for row in range(self.allocations.rowCount()) if self.allocations.item(row, 1)]
        destinations = [self.allocation_target(row)[0] for row in range(self.allocations.rowCount())]
        total = parse_invoice_money(self.inputs["gross_amount"].text())
        split_rows = []
        for index in range(self.allocations.rowCount()):
            combo = self.allocations.cellWidget(index, 0)
            item = self.allocations.item(index, 1)
            if combo is None or item is None:
                continue
            part = dict(combo.property("reviewOriginalPart") or {})
            if parse_invoice_money(item.text()) != parse_invoice_money(part.get("gross_amount")):
                part["net_amount"] = None
            destination, object_id = self.allocation_target(index)
            split_rows.append({**part, "destination": destination, "object_id": object_id,
                               "object_name": combo.currentText()})
        proposal = getattr(self, "proposal", {}) or {}
        show_proposal = not split_rows and bool(proposal.get("parts")) and not proposal.get("errors")
        self.invoice_split.set_split(
            proposal["parts"] if show_proposal else split_rows,
            {**{key: self.inputs[key].text() for key in ("net_amount", "vat_amount", "rounding_amount", "currency_code")},
             "amount_due": self.inputs["gross_amount"].text()}, proposal=show_proposal,
        )
        if any(value is None or not value.is_finite() for value in amounts):
            self.allocation_total.setText("Проверьте суммы частей. Черновик можно сохранить.")
            return
        if any(destination not in {"object", "company"} for destination in destinations):
            self.allocation_total.setText("Выберите объект или общие расходы для каждой незаполненной части.")
            return
        allocated = sum(amounts, Decimal(0))
        currency = self.inputs["currency_code"].text().strip() or "валюта не указана"
        remaining = decimal_text(total - allocated) if total is not None else "не определён"
        self.allocation_total.setText(
            f"Сумма документа: {decimal_text(total) or 'не указана'} {currency}; "
            f"распределено: {decimal_text(allocated)}; осталось: {remaining}. "
            + ("Суммы совпадают." if total == allocated and amounts else
               "Для учёта распределите всю сумму. Можно сохранить черновик."))

    def refresh_distribution(self):
        try:
            if not self.keep_unsaved():
                return
            refresh = getattr(self.store.host, "refresh_incoming_register", None)
            if refresh is None:
                raise ReviewError("Обновите обычный реестр и откройте карточку заново.")
            refresh()
            self.select_document()
        except (ReviewError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Распределение не обновлено", str(error))

    def choose_amount(self):
        value = self.amount_choices.currentData()
        if value is not None:
            self.inputs["gross_amount"].setText(value)
            partial_object_selected = (
                self.partial_proposal_candidate is not None
                and self.allocations.rowCount() == 1
                and self.allocation_target(0) == (
                    "object", self.partial_proposal_candidate["object_id"])
            )
            if (self.integrated and self.allocations.rowCount() == 1
                    and not self.allocations.item(0, 1).text().strip()
                    and not partial_object_selected):
                self.allocations.item(0, 1).setText(value)

    def set_action(self, action):
        previous_revision = getattr(self, "revision", None)
        previous_loaded = getattr(self, "loaded_payload", None)
        if action in ("ignore", "later") and not self.keep_unsaved():
            return
        previous_action = self.store.action(self.document_id)[1] if self.integrated else None
        try:
            self.action_revision = self.store.set_action(self.document_id, action, self.action_revision)
        except (ReviewError, OSError, sqlite3.Error) as error:
            if self.revision == previous_revision and previous_loaded is not None:
                self.loaded_payload = previous_loaded
            QMessageBox.warning(self, "Статус не изменён", str(error))
            return
        # Status changes do not parse, save, or discard visible financial edits.
        self.update_action_controls()
        self.refresh_document_labels()
        document_type = self.store.base(self.document_id).get("document_type")
        labels = {
            "ignore": ("Подтверждение заказа — не учитывать; PDF сохранён, расход не создан"
                       if document_type == "order_confirmation"
                       else "Не учитывать — PDF сохранён, расход не создан"),
            "later": "Разобрать позже — PDF сохранён, расход не создан",
        }
        label = ("Документ восстановлен. Проверьте тип и данные; расход ещё не создан."
                 if action == "expense" and previous_action == "ignore" else
                 "Проверьте данные и распределите сумму по объектам. Номер и НДС необязательны."
                 if action == "expense" else labels[action])
        self.status.setText(label)
        desktop_theme.apply_style(self.status, "")
        refresh = getattr(self.store.host, "incoming_review_changed", None)
        if refresh:
            refresh()
        if action in ("ignore", "later"):
            self.advance_document()
        else:
            self.reload_documents()

    def update_action_controls(self):
        if not self.integrated or self.document_id is None:
            return
        self.action_revision, action = self.store.action(self.document_id)
        card = self.store.card(self.document_id)
        is_payment_receipt = self.store.payment_receipt_parent(self.document_id) is not None
        self.financial_panel.setVisible(True)
        self.save_button.setVisible(not is_payment_receipt and (card is None or self.server_version is not None))
        self.ignore_button.setEnabled(card is None and not is_payment_receipt)
        self.restore_button.setVisible(action == "ignore" and card is None)
        self.restore_button.setEnabled(action == "ignore" and card is None)
        self.later_button.setEnabled(card is None and not is_payment_receipt)
        document_type = current_classification(self.store.base(self.document_id)).get("document_type")
        self.transfer_button.setEnabled(
            card is None and not is_payment_receipt and self.original_available
            and document_type in {"invoice", "receipt", "tax_decision"})
        self.reassign_button.setEnabled(card is not None and not is_payment_receipt)

    @staticmethod
    def type_label(document_type, base):
        if (document_type == "tax_decision"
                and base.get("document_subtype") == "infrastructure_fee_decision"):
            return "Решение об инфраструктурном сборе"
        return TYPES.get(document_type, document_type)

    def update_field_labels(self, base=None):
        base = base or {}
        infrastructure_fee = base.get("document_subtype") == "infrastructure_fee_decision"
        for key, label_widget in self.field_labels.items():
            label = LABELS[key]
            if self.integrated and key == "gross_amount":
                label = "Итог документа" if base.get("prepaid") else "Сумма к оплате по документу"
            if self.integrated and key == "supplier_name":
                label = "Поставщик / организация / получатель сбора"
            if self.integrated and key in ("invoice_number", "vat_amount", "net_amount"):
                label += " (если указан)"
            if infrastructure_fee and key == "gross_amount":
                label = "Сумма к оплате"
            elif infrastructure_fee and key == "supplier_name":
                label = "Эмитент / поставщик"
            label_widget.setText(label + ":")
        if self.integrated and hasattr(self, "allocations"):
            amount_label = "Сумма к оплате" if infrastructure_fee else "Сумма с НДС"
            self.allocations.setHorizontalHeaderLabels(["Назначение", amount_label, "", "Категория"])

    def document_label(self, document_id):
        revision, fields = (self.store.current_review(document_id) if self.integrated
                     else self.store.latest(document_id))
        base = self.store.base(document_id)
        source = self.store.conn.execute("SELECT source_json FROM documents WHERE id=?",
                                         (document_id,)).fetchone()
        source_data = json.loads(source["source_json"]) if source else {}
        sources = source_data.get("sources") or []
        filename = sources[0].get("filename") if sources and isinstance(sources[0], dict) else None
        reason = self.store.exclusion_reason(document_id) if self.integrated else None
        supplier = (fields.get("supplier_name") if fields.get("supplier_name") not in (None, "", "UNKNOWN") else None)
        supplier = (supplier
                    or (filename if reason else None)
                    or "Поставщик не распознан")
        date = (fields.get("document_date") if fields.get("document_date") not in (None, "", "UNKNOWN")
                else "Дата не распознана")
        number = fields.get("invoice_number") or "номер не указан"
        amount = fields.get("gross_amount")
        if self.integrated and fields.get("currency_code") in (None, "", "UNKNOWN"):
            fields = self.store.currency_evidence(document_id, revision, fields) or fields
        total = (f"{amount} {currency_label(fields.get('currency_code'))}".strip()
                 if amount not in (None, "") else "Сумма не определена — нужна проверка")
        document_type = fields.get("confirmed_type") or base.get("document_type") or "Тип не установлен"
        document_type = self.type_label(document_type, base)
        status = ("; ".join(self.store.attention_reasons(document_id))
                  or self.store.accounting_status(document_id)[0] if self.integrated
                  else "Требует проверки")
        if self.integrated:
            accounting_status, accounted = self.store.accounting_status(document_id)
            if accounted and accounting_status not in status:
                status += "; " + accounting_status
        if reason:
            status = (f"Исключён — {document_type}, не учитывать"
                      if base.get("document_type") == "order_confirmation"
                      else f"Исключён — {reason}")
        origin = " · Fortnox" if any(isinstance(s, dict) and s.get("source") == "Fortnox" for s in sources) else ""
        return f"№{document_id}{origin} — {supplier} — {document_type} — {date} — {number} — {total} — {status}"

    def update_queue_summary(self):
        from expense_documents import decimal_text, parse_invoice_money
        totals = {}
        incomplete = False
        count = 0
        for doc in self.store.documents():
            document_id = doc["id"]
            if not self.store.attention_reasons(document_id):
                continue
            count += 1
            revision, fields = self.store.current_review(document_id)
            amount = parse_invoice_money(fields.get("gross_amount"))
            currency = fields.get("currency_code")
            if currency in (None, "", "UNKNOWN"):
                currency = self.store.currency_evidence(document_id, revision, fields).get("currency_code")
            if amount is None or not amount.is_finite() or currency in (None, "", "UNKNOWN"):
                incomplete = True
            else:
                totals[currency] = totals.get(currency, Decimal(0)) + amount
        amounts = "; ".join(f"{decimal_text(value)} {currency}"
                            for currency, value in sorted(totals.items()))
        self.queue_summary.setText(
            f"Требуют внимания: {count}. Суммы документов: {amounts or 'нет известных сумм'}"
            + ("; итог неполный" if incomplete else "") + ".")

    def refresh_document_labels(self, *, server_changed=False):
        token = (self.store.conn.total_changes, self.store.conn.execute("PRAGMA data_version").fetchone()[0])
        if token == self._label_token and not server_changed:
            return
        signatures = self._label_signatures
        if token != self._label_token:
            signatures = {row[0]: tuple(row[1:]) for row in self.store.conn.execute("""
                SELECT d.id,d.base_json,
                  (SELECT MAX(revision) FROM revisions WHERE document_id=d.id),
                  (SELECT payload_json FROM register WHERE document_id=d.id)
                FROM documents d ORDER BY d.id
            """)}
            if self.integrated:
                actions = dict(self.store.conn.execute(
                    "SELECT document_id,MAX(revision) FROM document_actions GROUP BY document_id"))
                deliveries = dict(self.store.conn.execute("SELECT document_id,state FROM deliveries"))
                signatures = {key: (*value, actions.get(key), deliveries.get(key))
                              for key, value in signatures.items()}
        self.selector.blockSignals(True)
        try:
            for index in range(self.selector.count()):
                document_id = self.selector.itemData(index)
                signature = signatures.get(document_id)
                card_changed = server_changed and signature is not None and signature[2] is not None
                if signature == self._label_signatures.get(document_id) and not card_changed:
                    continue
                label = self.document_label(document_id)
                if self.selector.itemText(index) != label:
                    self.selector.setItemText(index, label)
                if self.integrated:
                    _, green = self.store.accounting_status(document_id)
                    excluded = self.store.action(document_id)[1] == "ignore"
                    color = QColor("#b9efc6") if green else QColor("#e5e7eb") if excluded else None
                    if self.selector.itemData(index, Qt.ItemDataRole.BackgroundRole) != color:
                        self.selector.setItemData(index, color, Qt.ItemDataRole.BackgroundRole)
                    foreground = (QColor("#12351f") if green else
                                  QColor("#6b7280") if excluded else None)
                    if self.selector.itemData(index, Qt.ItemDataRole.ForegroundRole) != foreground:
                        self.selector.setItemData(index, foreground, Qt.ItemDataRole.ForegroundRole)
                self._label_signatures[document_id] = signature
            self._label_token = token
        finally:
            self.selector.blockSignals(False)
        if self.integrated:
            self.update_queue_summary()

    def reload_documents(self, document_id=None):
        if document_id is not None:
            self.explicit_document_id = document_id
        dirty = (self.document_id is not None and hasattr(self, "loaded_payload")
                 and self.payload() != self.loaded_payload)
        self.selector.blockSignals(True)
        selected = self.selector.currentData()
        try:
            documents = self._visible_documents()
        except (ReviewError, OSError, sqlite3.Error, ValueError) as error:
            self.selector.blockSignals(False)
            QMessageBox.warning(self, "Не удалось загрузить входящие", str(error))
            self.status.setText(f"Ошибка загрузки входящих: {error}")
            return False
        if dirty and selected is not None and all(doc["id"] != selected for doc in documents):
            documents.append({"id": selected})
        visible = {doc["id"] for doc in documents}
        self.selector.clear()
        for doc in documents:
            self.selector.addItem("", doc["id"])
        self._label_token = None
        self._label_signatures = {}
        preferred = document_id if document_id in visible else selected
        self.selector.setCurrentIndex(self.selector.findData(preferred))
        self.selector.blockSignals(False)
        if not dirty:
            self.select_document()
        self.refresh_document_labels()
        return True

    def refresh_server_review(self):
        self.refresh_objects()
        if self.document_id is not None and self.payload() == self.loaded_payload:
            revision, payload = self.store.current_review(self.document_id)
            hint_changed = False
            if self.integrated and revision == 0:
                evidence = self.store.currency_evidence(self.document_id, revision, payload)
                hint_changed = review_currency(evidence, cached_invoices(self.store.host)) != self.currency_suggestion
            if revision != self.revision or payload != self.loaded_review or hint_changed:
                offer_next = not self.next_button.isHidden()
                self.select_document()
                if offer_next:
                    self.next_button.show()
        visible = [doc["id"] for doc in self._visible_documents()]
        selected = self.document_id
        dirty = selected is not None and self.payload() != self.loaded_payload
        if dirty and selected not in visible:
            visible.append(selected)
        if visible != [self.selector.itemData(i) for i in range(self.selector.count())]:
            self.reload_documents()
        self.refresh_document_labels(server_changed=True)

    def refresh_objects(self):
        selected = self.object.currentData()
        objects = self.store.objects()
        self.object.set_object_choices(
            objects, selected=selected, show_archived=self.show_archived_objects.isChecked(),
            placeholder="Обязательно выберите объект",
        )
        for row in range(self.allocations.rowCount() if self.integrated else 0):
            combo = self.allocations.cellWidget(row, 0)
            if isinstance(combo, ObjectPickerComboBox):
                combo.set_object_choices(
                    objects, selected=combo.currentData(),
                    show_archived=self.show_archived_objects.isChecked(),
                    placeholder="Выберите назначение", include_company=True,
                )

    def reassign_object(self):
        objects = self.store.objects()
        _, payload = self.store.current_review(self.document_id)
        allocations = self.store.allocations(payload)
        selected = allocations[0].get("object_id") if len(allocations) == 1 else None
        dialog = QDialog(self)
        dialog.setWindowTitle("Изменение привязки")
        layout = QVBoxLayout(dialog)
        picker = ObjectPickerComboBox(dialog)
        picker.set_object_choices(
            objects, selected=selected, placeholder="Выберите объект",
        )
        layout.addWidget(picker)
        show_archived = QCheckBox("Показать архивные", dialog)
        layout.addWidget(show_archived)
        show_archived.toggled.connect(
            lambda checked: picker.set_object_choices(
                objects, selected=picker.currentData(), show_archived=checked,
                placeholder="Выберите объект",
            )
        )
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=dialog,
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        object_id = picker.currentData()
        if not isinstance(object_id, int):
            QMessageBox.warning(self, "Объект не изменён", "Выберите объект.")
            return
        try:
            self.store.reassign(self.document_id, object_id, self.revision)
        except (ReviewError, OSError, sqlite3.Error, ValueError) as error:
            QMessageBox.warning(self, "Объект не изменён", str(error))
            return
        self.select_document()
        self.status.setText("Изменение объекта сохранено в очереди. Обновляется та же карточка, не новый расход.")

    def update_origins(self):
        if getattr(self, "document_id", None) is None:
            return
        provenance = self.store.provenance(self.document_id, self.payload())
        for key, label in self.origins.items():
            label.setText(provenance[key])
        if self.integrated:
            suggestion = getattr(self, "currency_suggestion", None)
            active = suggestion is not None and self.inputs["currency_code"].text() == suggestion[0]
            label = self.origins["currency_code"]
            if active:
                label.setText(suggestion[1])
            label.setVisible(active)

    def select_document(self):
        if self.integrated:
            self.next_button.hide()
        self.partial_proposal_candidate = None
        self.document_id = self.selector.currentData()
        if self.document_id is None:
            self.update_field_labels()
            if self.gallery is not None:
                self.preview_layout.removeWidget(self.gallery)
                self.gallery.hide()
                self.gallery.close()
                self.gallery.deleteLater()
                self.gallery = None
            self.preview_document_id = None
            self.empty_state.setText(
                "Нет необработанных документов. Включите фильтр «Все документы», "
                "чтобы просмотреть учтённые и исключённые."
                if self.integrated and self.selector.count() == 0 else
                "Выберите документ в списке. Предпросмотр появится после выбора."
            )
            self.empty_state.show()
            self.classification.setText("Документ не выбран.")
            self.order_number_label.clear()
            for field in self.inputs.values():
                field.blockSignals(True)
                field.clear()
                field.blockSignals(False)
            self.save_button.setEnabled(False)
            self.transfer_button.setEnabled(False)
            self.financial_panel.hide()
            if self.integrated:
                self.rerecognition_button.setEnabled(False)
                for button in (self.ignore_button, self.later_button, self.expense_button):
                    button.setEnabled(False)
            self.status.setText(self.empty_state.text())
            return
        self.empty_state.hide()
        self.financial_panel.show()
        for key in self._validation_styles:
            self._clear_validation_field(key)
        self.checked.setStyleSheet("")
        self.revision, payload = (self.store.current_review(self.document_id) if self.integrated
                                  else self.store.latest(self.document_id))
        self.loaded_review = payload
        self.server_version = payload.get("server_version")
        card = self.store.card(self.document_id)
        base = current_classification(self.store.base(self.document_id))
        self.currency_suggestion = None
        if self.integrated and card is None and self.revision == 0:
            evidence = self.store.currency_evidence(self.document_id, self.revision, payload)
            self.currency_suggestion = review_currency(evidence, cached_invoices(self.store.host))
        self.update_field_labels(base)
        order_number = base.get("order_number")
        self.order_number_label.setText(
            f"Номер заказа (не номер фактуры/чека): {order_number}" if order_number else "")
        self.order_number_label.setVisible(bool(order_number))
        if self.integrated:
            self.ignore_button.setText(
                "Подтверждение заказа — не учитывать"
                if base.get("document_type") == "order_confirmation"
                else "Не учитывать — не фактура"
            )
        for key, field in self.inputs.items():
            field.blockSignals(True)
            value = self.currency_suggestion[0] if key == "currency_code" and self.currency_suggestion else payload.get(key)
            field.setText(str(value) if value not in (None, "UNKNOWN") else "")
            field.blockSignals(False)
        self.kind.setCurrentIndex(max(0, self.kind.findData(payload.get("confirmed_type"))))
        self.object.set_object_choices(
            self.store.objects(), selected=payload.get("object_id"),
            show_archived=self.show_archived_objects.isChecked(),
            placeholder="Обязательно выберите объект",
        )
        if self.integrated:
            receipt_id = payload.get("payment_receipt_id")
            paid_balance = parse_invoice_money(base.get("amount_due")) if base.get("prepaid") else None
            self.payment_balance.setText(
                f"Остаток к оплате по оригиналу: {decimal_text(paid_balance)} {currency_label(self.inputs['currency_code'].text())}"
                if paid_balance is not None else ""
            )
            self.payment_balance.setVisible(paid_balance is not None)
            candidates = self.store.payment_receipt_candidates(self.document_id, payload)
            if receipt_id is not None and receipt_id not in candidates:
                candidates.append(receipt_id)
            self.payment_receipt.clear()
            self.payment_receipt.addItem("Выберите чек, если он подтверждает оплату этой фактуры", None)
            for candidate in candidates:
                receipt = self.store.base(candidate)
                self.payment_receipt.addItem(
                    f"Чек №{candidate} · {receipt.get('supplier_name')} · "
                    f"{receipt.get('gross_amount')} {currency_label(receipt.get('currency_code'))}", candidate,
                )
            self.payment_receipt.setCurrentIndex(max(0, self.payment_receipt.findData(receipt_id)))
            self.payment_receipt.setVisible(bool(candidates))
            self.payment_receipt.setEnabled(card is None)
            self.payment_receipt_open.setVisible(bool(candidates))
            self.allocations.setRowCount(0)
            parts = self.store.allocations(payload)
            for part in parts:
                self.add_allocation(part, suggest_category=not card and not payload.get("original_checked") and len(parts) == 1)
            self.show_proposal()
            document_total = parse_invoice_money(payload.get("gross_amount"))
            if (not parts and not card and self.revision == 0 and not self.proposal["errors"]
                    and self.proposal["parts"] and all(part.get("object_id") is not None for part in self.proposal["parts"])
                    and document_total is not None
                    and sum((parse_invoice_money(part.get("gross_amount")) or Decimal(0)
                             for part in self.proposal["parts"]), Decimal(0)) == document_total):
                parts = self.proposal["parts"]
                for part in parts:
                    self.add_allocation(part, suggest_category=len(parts) == 1)
            if not parts and not self.proposal["parts"]:
                self.add_allocation({"gross_amount": payload.get("gross_amount")}, suggest_category=not card)
            self.update_allocation_total()
        self.checked.setChecked(payload.get("original_checked") is True)
        self.amount_choices.blockSignals(True)
        self.amount_choices.clear()
        if self.integrated:
            candidates = self.store.cost_fields(self.document_id).get("amount_candidates") or []
            self.amount_label.setVisible(bool(candidates))
            self.amount_choices.setVisible(bool(candidates))
            self.amount_choices.addItem("Не выбрано — сверьте суммы в оригинале", None)
            for candidate in candidates:
                context = "; ".join(f"стр. {item['page']}: {item['text']}"
                                    for item in candidate["evidence"])
                self.amount_choices.addItem(f"{candidate['amount']} — {context}", candidate["amount"])
                self.amount_choices.setItemData(
                    self.amount_choices.count() - 1, context, Qt.ItemDataRole.ToolTipRole,
                )
            self.amount_choices.setCurrentIndex(max(0, self.amount_choices.findData(payload.get("gross_amount"))))
            self.amount_choices.setEnabled(self.store.card(self.document_id) is None)
        self.amount_choices.blockSignals(False)
        self.receipt_paid.setChecked(payload.get("settlement_status") == "prepaid")
        kind = base.get("document_type")
        self.receipt_paid.setVisible(kind == "receipt" and not self.integrated)
        self.classification.setText(
            f"Предполагаемый тип: {self.type_label(kind, base)}. "
            "Он не считается подтверждённым до вашего выбора.\n" +
            ("НАПОМИНАНИЕ: это не новая покупка. Нужна исходная фактура и сверка уже учтённого расхода."
             if base.get("suggested_document_type") == "payment_reminder"
             else "Чек: номер фактуры не обязателен; оплата не влияет на учёт расхода."
             if kind == "receipt" else
             "Объект всегда выбирается вручную; коды проектов в PDF не означают выбор объекта."))
        if self.integrated:
            self.classification.setText(
                f"Предполагаемый тип: {self.type_label(kind, base)}. Это подсказка распознавания, не подтверждение типа.\n"
                + ("Напоминание не является новым расходом — выберите статус без финансовых полей."
                   if base.get("suggested_document_type") == "payment_reminder"
                   else "Сверьте оригинал, дату, поставщика и суммы. Назначьте каждую часть общим расходам фирмы или объекту."))
            if len(candidates) > 1 and payload.get("gross_amount") is None:
                self.classification.setText(self.classification.text()
                                            + "\nНайдено несколько сумм: выберите подходящую по подписи и странице оригинала.")
            if payload.get("gross_amount") in (None, ""):
                self.classification.setText(self.classification.text()
                                            + "\nСумма не определена — нужна проверка")
            conflict_labels = {"document_type": "Тип документа", **LABELS}
            conflict_lines = []
            for conflict in base.get("recognition_conflicts") or []:
                field = conflict.get("field")
                label = conflict_labels.get(field, field)
                current = conflict.get("current")
                recognized = conflict.get("recognized")
                if field == "document_type":
                    current = self.type_label(current, base)
                    recognized = self.type_label(recognized, base)
                conflict_lines.append(
                    f"{label}: сохранено «{current}», распознано «{recognized}»."
                )
            if conflict_lines:
                self.classification.setText(
                    self.classification.text() + "\nПовторное распознавание нашло отличия: "
                    + " ".join(conflict_lines)
                    + " Существующие значения не изменены; сверьте оригинал."
                )
            recognition_reasons = list(dict.fromkeys(
                str(reason) for reason in base.get("review_reasons") or [] if reason))
            if recognition_reasons:
                self.classification.setText(
                    self.classification.text() + "\nПроверка распознавания: "
                    + " ".join(recognition_reasons)
                )
        recipient = base.get("recipient_name")
        if recipient:
            self.classification.setText(
                self.classification.text() + f"\nПолучатель: {recipient}")
        if self.gallery and self.preview_document_id != self.document_id:
            self.gallery.hide()
            self.preview_layout.removeWidget(self.gallery)
            self.gallery.close()
            self.gallery.deleteLater()
            self.gallery = None
        self.original_available = self.gallery is not None
        self.original_error = None
        if self.gallery is None:
            try:
                path = self.store.original(self.document_id)
                self.gallery = DocumentGalleryDialog([path], "Исходный PDF", self, compact=self.integrated)
                self.gallery.setWindowFlags(Qt.WindowType.Widget)
                self.preview_layout.addWidget(self.gallery)
                self.preview_document_id = self.document_id
                self.gallery.show()
                self.original_available = True
            except (ReviewError, OSError, ValueError) as error:
                self.original_error = f"Оригинал недоступен; перенос запрещён: {error}"
                self.status.setText(self.original_error)
        if self.gallery is not None:
            from expense_highlight import AmountHighlight
            pages = getattr(self, "_highlight_pages", None)
            sources = base.get("field_sources")
            if hasattr(self.gallery, "amount_highlight"):
                self.gallery.amount_highlight.reset(pages, sources)
            else:
                self.gallery.amount_highlight = AmountHighlight(
                    self.gallery, self.inputs, [path], pages, sources)
        if self.integrated:
            self.rerecognition_button.setEnabled(self.original_available)
        editable = card is None or self.integrated and self.server_version is not None
        for field in self.inputs.values():
            field.setReadOnly(not editable)
        if self.integrated:
            self.allocations.setEnabled(editable)
            self.add_allocation_button.setEnabled(editable)
            self.financial_panel.setVisible(True)
        self.object.setEnabled(card is None)
        self.checked.setEnabled(editable)
        self.receipt_paid.setEnabled(card is None)
        self.transfer_button.setEnabled(
            (kind in ("invoice", "receipt") or self.integrated and kind == "unclassified"
             and base.get("suggested_document_type") != "payment_reminder")
            and self.original_available and card is None)
        self.save_button.setEnabled(editable)
        self.save_button.setText(
            "Сохранить изменения существующего расхода" if card and self.integrated else
            "Сохранить черновик — не включать в расходы" if self.integrated else
            "Сохранить исправления — без расхода")
        self.kind.setEnabled(card is None and (kind in ("invoice", "receipt") or self.integrated))
        history = self.store.history(self.document_id)
        self.history.setPlainText("\n".join(
            f"Версия {row['revision']} · {row['created_at']}\n{row['changes_json']}" for row in history))
        if self.original_available:
            self.status.setText(f"Версия {self.revision}. " +
                                ((f"Подтверждение №{card['id']} сохранено. Доставка — отдельная очередь; доступен повтор передачи."
                                  if self.integrated else f"Уже перенесено: карточка №{card['id']}. Повтор не создаётся.")
                                                 if card else "Исправления сохраняются отдельно. Расход пока не создан."))
        self.update_origins()
        self.loaded_payload = self.payload()
        self.loaded_index = self.selector.currentIndex()
        if self.integrated:
            text, green = self.store.accounting_status(self.document_id)
            if payload.get("conflict_revision") is not None:
                text += "\nОткрыто распределение с сервера. Внесите правку и сохраните изменения."
            self.status.setText(text)
            desktop_theme.apply_style(self.status, "background:#1c4532;color:#68d391;padding:6px" if green else "")
            self.update_action_controls()
            if self.original_error:
                self.status.setText(self.original_error)
        self.refresh_document_labels()

    def preview_rerecognition(self):
        if not self.integrated or self.document_id is None or getattr(self, "_recognition_running", False):
            return
        if self.payload() != self.loaded_payload:
            QMessageBox.warning(
                self, "Сначала сохраните исправления",
                "В форме есть несохранённые изменения. Сохраните или отмените их перед повторным разбором.",
            )
            return

        document_id = self.document_id
        try:
            preview_revision, preview_payload = self.store.latest(document_id)
            preview_base = self.store.base(document_id)
            original = self.store.original(document_id)
        except (ReviewError, OSError, sqlite3.Error, ValueError):
            QMessageBox.warning(self, "Повторный разбор не выполнен",
                                "Не удалось прочитать черновик или оригинал.")
            return

        self._recognition_running = True
        self.rerecognition_button.setEnabled(False)
        try:
            result = recognize_review_originals(self, [original])
        finally:
            self._recognition_running = False
            self.rerecognition_button.setEnabled(self.original_available)
        if self.document_id != document_id or self.payload() != self.loaded_payload:
            return
        if not result or result.get("errors") or result.get("state") == "failed":
            QMessageBox.warning(
                self, "Повторный разбор не выполнен",
                "Не удалось распознать оригинал. Прежние поля черновика сохранены.",
            )
            return

        recognized = result.get("fields") or {}
        labels = {
            **LABELS,
            "document_type": "Тип документа",
            "recipient_name": "Получатель",
            "supplier_org_number": "Регистрационный номер поставщика",
            "supplier_vat_number": "Номер НДС поставщика",
        }
        comparison_keys = tuple(dict.fromkeys((
            *LABELS, "document_type", "recipient_name",
            "supplier_org_number", "supplier_vat_number",
        )))
        base = current_classification(preview_base)
        changes = []
        for key in comparison_keys:
            old_value = (preview_payload.get(key) if key in EDITABLE else base.get(key))
            new_value = recognized.get(key)
            if old_value == new_value or new_value in (None, "", "UNKNOWN"):
                continue
            old_text = "не распознано" if old_value in (None, "", "UNKNOWN") else str(old_value)
            new_text = str(new_value)
            evidence = (recognized.get("field_sources") or {}).get(key) or []

            def format_source(source):
                pages = list(dict.fromkeys(
                    str(item["page"])
                    for item in (source, *(source.get("sources") or []))
                    if item.get("page") not in (None, "")
                ))
                detail = source.get("text") or {
                    "net_plus_vat": "нетто + НДС",
                    "invoice_total_minus_net_and_vat": "итог фактуры минус нетто и НДС",
                }.get(source.get("operation"), source.get("operation") or source.get("kind"))
                snippet = " ".join(str(detail or "").split())
                if len(snippet) > 120:
                    snippet = snippet[:117] + "..."
                return f"{'стр. ' + ', '.join(pages) + ': ' if pages else ''}{snippet}"

            evidence_text = "; ".join(format_source(source) for source in evidence[:2])
            line = f"{labels.get(key, key)}: «{old_text}» → «{new_text}»"
            if evidence_text:
                line += f" ({evidence_text})"
            changes.append(line)
        orders = recognized.get("order_proposals") or []
        if (orders and not recognized.get("order_proposal_warnings")
                and all(order.get("vat_items") and not order.get("ambiguous") for order in orders)
                and orders != base.get("order_proposals")):
            changes.append(f"Обновлена разбивка по заказам из оригинала ({len(orders)}).")
        if not changes:
            QMessageBox.information(
                self, "Повторный разбор",
                "Отличий не найдено. Черновик и расход не изменены.",
            )
            return

        payload = preview_payload
        manual_sources = any(
            source.get("kind") == "manual"
            for sources in (preview_base.get("field_sources") or {}).values()
            for source in sources
        )
        can_update = (
            preview_revision == 0
            and self.store.card(self.document_id) is None
            and not self.store.allocations(payload)
            and payload.get("confirmed_type") in (None, "")
            and payload.get("original_checked") is not True
            and not manual_sources
        )
        message = "\n".join(changes)
        if not can_update:
            QMessageBox.information(
                self, "Результат повторного разбора",
                message + "\n\nПоказаны только отличия. Черновик содержит ручную проверку, "
                "распределение или подтверждение; автоматическое обновление не выполнено.",
            )
            return

        answer = QMessageBox.question(
            self, "Обновить поля черновика?",
            message + "\n\nОбновить найденные автоматически распознанные поля? "
            "Ненайденные значения останутся без изменений. Расход не создаётся и не подтверждается.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.store.record_recognition(
                document_id, result, replace_automatic=True,
                expected_revision=preview_revision,
                expected_payload=preview_payload,
                expected_base=preview_base,
            )
        except (ReviewError, OSError, sqlite3.Error, ValueError) as error:
            QMessageBox.warning(self, "Черновик не обновлён", str(error))
            return
        self.select_document()
        QMessageBox.information(
            self, "Черновик обновлён",
            "Автоматически распознанные поля обновлены. Расход не создан и не подтверждён; "
            "сверьте оригинал перед дальнейшими действиями.",
        )

    def keep_unsaved(self):
        if getattr(self, "document_id", None) is None:
            return True
        if not hasattr(self, "loaded_payload") or self.payload() == self.loaded_payload:
            return True

        answer = QMessageBox.question(
            self, "Несохранённые исправления", "Сохранить изменения черновика перед выходом из него?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard |
            QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Save)
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Save:
            try:
                self.revision = self.store.save(self.document_id, self.payload(), self.revision)
                self.loaded_payload = self.payload()
            except (ReviewError, OSError, sqlite3.Error) as error:
                QMessageBox.warning(self, "Исправления не сохранены", str(error))
                return False
        else:
            self.loaded_payload = self.payload()
        return True

    def advance_document(self):
        previous = self.document_id
        self.explicit_document_id = None
        if not self.reload_documents():
            return
        for index in range(self.selector.count()):
            document_id = self.selector.itemData(index)
            if document_id != previous and self.store.action(document_id)[1] != "later":
                self.selector.setCurrentIndex(index)
                return
        self.selector.setCurrentIndex(-1)
        if any(self.store.action(self.selector.itemData(index))[1] == "later"
               for index in range(self.selector.count())):
            self.status.setText("Новых документов больше нет. Отложенные доступны в списке.")
        elif self.selector.count():
            self.status.setText("Других документов для обработки нет. Проверяйте статус передачи в списке.")
        else:
            self.status.setText("Очередь завершена. Учтённые документы доступны через фильтр.")

    def change_document(self):
        if not self.keep_unsaved():
            self.selector.blockSignals(True)
            self.selector.setCurrentIndex(self.loaded_index)
            self.selector.blockSignals(False)
            return
        self.select_document()

    def save_edits(self):
        try:
            self.revision = self.store.save(self.document_id, self.payload(), self.revision)
        except (ReviewError, OSError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Исправления не сохранены", str(error))
            return False
        self.select_document()
        self.status.setText("Изменения той же карточки поставлены в очередь; при конфликте требуется сверка."
                            if self.integrated and self.store.card(self.document_id)
                            else f"Версия {self.revision} сохранена отдельно. Расход не создан.")
        if self.integrated:
            refresh = getattr(self.store.host, "incoming_review_changed", None)
            if refresh:
                refresh()
        return True

    def _clear_validation_field(self, key):
        field = self.inputs.get(key)
        if field is not None:
            field.setStyleSheet(self._validation_styles.get(key, ""))

    def _focus_validation_error(self, problems):
        for key in self._validation_styles:
            self._clear_validation_field(key)
        self.checked.setStyleSheet("")
        problem_text = "\n".join(problems)
        field_prompts = {
            "supplier_name": ("Укажите поставщика",),
            "document_date": ("Укажите дату документа", "Укажите корректную дату документа"),
            "gross_amount": ("Укажите сумму расхода", "положительную сумму расхода"),
            "currency_code": ("Выберите валюту",),
        }
        invalid_fields = []
        for key, prompts in field_prompts.items():
            if any(prompt in problem_text for prompt in prompts):
                field = self.inputs[key]
                field.setStyleSheet(self._validation_styles[key] + "\nQLineEdit { border: 2px solid #c53030; }")
                invalid_fields.append(field)
        if "Подтвердите сверку оригинала" in problem_text:
            self.checked.setStyleSheet("QCheckBox { border: 2px solid #c53030; padding: 3px; }")
        if invalid_fields:
            field = invalid_fields[0]
            self.financial_panel.ensureWidgetVisible(field)
            field.setFocus()
            field.selectAll()
        elif "Подтвердите сверку оригинала" in problem_text:
            self.financial_panel.ensureWidgetVisible(self.checked)
            self.checked.setFocus()

    def confirm_transfer(self):
        payload = self.payload()
        if self.integrated and self.store.card(self.document_id) is None:
            payload = self.store.merge_matching_allocations(payload)
        problems = self.store.issues(self.document_id, payload)
        if problems:
            QMessageBox.warning(self, "Перенос запрещён", "\n".join(problems))
            self._focus_validation_error(problems)
            return
        if not self.integrated:
            answer = QMessageBox.question(
                self, "Только тестовый реестр", "Создать одну тестовую карточку с исходным PDF?\n"
                "Это отдельное подтверждение переноса, не просто сохранение исправлений.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.transfer_button.setEnabled(False)
        try:
            if self.integrated and self.store.action(self.document_id)[1] != "expense":
                self.action_revision = self.store.set_action(
                    self.document_id, "expense", self.action_revision)
            if self.store.card(self.document_id) is None:
                self.revision = self.store.save(self.document_id, payload, self.revision)
            card = self.store.transfer(self.document_id, self.revision)
        except (ReviewError, OSError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Перенос не завершён", str(error))
            if self.integrated:
                self.update_action_controls()
            else:
                self.transfer_button.setEnabled(self.original_available)
            self.status.setText("Перенос не завершён. Введённые поля оставлены в форме; "
                                "проверьте сообщение об ошибке перед повторной попыткой.")
            return
        self.select_document()
        if not self.integrated:
            self.status.setText(f"Тестовая карточка №{card['id']} сохранена с исходным PDF. Повтор безопасен.")
        else:
            refresh = getattr(self.store.host, "incoming_after_queue", None)
            if refresh:
                refresh()
            self.next_button.show()
            self.status.setText("Расход поставлен в очередь. Можно перейти к следующему документу.")

    def show_registry(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Журнал передач — статус доставки смотрите в обычном реестре"
                              if self.integrated else "ТЕСТОВЫЙ реестр — не рабочие расходы")
        dialog.resize(850, 400)
        layout = QVBoxLayout(dialog)
        viewer = QTextEdit()
        viewer.setReadOnly(True)
        lines = []
        selection = QComboBox()
        for row in self.store.conn.execute("SELECT * FROM register ORDER BY id"):
            payload = json.loads(row["payload_json"])
            selection.addItem(f"Карточка №{row['id']} — {payload['supplier_name']}", row["document_id"])
            lines.append(f"Карточка №{row['id']} · {payload['supplier_name']} · "
                         f"{'Расход по документу' if self.integrated else payload['confirmed_type']} · объект {payload['object_id']}\n"
                         + (f"Сумма расхода: {payload['gross_amount']} · "
                            if self.integrated else f"Долг: {row['debt_amount']} · ")
                         + f"PDF SHA-256: {row['sha256']}\n")
        viewer.setPlainText("\n".join(lines) or "Карточек нет. Черновики не являются расходами.")
        layout.addWidget(viewer)
        layout.addWidget(selection)
        button = QPushButton("Открыть PDF выбранной карточки")
        button.setEnabled(selection.count() > 0)
        button.clicked.connect(lambda: self.open_registered_original(dialog, selection.currentData()))
        layout.addWidget(button)
        dialog.exec()

    def open_registered_original(self, parent, document_id):
        try:
            preview = DocumentGalleryDialog([self.store.original(document_id)], "PDF карточки", parent)
        except (ReviewError, OSError, ValueError) as error:
            QMessageBox.warning(parent, "PDF недоступен", str(error))
            return
        preview.exec()
        preview.close()

    def closeEvent(self, event):
        if getattr(self, "_recognition_running", False):
            event.ignore()
            return
        dialog = getattr(self, "_mail_import_dialog", None)
        if dialog is not None and dialog.worker is not None:
            dialog.request_stop()
            dialog.show()
            dialog.raise_()
            event.ignore()
            return
        if not self.keep_unsaved():
            event.ignore()
            return
        if self.gallery:
            self.gallery.close()
        if dialog is not None:
            dialog.close()
        super().closeEvent(event)

    def reject(self):
        dialog = getattr(self, "_mail_import_dialog", None)
        if dialog is not None and dialog.worker is not None:
            dialog.request_stop()
            return
        if dialog is not None:
            dialog.close()
        super().reject()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-profile", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path)
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    store = OfflineReviewStore(args.test_profile)
    try:
        if args.snapshot:
            store.import_snapshot(args.snapshot)
        window = OfflineReviewWindow(store)
        window.show()
        return app.exec()
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
