"""Read-only mail grouping for the expense register. Never merge expense records."""
from dataclasses import dataclass
import json


def mail_groups(store):
    """Keep distinct messages separate even when they share an attachment."""
    groups = {}
    if store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_pdf_index'").fetchone():
        for key, raw in store.conn.execute("SELECT message_sha256,pdf_hashes FROM mail_pdf_index"):
            try:
                hashes = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(hashes, list) and len(hashes) > 1:
                groups[key] = {sha for sha in hashes if isinstance(sha, str)}
    # Older archive snapshots from mail_import and mail_intake can include IMAP identities.
    by_hash = {}
    for doc_id, sha, raw in store.conn.execute("""
            SELECT id,sha256,CASE WHEN json_valid(source_json)
                THEN json_extract(source_json,'$.sources') END FROM documents"""):
        by_hash[sha] = doc_id
        if not isinstance(raw, str) or not raw.startswith("["):
            continue
        for source in json.loads(raw):
            if not isinstance(source, dict):
                continue
            epoch = source.get("uidvalidity") or source.get("epoch")
            if not epoch or not source.get("uid"):
                continue
            key = json.dumps([source.get("mailbox"), source.get("folder"), str(epoch), str(source["uid"])])
            groups.setdefault(key, set()).add(sha)
    return {key: tuple(sorted(by_hash[sha] for sha in hashes if sha in by_hash))
            for key, hashes in groups.items() if len(hashes & by_hash.keys()) > 1}


@dataclass(frozen=True)
class MailProgress:
    key: str
    ids: tuple
    supplier: str
    numbers: str
    accounted: int
    ignored: int
    outside: int

    @property
    def done(self):
        return self.accounted + self.ignored

    @property
    def summary(self):
        result = f"Обработано {self.done} из {len(self.ids)}"
        return result + (f" · вне периода {self.outside}" if self.outside else "")

    @property
    def description(self):
        details = f"Учтено {self.accounted} · Исключено {self.ignored}"
        if self.outside:
            details += f" · Вне периода {self.outside} (статус не проверен)"
        return f"{self.supplier} · {self.summary}\n{details}\n{self.numbers}"


def mail_progress(groups, documents, status_key):
    visible = {d["incoming_document_id"]: d for d in documents if d.get("incoming_document_id")}
    rows = []
    for key, ids in groups.items():
        members = [visible[i] for i in ids if i in visible]
        if not members:
            continue
        suppliers = list(dict.fromkeys(d["supplier_name"] for d in members if d.get("supplier_name")))
        title = " / ".join(suppliers) or "Письмо с PDF"
        numbers = ", ".join("№ " + str(d.get("invoice_number") or "—") for d in members)
        statuses = [status_key(doc) for doc in members]
        rows.append(MailProgress(key, ids, title, numbers, statuses.count("accounted"),
                                 statuses.count("ignored"), len(ids) - len(members)))
    return sorted(rows, key=lambda group: (group.done == len(group.ids), -max(group.ids)))


def refresh_mail_filter(combo, groups):
    from PyQt6.QtCore import QSignalBlocker, Qt
    selected = combo.currentData()
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem(f"Все документы · писем с несколькими PDF — {len(groups)}", None)
        for group in groups:
            combo.addItem(f"{group.summary} · {group.supplier} · {group.numbers}", group.key)
            combo.setItemData(combo.count() - 1, group.description, Qt.ItemDataRole.ToolTipRole)
        combo.setCurrentIndex(max(0, combo.findData(selected)))
        combo.setVisible(bool(groups))
        combo.setToolTip(combo.currentData(Qt.ItemDataRole.ToolTipRole) or
                         "Выберите письмо, чтобы показать его документы в текущих фильтрах.")
    return next((g for g in groups if g.key == combo.currentData()), None)
