"""In-memory preview of the selected private employee document."""
import base64
from pathlib import Path

from PyQt6.QtCore import QBuffer, QIODevice, QObject, QRunnable, QSize, Qt, QThreadPool, pyqtSignal
from PyQt6.QtGui import QImageReader, QPixmap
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
