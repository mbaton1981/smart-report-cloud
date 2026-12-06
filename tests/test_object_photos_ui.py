import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from object_photos_ui import ObjectPhotosPage


class AlbumViewTest(unittest.TestCase):
    def test_requests_only_visible_thumbnails_then_selected_full_photo(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        self.qt_app = app
        calls = []
        photo = BytesIO()
        Image.new("RGB", (20, 20)).save(photo, "JPEG")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path)
                calls.append((path, self.headers.get("Authorization")))
                if path.path.endswith("/project-photos"):
                    offset = int(parse_qs(path.query)["offset"][0])
                    response = json.dumps({"ids": list(range(1 + offset, min(15, 13 + offset))),
                                           "more": offset == 0}).encode()
                else:
                    response = photo.getvalue()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *args):
                pass

        def wait_for(condition):
            end = time.monotonic() + 4
            while not condition() and time.monotonic() < end:
                app.processEvents()
                time.sleep(0.01)
            self.assertTrue(condition())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        page = ObjectPhotosPage(f"http://127.0.0.1:{server.server_port}", lambda: {"Authorization": "Bearer isolated"})
        self.addCleanup(page.close)
        page.resize(420, 290)
        page.set_object("project-one", 17)
        self.assertEqual(calls, [])
        page.show()
        wait_for(lambda: page.photos.count() and not page.photos.item(0).icon().isNull() and not page.pending)
        self.assertEqual(parse_qs(calls[0][0].query)["sync_id"], ["project-one"])
        self.assertTrue(0 < len(calls) - 1 < 12)
        self.assertTrue(all(path.query == "size=small" for path, _ in calls[1:]))
        page.open_photo(page.photos.item(0))
        viewer = page.viewer
        wait_for(lambda: viewer.position.text() == "Фото 1")
        self.assertFalse(viewer.back.isEnabled())
        self.assertEqual(calls[-1][0].path, "/api/project-photos/1")
        self.assertEqual(calls[-1][0].query, "")
        QTest.keyClick(viewer, Qt.Key.Key_Right)
        wait_for(lambda: viewer.position.text() == "Фото 2")
        QTest.keyClick(viewer, Qt.Key.Key_Left)
        wait_for(lambda: viewer.position.text() == "Фото 1")
        viewer.close()
        page.open_photo(page.photos.item(11))
        viewer = page.viewer
        wait_for(lambda: viewer.position.text() == "Фото 12")
        viewer.forward.click()
        wait_for(lambda: viewer.position.text() == "Фото 13 из 14")
        viewer.forward.click()
        wait_for(lambda: viewer.position.text() == "Фото 14 из 14")
        self.assertFalse(viewer.forward.isEnabled())
        viewer.back.click()
        viewer.back.click()
        wait_for(lambda: viewer.position.text() == "Фото 12 из 14")
        self.assertTrue(all(parse_qs(path.query)["stage"] == ["before"] for path, _ in calls
                            if path.path.endswith("/project-photos")))
        viewer.close()
        page.tabs.setCurrentIndex(2)
        wait_for(lambda: page.photos.count() and not page.photos.item(0).icon().isNull() and not page.pending)
        self.assertTrue(any("stage=after" in path.query for path, _ in calls))
        self.assertTrue(all(auth == "Bearer isolated" for _, auth in calls))
