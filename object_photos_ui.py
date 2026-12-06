import json
from urllib.parse import urlencode

from PyQt6.QtCore import QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import QIcon, QPixmap
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkRequest
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QListView, QListWidget, QListWidgetItem, QPushButton,
    QTabBar, QVBoxLayout, QWidget,
)

from document_preview import DocumentPreviewDialog
from sync_dataset import HEADER


class ObjectPhotosPage(QWidget):
    stages = ("before", "during", "after")
    page_size = 12

    def __init__(self, base_url, headers):
        super().__init__()
        self.base_url = base_url.rstrip("/")
        self.headers = headers
        self.network = QNetworkAccessManager(self)
        self.pending = set()
        self.requested = set()
        self.identity = (None, None)
        self.offset = 0
        self.opening = None
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.tabs = QTabBar()
        for label in ("До", "В процессе", "После"):
            self.tabs.addTab(label)
        bar.addWidget(self.tabs)
        bar.addStretch()
        refresh = QPushButton("Обновить")
        bar.addWidget(refresh)
        layout.addLayout(bar)
        self.status = QLabel()
        layout.addWidget(self.status)
        self.photos = QListWidget()
        self.photos.setViewMode(QListView.ViewMode.IconMode)
        self.photos.setResizeMode(QListView.ResizeMode.Adjust)
        self.photos.setMovement(QListView.Movement.Static)
        self.photos.setIconSize(QSize(150, 100))
        self.photos.setGridSize(QSize(174, 136))
        layout.addWidget(self.photos)
        nav = QHBoxLayout()
        self.previous = QPushButton("Назад")
        self.next = QPushButton("Далее")
        nav.addWidget(self.previous)
        nav.addWidget(self.next)
        nav.addStretch()
        layout.addLayout(nav)
        self.tabs.currentChanged.connect(self.first_page)
        refresh.clicked.connect(self.first_page)
        self.previous.clicked.connect(lambda: self.change_page(-self.page_size))
        self.next.clicked.connect(lambda: self.change_page(self.page_size))
        self.photos.verticalScrollBar().valueChanged.connect(self.load_visible)
        self.photos.horizontalScrollBar().valueChanged.connect(self.load_visible)
        self.photos.itemClicked.connect(self.open_photo)
        self.photos.itemActivated.connect(self.open_photo)

    def set_object(self, sync_id, server_id):
        if self.identity != (sync_id, server_id):
            self.identity = (sync_id, server_id)
            self.first_page()

    def clear_page(self):
        replies = self.pending.copy()
        self.pending.clear()
        for reply in replies:
            reply.abort()
        self.opening = None
        self.requested.clear()
        self.photos.clear()
        self.previous.setEnabled(False)
        self.next.setEnabled(False)

    def showEvent(self, event):
        super().showEvent(event)
        self.reload()

    def hideEvent(self, event):
        self.clear_page()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self.load_visible)

    def first_page(self):
        self.offset = 0
        self.reload()

    def change_page(self, delta):
        self.offset = max(0, self.offset + delta)
        self.reload()

    def reload(self):
        self.clear_page()
        if not self.isVisible():
            return
        if not any(self.identity):
            self.status.setText("Выберите объект, синхронизированный с сервером.")
            return
        query = {"stage": self.stages[self.tabs.currentIndex()], "offset": self.offset}
        query.update({key: value for key, value in zip(("sync_id", "server_id"), self.identity) if value})
        self.status.setText("Загружаем список фотографий…")
        self.previous.setEnabled(self.offset > 0)
        self.fetch("?" + urlencode(query), self.show_list)

    def fetch(self, suffix, callback, finished=None):
        headers = self.headers()
        if not headers.get("Authorization"):
            self.status.setText("Для просмотра фотографий войдите в SmartReport как администратор.")
            if finished:
                finished()
            return
        request = QNetworkRequest(QUrl(self.base_url + "/api/project-photos" + suffix))
        request.setTransferTimeout(20000)
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        for key in ("Authorization", HEADER):
            if headers.get(key):
                request.setRawHeader(key.encode(), headers[key].encode())
        reply = self.network.get(request)
        self.pending.add(reply)

        def complete():
            try:
                if reply not in self.pending:
                    return
                self.pending.remove(reply)
                if finished:
                    finished()
                code = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
                if code == 409 or (code == 200 and bytes(reply.rawHeader(HEADER.encode())).decode() != headers.get(HEADER, "")):
                    self.status.setText("Объект или профиль отличается от серверного. Обновите синхронизацию.")
                elif code in (401, 403):
                    self.status.setText("Для просмотра фотографий нужен вход администратора.")
                elif code == 404:
                    self.status.setText("Объект или фотография больше недоступны. Обновите список.")
                elif code != 200 or reply.error() != reply.NetworkError.NoError:
                    self.status.setText("Не удалось загрузить фотографии. Проверьте соединение и нажмите «Обновить».")
                else:
                    callback(bytes(reply.readAll()))
            finally:
                reply.deleteLater()

        reply.finished.connect(complete)

    def show_list(self, data):
        try:
            result = json.loads(data)
            ids = result["ids"]
            if not isinstance(ids, list) or not all(type(key) is int for key in ids):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            self.status.setText("Не удалось прочитать список. Нажмите «Обновить».")
            return
        for number, key in enumerate(ids, self.offset + 1):
            item = QListWidgetItem(f"Фото {number}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            self.photos.addItem(item)
        self.next.setEnabled(bool(result.get("more")))
        self.status.setText(f"Фотографии {self.offset + 1}–{self.offset + len(ids)}" if ids else "Здесь пока нет фотографий.")
        QTimer.singleShot(0, self.load_visible)

    def load_visible(self):
        if not self.isVisible():
            return
        for row in range(self.photos.count()):
            item = self.photos.item(row)
            key = item.data(Qt.ItemDataRole.UserRole)
            if key in self.requested or not self.photos.visualItemRect(item).intersects(self.photos.viewport().rect()):
                continue
            self.requested.add(key)
            self.fetch(f"/{key}?size=small", lambda data, target=item: self.show_image(data, target))

    def open_photo(self, item):
        key = item.data(Qt.ItemDataRole.UserRole)
        if self.opening is None:
            self.opening = key
            self.fetch(f"/{key}", self.show_image, lambda: setattr(self, "opening", None))

    def show_image(self, data, item=None):
        picture = QPixmap()
        if not picture.loadFromData(data):
            self.status.setText("Не удалось открыть изображение. Нажмите «Обновить».")
        elif item is not None:
            item.setIcon(QIcon(picture))
        else:
            dialog = DocumentPreviewDialog(picture, "Фото объекта · " + self.tabs.tabText(self.tabs.currentIndex()), self)
            dialog.exec()
            dialog.deleteLater()
