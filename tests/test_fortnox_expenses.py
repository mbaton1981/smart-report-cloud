import hashlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from fortnox_expenses import Fortnox, Original, export_files, import_originals
from incoming_documents import IncomingStore


class FortnoxExpenseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "incoming"
        self.result = {"state": "requires_review", "fields": {}}
        self.recognize = Mock(return_value=self.result)

    def test_mail_first_archive_and_image_reimport(self):
        pdf, image = b"%PDF-1.4 fixture", b"\x89PNG\r\n\x1a\nfixture"
        store = IncomingStore(self.root, None)
        store.add_pdf(pdf, "mail.pdf", self.result)
        store.close()
        package = self.folder / "fortnox.zip"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("renamed.pdf", pdf)
            archive.writestr("../receipts/receipt.png", image)
            archive.writestr("bad.jpg", b"unreadable")
        added, skipped, errors = import_originals(self.root, export_files([package]), [], recognizer=self.recognize)
        self.assertEqual((added, skipped, len(errors)), (1, 1, 1))
        store = IncomingStore(self.root, None)
        self.addCleanup(store.close)
        original = store.original(2)
        self.assertEqual((original.suffix, original.read_bytes()), (".png", image))
        self.assertIsNone(store.card(2))
        self.assertFalse(store.add_pdf(pdf, "other.pdf", self.result))
        self.assertFalse((self.folder / "receipts").exists())
        self.assertFalse(self.recognize.call_args.kwargs["allow_ai"])

    def test_remote_identity_retry_and_register(self):
        content = b"%PDF-test"
        item = Original("kivra.pdf", "Fortnox", "uuid-1", "archive")
        load = Mock(side_effect=[OSError("test"), content])
        for expected in [(0, 0, 1), (1, 0, 0), (0, 1, 0)]:
            a, s, e = import_originals(self.root, [(item, load)], [], "company-a", self.recognize)
            self.assertEqual((a, s, len(e)), expected)
        self.assertEqual(load.call_count, 2)
        store = IncomingStore(self.root, None)
        self.assertFalse(store.add_pdf(content, "mail-copy.pdf", self.result))
        store.close()
        other = b"%PDF-registry"
        register = [{"attachments": [{"sha256": hashlib.sha256(other).hexdigest()}]}]
        self.assertEqual(import_originals(self.root, [(item, lambda: other)], register, "company-b",
                                          self.recognize), (0, 1, []))
        self.assertEqual(self.recognize.call_count, 1)

    def test_real_image_is_recognized_and_retained_as_image(self):
        from PIL import Image
        image = self.folder / "check.jpg"
        Image.new("RGB", (240, 180), "white").save(image)
        self.assertEqual(import_originals(self.root, export_files([image]), []), (1, 0, []))
        store = IncomingStore(self.root, None)
        self.addCleanup(store.close)
        self.assertEqual(store.original(1).read_bytes(), image.read_bytes())
        self.assertIsNone(store.card(1))

    def test_list_filters_uses_archive_id_and_surfaces_partial_error(self):
        api = object.__new__(Fortnox)
        replies = {"inbox": {"Folder": {"Folders": [
            {"Name": "Inbox_l", "Id": "payroll"},
            {"Name": "Inbox_v", "Id": "v", "Files": [
                {"Id": "inbox-id", "Name": "receipt.jpg", "ArchiveFileId": "image"}], "Folders": []}]}},
            "supplierinvoicefileconnections": {"SupplierInvoiceFileConnections": [
                {"FileId": "invoice", "Name": "bill.pdf", "SupplierName": "Test"}]}}
        def fake_get(path, **kwargs):
            if path == "voucherfileconnections":
                raise ValueError("403")
            return replies[path]
        with patch.object(api, "get", side_effect=fake_get):
            rows, errors = api.list_files()
        self.assertEqual([(r.file_id, r.resource) for r in rows], [("image", "archive"), ("invoice", "archive")])
        self.assertEqual(len(errors), 1)

    def test_variant_warns_and_remains_unconfirmed(self):
        first, second = (self.folder / name for name in ("first.pdf", "second.pdf"))
        first.write_bytes(b"%PDF-one")
        second.write_bytes(b"%PDF-two")
        def recognize(paths, *, allow_ai):
            return {"state": "requires_review", "fields": {"supplier_name": "Example AB", "invoice_number": "123"}}
        self.assertEqual(import_originals(self.root, export_files([first, second]), [], recognizer=recognize),
                         (2, 0, []))
        store = IncomingStore(self.root, None)
        self.addCleanup(store.close)
        self.assertTrue(any("дубль" in reason for reason in store.base(2)["review_reasons"]))
        self.assertIsNone(store.card(2))
