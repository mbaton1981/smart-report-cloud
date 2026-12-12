"""Shared attachment selection for both desktop PDF exports."""
from PyQt6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QMessageBox

from report_attachments import MODES


def attachment_selector(layout):
    row = QHBoxLayout()
    selector = QComboBox()
    selector.setObjectName("projectAttachmentMode")
    for title, value in MODES:
        selector.addItem(title, value)
    hint = QLabel()
    hint.setWordWrap(True)
    messages = {
        "auto": "Общая фактура — выписка по объекту. Покупки только для этого объекта — оригинал.",
        "extract": "Только доля объекта и сверенные товарные строки. Оригиналы останутся в программе.",
        "original": "Внимание! Весь документ, включая покупки и адреса других объектов.",
        "none": "Расходы останутся в сводке без приложений.",
    }
    def update_hint():
        hint.setText(messages[selector.currentData()])
    selector.currentIndexChanged.connect(update_hint)
    update_hint()
    row.addWidget(QLabel("Приложения"))
    row.addWidget(selector)
    row.addWidget(hint, 1)
    layout.addLayout(row)
    return selector


def confirm_originals(parent):
    return QMessageBox.question(
        parent, "Полные оригиналы",
        "В PDF могут попасть суммы, адреса и товары других заказчиков. Включить полные оригиналы?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
        QMessageBox.StandardButton.Cancel,
    ) == QMessageBox.StandardButton.Yes
