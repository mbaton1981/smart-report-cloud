"""Read-only view of the current invoice split. All displayed shares are net."""
from decimal import Decimal

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QBrush, QColor, QPainter
from PyQt6.QtWidgets import (
    QDialog, QDialogButtonBox, QHeaderView, QLabel, QPushButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from expense_documents import parse_invoice_money


def _money(value):
    return parse_invoice_money(str(value)) if value is not None else None


def _display(value):
    if value is None:
        return "Неизвестно"
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def split_groups(rows):
    groups = {}
    for row in rows:
        obj = row.get("object_id")
        destination = row.get("destination") or ("object" if obj is not None else "unselected")
        if destination == "company":
            key, label = "company", "Общие расходы фирмы"
        elif destination == "object" and obj is not None:
            key, label = ("object", obj), row.get("object_name") or f"Объект № {obj}"
        else:
            key, label = "unknown", "Уточнить объект"
        group = groups.setdefault(key, {"label": label, "total": Decimal(0), "rows": []})
        amount = _money(row.get("net_amount"))
        orders = row.get("orders") or ([row["order_id"]] if row.get("order_id") else [])
        pages = row.get("pages") or [source["page"] for source in row.get("sources") or [] if source.get("page")]
        evidence = []
        if orders:
            evidence.append("Заказ " + ", ".join(map(str, orders)))
        marker = row.get("original_marker") or row.get("project_code") or row.get("marker")
        if marker:
            evidence.append(str(marker))
        if pages:
            evidence.append("стр. " + ", ".join(map(str, dict.fromkeys(pages))))
        if row.get("note") and not orders:
            evidence.append(str(row["note"]))
        if key == "unknown" and row.get("warning"):
            evidence.append(str(row["warning"]))
        group["rows"].append((" · ".join(evidence) or "Строка распределения", amount))
        group["total"] = group["total"] + amount if group["total"] is not None and amount is not None else None
    return groups


def _brush(index, key):
    if key == "unknown":
        return QBrush(QColor("#b47e28"), Qt.BrushStyle.BDiagPattern)
    colors = ("#43837c", "#537dab", "#96619a", "#748747", "#a46e57")
    return QBrush(QColor(colors[index % len(colors)]))


class _SplitStrip(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedHeight(8)
        self.groups = {}

    def paintEvent(self, event):
        total = sum(group["total"] for group in self.groups.values())
        if not total:
            return
        painter = QPainter(self)
        cumulative = Decimal(0)
        start = 0
        for index, (key, group) in enumerate(self.groups.items()):
            cumulative += group["total"]
            end = round(self.width() * cumulative / total)
            painter.fillRect(start, 0, end - start, self.height(), _brush(index, key))
            start = end


class InvoiceSplitView(QWidget):
    def __init__(self):
        super().__init__()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        self.button = QPushButton()
        self.button.setObjectName("invoiceSplitDetails")
        self.button.clicked.connect(self.show_details)
        box.addWidget(self.button)
        self.strip = _SplitStrip()
        box.addWidget(self.strip)
        self.legend = QLabel()
        self.legend.setTextFormat(Qt.TextFormat.PlainText)
        self.legend.setWordWrap(True)
        box.addWidget(self.legend)
        self.hide()

    def set_split(self, rows, fields, *, proposal=False):
        self.groups = split_groups(rows)
        self.currency = str(fields.get("currency_code") or "валюта не указана").upper()
        self.net = _money(fields.get("net_amount"))
        self.title = "Предложение по объектам" if proposal else "Распределение по объектам"
        self.footer = "   ·   ".join(
            label + " " + _display(_money(fields.get(key)))
            for label, key in (("НДС", "vat_amount"), ("Округление", "rounding_amount"), ("К оплате", "amount_due"))
        )
        self.button.setText(f"{self.title}   ·   Без НДС {_display(self.net)} {self.currency}   ›")
        values = [g["total"] for g in self.groups.values()]
        complete = (self.net is not None and self.net != 0 and all(v is not None for v in values)
                    and sum(values) == self.net and all(v * self.net >= 0 for v in values))
        self.strip.groups = self.groups if complete else {}
        self.strip.setVisible(complete)
        self.strip.update()
        labels = [g["label"] + "  " + _display(g["total"]) for g in self.groups.values()]
        if len(labels) > 3:
            labels = labels[:2] + [f"Ещё групп: {len(labels) - 2}"]
        self.legend.setText("   ·   ".join(labels))
        self.setVisible(bool(rows))

    def show_details(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(self.title)
        dialog.resize(640, 380)
        layout = QVBoxLayout(dialog)
        heading = QLabel(f"Без НДС   {_display(self.net)} {self.currency}")
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        strip = _SplitStrip()
        strip.groups = self.strip.groups
        strip.setVisible(bool(strip.groups))
        layout.addWidget(strip)
        tree = QTreeWidget()
        tree.setHeaderLabels(["Объект / основание", f"Без НДС, {self.currency}"])
        tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        tree.header().setStretchLastSection(False)
        tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        for index, (key, group) in enumerate(self.groups.items()):
            item = QTreeWidgetItem(tree, [group["label"], _display(group["total"])])
            item.setData(0, Qt.ItemDataRole.DecorationRole, _brush(index, key).color())
            item.setToolTip(0, group["label"])
            for evidence, amount in group["rows"]:
                child = QTreeWidgetItem(item, [evidence, _display(amount)])
                child.setToolTip(0, evidence)
            item.setExpanded(key == "unknown")
        layout.addWidget(tree)
        footer = QLabel(self.footer + "   " + self.currency)
        footer.setWordWrap(True)
        layout.addWidget(footer)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()
