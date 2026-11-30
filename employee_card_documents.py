"""Private attachments in the employee-card database."""
import base64
import hashlib
import hmac
import io
import json
import os
from pathlib import PureWindowsPath

from cryptography.fernet import InvalidToken
from PIL import Image

from employee_cards import CardError, CardUnavailable, DOCUMENT_KINDS, DOCUMENT_MAX_BYTES, cipher


def document_metadata(key, row, employee_id):
    try:
        info = json.loads(key.decrypt(row["metadata"]))
        if info["employee_id"] != employee_id:
            raise CardUnavailable("Нарушена привязка документа к сотруднику.")
    except (InvalidToken, KeyError, ValueError) as error:
        raise CardUnavailable("Не удалось прочитать защищённый документ.") from error
    return info


def list_documents(conn, employee_id):
    key = cipher()
    rows = conn.execute("SELECT id,metadata FROM employee_card_documents WHERE employee_id=? ORDER BY id DESC",
                        (employee_id,))
    return [public_info(row["id"], document_metadata(key, row, employee_id)) for row in rows]


def public_info(document_id, info):
    return {"id": document_id, "kind": info["kind"], "name": info["name"]}


def add_document(conn, employee_id, data):
    if not isinstance(data, dict):
        raise CardError("Выберите файл и тип документа.")
    kind, name, encoded = data.get("kind"), data.get("name"), data.get("content")
    if not isinstance(kind, str) or kind not in DOCUMENT_KINDS:
        raise CardError("Выберите тип документа.")
    if (not isinstance(name, str) or not 1 <= len(name) <= 200 or PureWindowsPath(name).name != name
            or PureWindowsPath(name).is_reserved() or any(ord(c) < 32 or c in '<>:"|?*' for c in name)):
        raise CardError("Недопустимое имя файла.")
    if not isinstance(encoded, str) or len(encoded) > 4 * ((DOCUMENT_MAX_BYTES + 2) // 3):
        raise CardError("Размер документа должен быть до 10 МБ.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise CardError("Некорректное содержимое файла.") from None
    if not 0 < len(raw) <= DOCUMENT_MAX_BYTES:
        raise CardError("Размер документа должен быть от 1 байта до 10 МБ.")
    suffix = PureWindowsPath(name).suffix.lower()
    if suffix == ".pdf":
        if not raw.startswith(b"%PDF-") or b"%%EOF" not in raw[-2048:]:
            raise CardError("Файл не распознан как PDF.")
    else:
        try:
            with Image.open(io.BytesIO(raw)) as image:
                if image.format != {".jpeg": "JPEG", ".jpg": "JPEG", ".png": "PNG"}.get(suffix):
                    raise CardError("Выберите фотографию JPEG, PNG или документ PDF.")
                image.verify()
        except (OSError, SyntaxError, Image.DecompressionBombError):
            raise CardError("Не удалось прочитать фотографию. Выберите JPEG, PNG или PDF.") from None

    key = cipher()
    existing = conn.execute("SELECT metadata FROM employee_card_documents WHERE employee_id=? LIMIT 1",
                            (employee_id,)).fetchone()
    if existing is not None:
        document_metadata(key, existing, employee_id)
    digest = hashlib.sha256(raw).hexdigest()
    identity = f"{employee_id}:{kind}:{digest}".encode()
    fingerprint = hmac.digest(os.environ["SMARTREPORT_EMPLOYEE_CARD_KEY"].encode(), identity, "sha256")
    info = dict(employee_id=employee_id, name=name, kind=kind, digest=digest)
    conn.execute("""INSERT INTO employee_card_documents(employee_id,fingerprint,metadata,content) VALUES(?,?,?,?)
                    ON CONFLICT(employee_id,fingerprint) DO NOTHING""",
                 (employee_id, fingerprint, key.encrypt(json.dumps(info).encode()), key.encrypt(raw)))
    row = conn.execute("SELECT id,metadata FROM employee_card_documents WHERE employee_id=? AND fingerprint=?",
                       (employee_id, fingerprint)).fetchone()
    return public_info(row["id"], document_metadata(key, row, employee_id))


def download_document(conn, employee_id, document_id):
    row = conn.execute("SELECT metadata,content FROM employee_card_documents WHERE employee_id=? AND id=?",
                       (employee_id, document_id)).fetchone()
    if row is None:
        raise CardError("Документ сотрудника не найден.")
    key = cipher()
    info = document_metadata(key, row, employee_id)
    try:
        raw = key.decrypt(row["content"])
    except InvalidToken:
        raise CardUnavailable("Не удалось прочитать файл.") from None
    if hashlib.sha256(raw).hexdigest() != info["digest"]:
        raise CardUnavailable("Содержимое файла не соответствует карточке.")
    return base64.b64encode(raw).decode("ascii")
