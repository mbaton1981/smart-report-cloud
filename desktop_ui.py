import re
from functools import lru_cache

from PyQt6.QtCore import QEvent, QRect, QSize, Qt, QTimer
from PyQt6.QtGui import QBrush, QFont, QFontMetrics, QGuiApplication, QTextDocument, QTextOption
from PyQt6.QtWidgets import QHeaderView, QStyle, QStyledItemDelegate, QTableWidget


class ReviewGrid(QTableWidget):
    """Cell controls handle their own input. Moving across rows must not scroll."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setAutoScroll(False)
        self.setMouseTracking(False)
        self.setVerticalScrollMode(self.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(30)

    def mouseMoveEvent(self, event):
        event.accept()


def combo_items_need_refresh(combo, items):
    """Items contain display text, followed by consecutive UserRole values."""
    if combo.view().isVisible():
        return False
    if combo.count() != len(items):
        return True
    return any(
        combo.itemText(index) != item[0]
        or any(combo.itemData(index, Qt.ItemDataRole.UserRole + offset) != value
               for offset, value in enumerate(item[1:]))
        for index, item in enumerate(items)
    )


@lru_cache(maxsize=256)
def column_role(title):
    label = " ".join(title.casefold().split())
    if re.search(r"сотруд|фио|anställd|фирм|объект|поставщик|описан|коммент|помет|примеч|категор|специфик|specifikation|детализ|sammanfatt|назначение", label):
        return "text"
    if re.search(r"дата|datum|date|статус|status|состояние|действие|^тип$|^id$|\bid\b|пин|источник|markning|proj\.nr", label):
        return "center"
    if re.search(r"ндс|сумм|стоим|баланс|долг|час|, ч$|\btim\b|\btimmar\b|\bh\b|kr/|resa|moms|ставк|pris|процент|%|net|vat|gross|lön|skatt|värde|база|sek|kostnad|изменение|транспорт", label):
        return "number"
    return "text"


class TableDelegate(QStyledItemDelegate):
    def __init__(self, parent):
        super().__init__(parent)
        # Each table owns its cache, so closing a report also releases its texts.
        self._measure = lru_cache(maxsize=2048)(self._text_size)
        app = QGuiApplication.instance()
        app.fontDatabaseChanged.connect(self.clear_measurements)
        app.primaryScreenChanged.connect(self.clear_measurements)

    def clear_measurements(self, *_):
        self._measure.cache_clear()

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        role = self.parent().role_for_column(index.column())
        horizontal = (Qt.AlignmentFlag.AlignRight if role == "number" else
                      Qt.AlignmentFlag.AlignHCenter if role == "center" else Qt.AlignmentFlag.AlignLeft)
        option.displayAlignment = horizontal | Qt.AlignmentFlag.AlignVCenter
        option.textElideMode = Qt.TextElideMode.ElideNone

    @staticmethod
    def _text_size(text, width, font, dpi):
        document = QTextDocument()
        document.setDocumentMargin(0)
        document.setDefaultFont(font)
        wrapping = QTextOption()
        wrapping.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        document.setDefaultTextOption(wrapping)
        document.setPlainText(text)
        document.setTextWidth(width)
        metrics = QFontMetrics(font)
        preferred = metrics.horizontalAdvance(max(text.splitlines() or [""], key=len)) + 24
        wrapped = metrics.boundingRect(QRect(0, 0, width, 100000), Qt.TextFlag.TextWordWrap, text)
        return preferred, max(int(document.size().height()), wrapped.height()) + 16

    def sizeHint(self, option, index):
        self.initStyleOption(option, index)
        base = super().sizeHint(option, index)
        table = self.parent()
        text = str(index.data() or "")
        width = max(24, table.columnWidth(index.column()) - 32)
        measure = self._measure if len(text) <= 2048 else self._text_size
        # The style option is transient. Store an owned font value in the cache.
        preferred, height = measure(text, width, QFont(option.font), table.logicalDpiY())
        if table.role_for_column(index.column()) != "number":
            preferred = min(preferred, 220)
        return QSize(max(48, preferred), max(32, base.height(), height))

    def helpEvent(self, event, view, option, index):
        if event.type() == QEvent.Type.ToolTip and index.isValid():
            from PyQt6.QtWidgets import QToolTip
            QToolTip.showText(event.globalPos(), str(index.data(Qt.ItemDataRole.ToolTipRole) or index.data() or ""), view)
            return True
        return super().helpEvent(event, view, option, index)


class ExpenseRegisterTableDelegate(TableDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if option.state & QStyle.StateFlag.State_Selected:
            option.backgroundBrush = QBrush()


class ReportTable(QTableWidget):
    def __init__(self, *args, stretch_columns=None, column_widths=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._stretch_columns = stretch_columns
        self._column_widths = column_widths or {}
        self._refresh_pending = False
        self._refreshing = False
        self.setItemDelegate(TableDelegate(self))
        self.setAlternatingRowColors(True)
        self.setWordWrap(True)
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.verticalHeader().setMinimumSectionSize(32)
        self.verticalHeader().setDefaultSectionSize(34)
        self.horizontalHeader().setMinimumSectionSize(48)
        self.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        self.horizontalHeader().setResizeContentsPrecision(100)
        for signal in (self.model().headerDataChanged, self.model().rowsInserted,
                       self.model().dataChanged, self.model().modelReset):
            signal.connect(self.schedule_layout)
        self.itemDelegate().closeEditor.connect(self.schedule_layout)

    def role_for_column(self, column):
        item = self.horizontalHeaderItem(column)
        return column_role(item.text() if item else "")

    def suspend_content_measurement(self):
        if not getattr(self, "_refreshing", False):
            self.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)

    def setRowCount(self, count):
        self.suspend_content_measurement()
        super().setRowCount(count)
        self.schedule_layout()

    def insertRow(self, row):
        self.suspend_content_measurement()
        super().insertRow(row)
        self.schedule_layout()

    def schedule_layout(self, *_):
        if not self._refresh_pending and not self._refreshing:
            self._refresh_pending = True
            QTimer.singleShot(0, self.refresh_layout)

    def set_stretch_columns(self, columns):
        self._stretch_columns = columns
        self.schedule_layout()

    def refresh_layout(self):
        self._refresh_pending = False
        if self._refreshing or self.state() == self.State.EditingState:
            return
        self._refreshing = True
        try:
            header = self.horizontalHeader()
            header.setStretchLastSection(False)
            flexible_columns = self._stretch_columns
            if flexible_columns is None:
                flexible_columns = tuple(column for column in range(self.columnCount())
                                         if self.role_for_column(column) == "text")
            for column in range(self.columnCount()):
                if column in flexible_columns:
                    header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
                elif column in self._column_widths:
                    header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
                    header.resizeSection(column, self._column_widths[column])
                else:
                    header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
            text_columns = [column for column in range(self.columnCount())
                            if not self.isColumnHidden(column) and column in flexible_columns]
            fixed_width = sum(header.sectionSize(column) for column in range(self.columnCount())
                              if not self.isColumnHidden(column) and column not in text_columns)
            minimum_text_width = 0
            for column in text_columns:
                item = self.horizontalHeaderItem(column)
                lines = item.text().splitlines() if item and item.text() else [""]
                minimum_text_width += self._column_widths.get(
                    column, max(120, header.fontMetrics().horizontalAdvance(max(lines, key=len)) + 24),
                )
            if self.viewport().width() - fixed_width < minimum_text_width:
                for column in text_columns:
                    if column in self._column_widths:
                        header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
                        header.resizeSection(column, self._column_widths[column])
                    else:
                        header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
            self.setTextElideMode(Qt.TextElideMode.ElideNone)
            self.resizeRowsToContents()
        finally:
            self._refreshing = False

    def showEvent(self, event):
        super().showEvent(event)
        self.schedule_layout()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.schedule_layout()
