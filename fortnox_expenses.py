"""Read originals from Fortnox or a local export into the ordinary review queue."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import requests

from expense_documents import parse_invoice_money
from incoming_documents import IncomingStore
from invoice_processing import recognize_invoice


MAX_FILE = 25 * 1024 * 1024
EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}


def save_connection(path, credentials):
    from desktop_auth import _protect
    data = _protect(json.dumps(credentials).encode())
    if not data:
        raise ValueError("Windows не смогла защитить параметры подключения.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = tmp.name
    try:
        Path(name).write_bytes(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def load_connection(path):
    from desktop_auth import _unprotect
    if not path.exists():
        return {}
    data = _unprotect(path.read_bytes())
    if not data:
        raise ValueError("Откройте настройки Fortnox и заново введите параметры подключения.")
    return json.loads(data)


@dataclass(frozen=True)
class Original:
    name: str
    group: str
    file_id: str = ""
    resource: str = ""


def checked_id(value):
    value = str(value or "")
    if not value or value in {".", ".."} or any(c in value for c in "/\\?#"):
        raise ValueError("Fortnox вернул некорректный идентификатор.")
    return quote(value, safe="")


class Fortnox:
    def __init__(self, credentials):
        self.tenant = credentials["tenant"]
        response = requests.post(
            "https://apps.fortnox.se/oauth-v1/token",
            auth=(credentials["client"], credentials["secret"]),
            headers={"TenantId": self.tenant}, data={"grant_type": "client_credentials"},
            timeout=(8, 30), allow_redirects=False)
        with response:
            self.check(response)
            self.token = response.json().get("access_token")
        if not self.token:
            raise ValueError("Fortnox не выдал токен доступа.")

    @staticmethod
    def check(response):
        if response.status_code != 200:
            raise ValueError(f"Fortnox HTTP {response.status_code}. Проверьте подключение и разрешения "
                             "интеграции." if response.status_code in {400, 401, 403}
                             else f"Fortnox HTTP {response.status_code}. Повторите проверку позже.")

    def get(self, resource, *, params=None, binary=False):
        with requests.get("https://api.fortnox.se/3/" + resource,
                          headers={"Authorization": "Bearer " + self.token,
                                   "Accept": "*/*" if binary else "application/json"},
                          params=params, timeout=(8, 40), stream=binary, allow_redirects=False) as response:
            self.check(response)
            if not binary:
                return response.json()
            content = bytearray()
            for block in response.iter_content(65536):
                content.extend(block)
                if len(content) > MAX_FILE:
                    raise ValueError("Оригинал больше 25 МБ.")
            return bytes(content)

    def inbox(self):
        root = self.get("inbox")["Folder"]
        folders = []
        seen = set()
        for folder in root.get("Folders") or []:
            for key, group in (("inbox_s", "Входящие фактуры"), ("inbox_v", "Входящие документы проводок")):
                if any(str(folder.get(field, "")).strip("/").casefold() == key for field in ("Name", "Path", "Id")):
                    folders.append((folder, group))
        while folders:
            folder, group = folders.pop()
            identifier = checked_id(folder["Id"])
            if identifier in seen:
                continue
            seen.add(identifier)
            contents = folder if "Files" in folder and "Folders" in folder else self.get("inbox/" + identifier)["Folder"]
            for entry in contents.get("Files") or []:
                archive_id = entry.get("ArchiveFileId")
                yield Original(entry["Name"], group, archive_id or entry["Id"], "archive" if archive_id else "inbox")
            folders.extend((child, group) for child in contents.get("Folders") or [])

    def linked(self, resource, key, group):
        page = 1
        seen = set()
        while True:
            result = self.get(resource, params={"page": page, "limit": 100})
            rows = result[key] or []
            new = False
            for row in rows:
                identifier = row["FileId"]
                if identifier in seen:
                    continue
                seen.add(identifier)
                new = True
                reference = row.get("SupplierName") or row.get("VoucherDescription") or ""
                label = f"{group} · {reference}" if reference else group
                yield Original(row.get("Name") or identifier, label, identifier, "archive")
            pages = (result.get("MetaInformation") or {}).get("@TotalPages")
            if (pages is not None and page >= int(pages)) or (pages is None and len(rows) < 100):
                return
            if not new:
                raise ValueError("Fortnox повторил страницу списка.")
            page += 1

    def list_files(self):
        files, problems = {}, []
        for label, rows in (
                ("Входящие", self.inbox()),
                ("Фактуры", self.linked("supplierinvoicefileconnections", "SupplierInvoiceFileConnections", "Фактуры поставщиков")),
                ("Проводки", self.linked("voucherfileconnections", "VoucherFileConnections", "Вложения проводок"))):
            try:
                for row in rows:
                    if not Path(row.name).suffix or Path(row.name).suffix.lower() in EXTENSIONS:
                        files[row.file_id] = row
            except (ValueError, KeyError, requests.RequestException) as error:
                problems.append(f"{label}: {error}")
        return list(files.values()), problems

    def download(self, item):
        return self.get(item.resource + "/" + checked_id(item.file_id), binary=True)


def export_files(paths):
    """Yield a name and a deferred bounded read; never extract archive paths."""
    for path in map(Path, paths):
        if path.suffix.lower() != ".zip":
            yield Original(path.name, "Выгрузка Fortnox"), lambda p=path: read_file(p)
            continue
        try:
            with zipfile.ZipFile(path) as archive:
                members = archive.infolist()
                if sum(member.file_size for member in members) > 1024 ** 3:
                    raise ValueError("Выгрузка больше 1 ГБ после распаковки. Выберите меньший период.")
                found = False
                for info in members:
                    if info.is_dir() or info.filename.startswith("__MACOSX/"):
                        continue
                    name = Path(info.filename).name
                    if Path(name).suffix.lower() in EXTENSIONS:
                        found = True
                        def read_member(member=info):
                            if member.file_size > MAX_FILE:
                                raise ValueError("Оригинал больше 25 МБ.")
                            with archive.open(member) as stream:
                                return stream.read(MAX_FILE + 1)
                        yield Original(name, path.name), read_member
                if not found:
                    raise ValueError("В архиве отсутствуют оригиналы PDF, JPEG или PNG.")
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            def failed(message=str(error)):
                raise ValueError(message)
            yield Original(path.name, "Выгрузка Fortnox"), failed


def read_file(path):
    with path.open("rb") as stream:
        return stream.read(MAX_FILE + 1)


def imported_ids(store, tenant):
    store.conn.execute("""CREATE TABLE IF NOT EXISTS fortnox_originals(
        tenant TEXT NOT NULL, file_id TEXT NOT NULL, sha256 TEXT NOT NULL,
        PRIMARY KEY(tenant,file_id))""")
    return {row[0] for row in store.conn.execute("SELECT file_id FROM fortnox_originals WHERE tenant=?", (tenant,))}


def matching_keys(fields):
    def normalized(key):
        value = " ".join(str(fields.get(key) or "").casefold().split())
        return value if value != "unknown" else ""
    supplier = normalized("supplier_name")
    if not supplier:
        return set()
    keys = set()
    number = normalized("invoice_number")
    if number:
        keys.add(("number", supplier, number))
    amount = parse_invoice_money(fields.get("gross_amount"))
    date, currency = normalized("document_date"), normalized("currency_code")
    if date and currency and amount is not None and amount.is_finite():
        keys.add(("amount", supplier, date, currency, amount))
    return keys


def import_originals(root, entries, snapshot, tenant="", recognizer=recognize_invoice):
    root.parent.mkdir(parents=True, exist_ok=True)
    store = IncomingStore(root, None)
    added = skipped = 0
    errors = []
    try:
        done = imported_ids(store, tenant)
        hashes = {a.get("sha256") for doc in snapshot for a in doc.get("attachments") or []}
        hashes.update(value for doc in snapshot for value in doc.get("required_attachment_sha256") or [])
        hashes.update(doc.get("file_sha256") for doc in snapshot)
        matches = set()
        for doc in snapshot:
            matches.update(matching_keys(doc))
        for row in store.conn.execute("SELECT payload_json FROM revisions r WHERE revision="
                                      "(SELECT MAX(revision) FROM revisions WHERE document_id=r.document_id)"):
            matches.update(matching_keys(json.loads(row[0])))
        for item, read in entries:
            try:
                if item.file_id and item.file_id in done:
                    skipped += 1
                    continue
                content = read()
                if len(content) > MAX_FILE:
                    raise ValueError("Оригинал больше 25 МБ.")
                suffix = next((ext for magic, ext in ((b"%PDF-", ".pdf"), (b"\xff\xd8\xff", ".jpg"),
                                                       (b"\x89PNG\r\n\x1a\n", ".png")) if content.startswith(magic)), None)
                if not suffix:
                    raise ValueError("Ожидался оригинал PDF, JPEG или PNG.")
                sha = hashlib.sha256(content).hexdigest()
                known = sha in hashes or store.conn.execute(
                    "SELECT 1 FROM documents WHERE sha256=? UNION ALL "
                    "SELECT 1 FROM mail_excluded_pdfs WHERE sha256=?", (sha, sha)).fetchone()
                created = False
                if not known:
                    with tempfile.TemporaryDirectory() as folder:
                        original = Path(folder) / ("original" + suffix)
                        original.write_bytes(content)
                        try:
                            result = recognizer([original], allow_ai=False)
                        except (OSError, RuntimeError, ValueError):
                            result = {"fields": {}, "state": "failed", "errors": ["Требуется повторное распознавание."]}
                    fields = result["fields"]
                    keys = matching_keys(fields)
                    if keys & matches:
                        fields.setdefault("review_reasons", []).append(
                            "Возможный дубль: совпадают поставщик и номер либо поставщик, дата, валюта и сумма. "
                            "Сверьте с документом из почты или реестра перед подтверждением расхода.")
                    created = store.add_original(content, item.name, result, suffix, provenance={
                        "source": "Fortnox", "group": item.group, "tenant": tenant, "file_id": item.file_id})
                    matches.update(keys)
                if item.file_id:
                    with store.conn:
                        store.conn.execute("INSERT OR IGNORE INTO fortnox_originals VALUES (?,?,?)",
                                           (tenant, item.file_id, sha))
                    done.add(item.file_id)
                hashes.add(sha)
                if created:
                    added += 1
                else:
                    skipped += 1
            except (ValueError, OSError, RuntimeError, zipfile.BadZipFile, requests.RequestException) as error:
                errors.append(f"{item.name}: {error}")
    finally:
        store.conn.close()
    return added, skipped, errors
