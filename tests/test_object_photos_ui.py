import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from PIL import Image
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
                    response = json.dumps({"ids": list(range(1, 13)), "more": True}).encode()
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
        with patch("object_photos_ui.DocumentPreviewDialog") as viewer:
            page.open_photo(page.photos.item(0))
            wait_for(lambda: viewer.return_value.exec.called)
        self.assertEqual(calls[-1][0].path, "/api/project-photos/1")
        self.assertEqual(calls[-1][0].query, "")
        page.tabs.setCurrentIndex(2)
        wait_for(lambda: page.photos.count() and not page.photos.item(0).icon().isNull() and not page.pending)
        self.assertTrue(any("stage=after" in path.query for path, _ in calls))
        self.assertTrue(all(auth == "Bearer isolated" for _, auth in calls))
