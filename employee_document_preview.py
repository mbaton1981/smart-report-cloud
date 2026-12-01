"""In-memory preview of the selected private employee document."""
import base64
from pathlib import Path

from PyQt6.QtCore import QBuffer, QEvent, QIODevice, QObject, QPoint, QRunnable, QSize, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QCursor, QImageReader, QPixmap
from PyQt6.QtWidgets import QLabel

from employee_cards import CardError


def document_thumbnail(raw, name):
    buffer = QBuffer()
    buffer.setData(raw)
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    bounds = QSize(320, 220)
    if Path(name).suffix.lower() == ".pdf":
        from PyQt6.QtPdf import QPdfDocument
        pdf = QPdfDocument(None)
        try:
            pdf.load(buffer)
            if not pdf.pageCount():
                raise CardError("Не удалось открыть первую страницу PDF.")
            size = pdf.pagePointSize(0).toSize().scaled(bounds, Qt.AspectRatioMode.KeepAspectRatio)
            image = pdf.render(0, size)
        finally:
            pdf.close()
    else:
        reader = QImageReader(buffer)
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isValid() and (size.width() > bounds.width() or size.height() > bounds.height()):
            reader.setScaledSize(size.scaled(bounds, Qt.AspectRatioMode.KeepAspectRatio))
        image = reader.read()
    if image.isNull():
        raise CardError("Не удалось показать документ.")
    if image.width() > bounds.width() or image.height() > bounds.height():
        image = image.scaled(bounds, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return image


def employee_portrait(client, employee_id):
    path = f"/{employee_id}/documents"
    documents = client.request("GET", path)["documents"]
    # The server lists the most recently uploaded document first.
    photo = next((doc for doc in documents if doc["kind"] == "id06_photo"), None)
    if photo is None:
        return None
    content = client.request("GET", f"{path}/{photo['id']}")["content"]
    return document_thumbnail(base64.b64decode(content, validate=True), photo["name"])


class PortraitTask(QRunnable):
    def __init__(self, client, employee_id):
        super().__init__()
        self.client, self.employee_id = client, employee_id
        self.signals = ThumbnailSignals()

    def run(self):
        try:
            image = employee_portrait(self.client, self.employee_id)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            image = None
        self.signals.ready.emit(self.employee_id, image, "")


class EmployeePortraitPopup(QObject):
    """Show an ID06 thumbnail on demand, while the pointer is over the name."""
    def __init__(self, table, client, server_id):
        viewport = table.viewport()
        super().__init__(viewport)
        self.table, self.client, self.server_id = table, client, server_id
        self.photo = QLabel(viewport)
        self.photo.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.photo.setStyleSheet("background: white; border: 1px solid #718a97; border-radius: 4px; padding: 3px;")
        self.photo.hide()
        self.employee_id = None
        self.task = None
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.load)
        viewport.setMouseTracking(True)
        viewport.installEventFilter(self)
        table.horizontalScrollBar().valueChanged.connect(self.clear)
        table.verticalScrollBar().valueChanged.connect(self.clear)
        table.model().layoutChanged.connect(self.clear)
        table.model().modelReset.connect(self.clear)
        table.model().rowsRemoved.connect(self.clear)
        table.model().dataChanged.connect(self.clear)

    def clear(self, *_):
        self.timer.stop()
        self.employee_id = None
        self.photo.clear()
        self.photo.hide()

    def employee_at(self, point):
        item = self.table.itemAt(point)
        return self.server_id(item) if item is not None and item.column() == 0 else None

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.Resize):
            self.clear()
        elif kind in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress):
            employee_id = self.employee_at(event.position().toPoint())
            if employee_id != self.employee_id:
                self.clear()
                self.employee_id = employee_id
                if employee_id is not None:
                    self.timer.start(350)
            if employee_id is not None and kind == QEvent.Type.MouseButtonPress and self.timer.isActive():
                self.timer.start(0)
        return False

    def load(self):
        if self.task is None and self.employee_id is not None:
            self.task = PortraitTask(self.client, self.employee_id)
            self.task.signals.ready.connect(self.show_portrait)
            QThreadPool.globalInstance().start(self.task)

    def show_portrait(self, employee_id, image, _error):
        self.task = None
        viewport = self.table.viewport()
        point = viewport.mapFromGlobal(QCursor.pos())
        if not viewport.isVisible() or self.employee_at(point) != self.employee_id:
            self.clear()
            return
        if employee_id != self.employee_id:
            if not self.timer.isActive():
                self.load()
            return
        if image is None:
            return
        bounds = QSize(min(128, viewport.width() - 10), min(150, viewport.height() - 10))
        if bounds.isEmpty():
            return
        self.photo.setPixmap(QPixmap.fromImage(image.scaled(
            bounds, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)))
        self.photo.adjustSize()
        corner = point + QPoint(14, 12)
        self.photo.move(max(0, min(corner.x(), viewport.width() - self.photo.width())),
                        max(0, min(corner.y(), viewport.height() - self.photo.height())))
        self.photo.raise_()
        self.photo.show()


class ThumbnailSignals(QObject):
    ready = pyqtSignal(int, object, str)


class DocumentThumbnailTask(QRunnable):
    def __init__(self, client, path, doc):
        super().__init__()
        self.client, self.path, self.doc = client, path, doc
        self.signals = ThumbnailSignals()

    def run(self):
        try:
            result = self.client.request("GET", f"{self.path}/{self.doc['id']}")
            image = document_thumbnail(base64.b64decode(result["content"], validate=True), self.doc["name"])
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
            self.signals.ready.emit(self.doc["id"], None, str(error) if isinstance(error, CardError)
                                    else "Не удалось показать документ.")
        else:
            self.signals.ready.emit(self.doc["id"], image, "")


class DocumentThumbnail(QLabel):
    def __init__(self, client, path, listing):
        super().__init__()
        self.client, self.path, self.listing = client, path, listing
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.preview_task = None
        listing.itemSelectionChanged.connect(self.preview_selection)
        self.preview_selection()

    def preview_selection(self):
        selection = self.listing.selectedItems()
        self.setVisible(bool(selection))
        if not selection:
            self.setText("Выберите документ для просмотра.")
            return
        self.setWordWrap(True)
        self.setText("Загрузка…")
        if self.preview_task is None:
            doc = selection[0].data(Qt.ItemDataRole.UserRole)
            self.preview_task = DocumentThumbnailTask(self.client, self.path, doc)
            self.preview_task.signals.ready.connect(self.show_thumbnail)
            QThreadPool.globalInstance().start(self.preview_task)

    def show_thumbnail(self, document_id, image, error):
        self.preview_task = None
        selection = self.listing.selectedItems()
        if not selection or selection[0].data(Qt.ItemDataRole.UserRole)["id"] != document_id:
            self.preview_selection()
        elif error:
            self.setText(error)
        else:
            # With word wrapping enabled Qt can allocate zero height to a pixmap-only label.
            self.setWordWrap(False)
            self.setPixmap(QPixmap.fromImage(image))
