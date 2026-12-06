"""Read and verify report attachments, preserving their order in the PDF."""
import hashlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

import requests

from expense_documents import safe_folder_name, sha256_file
from object_package_report import expense_document_key
from sync_dataset import HEADER, require_response_dataset


class ReportOriginalCache:
    """Verified immutable bytes, shared only by reports in this application window."""

    def __init__(self, limit=32 * 1024 * 1024):
        self.limit = limit
        self.size = 0
        self.entries = OrderedDict()
        self.lock = Lock()

    def get(self, key):
        with self.lock:
            if key in self.entries:
                self.entries.move_to_end(key)
                return self.entries[key]

    def put(self, key, content):
        if len(content) > self.limit:
            return
        with self.lock:
            if key in self.entries:
                return
            while self.size + len(content) > self.limit:
                _, oldest = self.entries.popitem(last=False)
                self.size -= len(oldest)
            self.entries[key] = content
            self.size += len(content)


def _local_originals(document):
    paths = document["local_attachment_paths"]
    attachments = document.get("attachments") or []
    if not attachments and document.get("file_sha256"):
        attachments = [{"sha256": document["file_sha256"]}]
    if attachments and len(attachments) != len(paths):
        return [], ["Не удалось связать локальные файлы с хешами оригиналов."]
    verified, failures = [], []
    for index, value in enumerate(paths):
        path = Path(value)
        try:
            if not path.is_file():
                raise ValueError("файл не найден в профиле.")
            digest = attachments[index].get("sha256") if attachments else None
            if digest and sha256_file(path) != digest:
                raise ValueError("SHA-256 не совпадает с реестром.")
            verified.append(path)
        except (ValueError, OSError) as error:
            failures.append(f"{path.name}: {error}")
    return verified, failures


def download_originals(documents, directory, progress, base_url, headers, cache=None):
    scope = (base_url, headers.get(HEADER), hashlib.sha256(
        (headers.get("Authorization") or headers.get("X-Sync-Key") or "").encode()
    ).digest())

    def download(document):
        if document.get("local_attachment_paths"):
            return _local_originals(document)
        attachments = document.get("attachments") or []
        if not attachments and document.get("has_original"):
            attachments = [{"original_name": document.get("original_name"), "sha256": document.get("file_sha256")}]
        if not attachments:
            return [], ["В реестре нет доступного оригинала."]
        server_id = document.get("server_document_id") or document.get("id")
        if not isinstance(server_id, int):
            return [], ["Для оригинала нет серверного ID."]
        verified, failures = [], []
        for index, attachment in enumerate(attachments, 1):
            name = Path(str(attachment.get("original_name") or f"document-{index}"))
            expected = str(attachment.get("sha256") or "").lower()
            try:
                path = f"/api/expense-documents/{server_id}"
                if attachment.get("id") is not None:
                    path += f"/attachments/{int(attachment['id'])}"
                key = (scope, path, expected)
                content = cache.get(key) if cache is not None and expected else None
                if content is None:
                    response = requests.get(f"{base_url}{path}/original", headers=headers, timeout=30)
                    response.raise_for_status()
                    require_response_dataset(response, headers.get(HEADER))
                    content = response.content
                    if expected and hashlib.sha256(content).hexdigest() != expected:
                        raise ValueError("SHA-256 оригинала не совпадает с реестром.")
                    if cache is not None and expected:
                        cache.put(key, content)
                prefix = hashlib.sha256(expense_document_key(document).encode()).hexdigest()[:24]
                target = Path(directory) / f"{prefix}_{index}_{safe_folder_name(name.stem) or 'document'}{name.suffix or '.pdf'}"
                target.write_bytes(content)
                verified.append(target)
            except Exception as error:
                failures.append(f"{name}: {error}")
        return verified, failures

    sources, errors = {}, {}
    if documents:
        progress(f"Готовим оригиналы документов: 0/{len(documents)}…")
        with ThreadPoolExecutor(max_workers=min(3, len(documents))) as pool:
            for index, (paths, failures) in enumerate(pool.map(download, documents), 1):
                key = expense_document_key(documents[index - 1])
                sources[key] = paths
                if failures:
                    errors[key] = "; ".join(failures)
                progress(f"Готовим оригиналы документов: {index}/{len(documents)}…")
    return sources, errors
