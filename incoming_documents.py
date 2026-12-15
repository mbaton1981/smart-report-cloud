"""Reviewed object costs delivered through the ordinary versioned expense outbox."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import ExitStack
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from expense_documents import decimal_text, parse_invoice_money
from expense_categories import confirmed_expense_category
from offline_review import APPLICATION_ID, EDITABLE, OfflineReviewStore, ReviewError, current_classification, digest, packed


def enabled():
    return os.environ.get("SMARTREPORT_INCOMING_DOCUMENTS", "1") == "1"


class IncomingStore(OfflineReviewStore):
    @classmethod
    def open_readonly(cls, root: Path, host):
        root = Path(root)
        if not root.is_absolute():
            raise ReviewError("Не определён абсолютный путь входящих документов.")
        root = root.resolve()
        path = root / "review.sqlite3"
        if not path.is_file():
            raise ReviewError("Локальная база входящих документов отсутствует; проверить её не удалось.")
        with path.open("rb") as database:
            header = database.read(20)
        with ExitStack() as pins:
            if header[18:20] == b"\x02\x02":
                if os.name != "nt":
                    raise ReviewError("Безопасное чтение активной WAL-базы доступно только в Windows.")
                try:
                    pins.enter_context(Path(str(path) + "-wal").open("rb"))
                    pins.enter_context(Path(str(path) + "-shm").open("rb"))
                except FileNotFoundError:
                    raise ReviewError("База входящих использует WAL, но служебные файлы недоступны; "
                                      "проверить её без изменений не удалось.") from None
            conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=15)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                if conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
                    raise ReviewError("Локальная база входящих документов имеет неверный тип.")
                instance = cls.__new__(cls)
                instance.host, instance.root, instance.conn = host, root, conn
                return instance
            except (sqlite3.Error, ReviewError):
                conn.close()
                raise

    def __init__(self, root: Path, host):
        self.host = host
        super().__init__(root)
        with self.conn:
            self.conn.execute("""CREATE TABLE IF NOT EXISTS deliveries(
                document_id INTEGER PRIMARY KEY REFERENCES documents,
                state TEXT NOT NULL CHECK(state IN ('queued')),
                client_id TEXT NOT NULL UNIQUE)""")
            self.conn.execute("""CREATE TABLE IF NOT EXISTS mail_epoch(
                folder TEXT PRIMARY KEY, epoch TEXT NOT NULL)""")
            self.conn.execute("""CREATE TABLE IF NOT EXISTS mail_messages(
                folder TEXT NOT NULL, epoch TEXT NOT NULL, uid INTEGER NOT NULL,
                sha256 TEXT NOT NULL, PRIMARY KEY(folder,epoch,uid))""")
            self.conn.execute("""CREATE TABLE IF NOT EXISTS mail_pdf_index(
                message_sha256 TEXT PRIMARY KEY, pdf_hashes TEXT NOT NULL)""")
            self.conn.execute("""CREATE TABLE IF NOT EXISTS mail_excluded_pdfs(
                sha256 TEXT PRIMARY KEY, reason TEXT NOT NULL)""")
            self.conn.execute("""CREATE TABLE IF NOT EXISTS document_actions(
                document_id INTEGER NOT NULL REFERENCES documents,
                revision INTEGER NOT NULL, action TEXT NOT NULL
                CHECK(action IN ('ignore','later','expense')),
                created_at TEXT NOT NULL, PRIMARY KEY(document_id,revision))""")
            self.conn.execute("""
                INSERT OR IGNORE INTO mail_excluded_pdfs(sha256,reason)
                SELECT d.sha256,'Не фактура' FROM documents d
                WHERE (SELECT action FROM document_actions a
                       WHERE a.document_id=d.id ORDER BY revision DESC LIMIT 1)='ignore'
            """)

    def objects(self):
        provider = getattr(self.host, "incoming_allocation_objects", None)
        if provider:
            return provider()
        return list(self.host._expense_objects)

    def allocation_proposal(self, document_id):
        from document_costs import propose_object_allocations
        from expense_categories import CATEGORY_UNCLASSIFIED
        from expense_category_automation import propose_document_categories
        base, objects = self.base(document_id), self.objects()
        proposal = propose_object_allocations(base, objects)
        # Older clients marked a numbered order with a blank project as ambiguous.
        # Re-read its original rather than clearing a flag that could also mean a conflicting total.
        if proposal["errors"] and any(order.get("ambiguous") and order.get("order_id")
                                      and not (order.get("original_marker") or order.get("project_code"))
                                      for order in base.get("order_proposals") or []):
            from invoice_processing import recognize_invoice
            try:
                reread = recognize_invoice([self.original(document_id)], allow_ai=False)
            except (OSError, ValueError, ReviewError):
                reread = None
            if reread and not reread["errors"]:
                fresh = reread["fields"]
                if (base.get("invoice_number") and fresh.get("invoice_number") == base["invoice_number"]
                        and fresh.get("currency_code") == base.get("currency_code")
                        and all(parse_invoice_money(fresh.get(key)) == parse_invoice_money(base.get(key))
                                for key in ("net_amount", "vat_amount", "rounding_amount", "amount_due"))):
                    proposal = propose_object_allocations(fresh, objects)
        if proposal["parts"] and not proposal["errors"] and any(
                part.get("expense_category") == CATEGORY_UNCLASSIFIED for part in proposal["parts"]):
            allocations = [dict(part, rounding_amount=part.get("rounding")) for part in proposal["parts"]]
            try:
                paths = [self.original(document_id)]
            except (ReviewError, OSError, ValueError):
                paths = []
            suggestions = propose_document_categories(dict(base, allocations=allocations), objects, paths)
            provider = getattr(self.host, "incoming_category_suggestions", None)
            if provider:
                provider({document_id: suggestions})
            for index, suggestion in suggestions.items():
                part = proposal["parts"][index]
                if (part["expense_category"] == CATEGORY_UNCLASSIFIED
                        and suggestion["category"] != CATEGORY_UNCLASSIFIED and suggestion["content"]):
                    part.update(expense_category=suggestion["category"], expense_category_source="suggested",
                                expense_category_evidence=suggestion["evidence"], content=suggestion["content"])
        return proposal

    @staticmethod
    def allocations(payload):
        if "allocations" in payload:
            return payload["allocations"]
        return ([{"object_id": payload["object_id"], "gross_amount": payload.get("gross_amount")}]
                if payload.get("object_id") is not None else [])

    @staticmethod
    def merge_matching_allocations(payload):
        parts = IncomingStore.allocations(payload)
        merged = []
        assigned = {}
        for part in parts:
            target = part.get("object_id")
            destination = part.get("destination") or ("object" if target is not None else "unselected")
            category, source = confirmed_expense_category(
                part.get("expense_category"), part.get("expense_category_source"),
            )
            gross = parse_invoice_money(part.get("gross_amount"))
            if destination != "object" or target is None or gross is None or not gross.is_finite() or gross <= 0:
                merged.append(part)
                continue
            key = (target, category, source)
            previous = assigned.get(key)
            if previous is None:
                copy = dict(part)
                assigned[key] = copy
                merged.append(copy)
                continue
            previous["gross_amount"] = decimal_text(parse_invoice_money(previous["gross_amount"]) + gross)
            for money in ("net_amount", "vat_amount", "rounding_amount"):
                left, right = (parse_invoice_money(row.get(money)) for row in (previous, part))
                if money == "rounding_amount" and all(row.get("net_amount") is not None and row.get("vat_amount") is not None
                                                     for row in (previous, part)):
                    left, right = left or Decimal(0), right or Decimal(0)
                previous[money] = decimal_text(left + right) if (
                    left is not None and right is not None and left.is_finite() and right.is_finite()) else None
            for detail in ("note", "expense_category_evidence"):
                text = "; ".join(dict.fromkeys(str(row.get(detail) or "").strip()
                                               for row in (previous, part) if row.get(detail)))
                if text:
                    previous[detail] = text[:500]
        return {**payload, "allocations": merged}

    def clean_payload(self, payload):
        cleaned = super().clean_payload({key: value for key, value in payload.items()
                                         if key not in ("allocations", "server_version", "payment_receipt_id",
                                                        "conflict_revision")})
        receipt_id = payload.get("payment_receipt_id")
        if receipt_id is not None:
            if type(receipt_id) is not int or receipt_id <= 0:
                raise ReviewError("Выберите чек из входящих документов.")
            cleaned["payment_receipt_id"] = receipt_id
        parts = self.allocations(payload)
        if not isinstance(parts, list) or len(parts) > 100:
            raise ReviewError("Распределение: не более 100 строк.")
        cleaned["allocations"] = []
        for part in parts:
            if not isinstance(part, dict):
                raise ReviewError("Некорректная строка распределения.")
            raw = part.get("gross_amount")
            amount = parse_invoice_money(raw)
            if raw not in (None, "") and (amount is None or not amount.is_finite()):
                raise ReviewError("Некорректная сумма распределения.")
            object_id = part.get("object_id")
            destination = part.get("destination") or ("object" if object_id is not None else "unselected")
            if destination not in {"object", "company", "unselected"}:
                raise ReviewError("Выберите общие расходы фирмы или объект.")
            if destination == "company" and object_id is not None:
                raise ReviewError("Общие расходы фирмы не должны быть привязаны к объекту.")
            if destination == "object" and object_id is None:
                raise ReviewError("Выберите объект для этой части.")
            cleaned["allocations"].append({"destination": destination, "object_id": object_id,
                                           "gross_amount": decimal_text(amount)})
            allocation_id = part.get("allocation_id")
            if allocation_id is not None:
                if type(allocation_id) is not int or allocation_id <= 0:
                    raise ReviewError("Неверный номер сохранённой доли. Откройте актуальное распределение.")
                cleaned["allocations"][-1]["allocation_id"] = allocation_id
            for key, limit in (("note", 500), ("expense_category", 100), ("expense_category_evidence", 500)):
                if key in part:
                    value = part[key]
                    if value is not None and (not isinstance(value, str) or len(value) > limit):
                        raise ReviewError("Некорректное примечание или категория части.")
                    cleaned["allocations"][-1][key] = value
            if "expense_category_source" in part:
                category, source = confirmed_expense_category(part.get("expense_category"), part["expense_category_source"])
                cleaned["allocations"][-1].update(expense_category=category, expense_category_source=source)
            for key in ("net_amount", "vat_amount", "rounding_amount"):
                if key in part:
                    value = parse_invoice_money(part[key])
                    if part[key] not in (None, "") and (value is None or not value.is_finite()):
                        raise ReviewError("Некорректная сумма net, НДС или округления части.")
                    cleaned["allocations"][-1][key] = decimal_text(value)
            saved = cleaned["allocations"][-1]
            if all(saved.get(key) is not None for key in ("net_amount", "vat_amount", "gross_amount")):
                net, vat = (parse_invoice_money(saved[key]) for key in ("net_amount", "vat_amount"))
                rounding = parse_invoice_money(saved.get("rounding_amount")) or 0
                if net + vat + rounding != amount:
                    raise ReviewError("Net + НДС + отдельное округление части не совпадают с её итогом.")
        cleaned["object_id"] = (cleaned["allocations"][0]["object_id"]
                                if len(cleaned["allocations"]) == 1 else None)
        if payload.get("server_version") is not None:
            cleaned["server_version"] = payload["server_version"]
        return cleaned

    def current_review(self, document_id):
        revision, payload = self.latest(document_id)
        card = self.card(document_id)
        if card:
            payload = dict(payload)
            payload.pop("server_version", None)
        delivered = card and self.conn.execute("SELECT 1 FROM deliveries WHERE document_id=?",
                                               (document_id,)).fetchone()
        pending = dict(self.host.incoming_delivery_pending(card["client_id"]) or {}) if delivered else {}
        rejected_update = (pending.get("state") == "conflict" and pending.get("operation") == "upsert"
                           and type(pending.get("server_document_id")) is int
                           and type(pending.get("revision")) is int)
        if delivered and (not pending or rejected_update):
            try:
                existing = self._existing(card["client_id"])
            except ValueError:
                return revision, payload
            if (existing and existing.get("allocation_basis") != "net"
                    and (not pending or pending["server_document_id"] == existing.get("id"))):
                payload = dict(payload)
                for key in EDITABLE:
                    if key in existing:
                        payload[key] = existing[key]
                payload["confirmed_type"] = existing.get("document_type")
                payload["allocations"] = [{"destination": row.get("destination") or
                                           ("object" if row.get("object_id") is not None else "company"),
                                           "object_id": row.get("object_id"),
                                           "gross_amount": row.get("gross_amount"),
                                           **{key: row[key] for key in (
                                               "allocation_id", "net_amount", "vat_amount", "rounding_amount",
                                               "note", "expense_category", "expense_category_source", "expense_category_evidence",
                                           )
                                              if key in row}}
                                          for row in existing.get("allocations", [])]
                payload["object_id"] = (payload["allocations"][0]["object_id"]
                                        if len(payload["allocations"]) == 1 else None)
                payload["server_version"] = existing["sync_version"]
                if rejected_update:
                    payload["conflict_revision"] = pending["revision"]
        return revision, payload

    def save(self, document_id, payload, expected_revision):
        cleaned = self.clean_payload(payload)
        card = self.card(document_id)
        if card is None:
            return self.save_revision(document_id, cleaned, expected_revision)
        if cleaned.get("payment_receipt_id") != json.loads(card["payload_json"]).get("payment_receipt_id"):
            raise ReviewError("Чек к уже учтённому расходу меняется из его карточки в реестре.")
        pending = dict(self.host.incoming_delivery_pending(card["client_id"]) or {})
        conflict_revision = payload.get("conflict_revision")
        if pending or conflict_revision is not None:
            if (type(conflict_revision) is not int or pending.get("state") != "conflict"
                    or pending.get("operation") != "upsert"
                    or pending.get("revision") != conflict_revision):
                raise ReviewError("Очередь передачи изменилась. Откройте актуальное распределение.")
        existing = self._existing(card["client_id"], required=True)
        if (not existing or cleaned.get("server_version") is None
                or cleaned["server_version"] != existing["sync_version"]):
            raise ReviewError("Распределение изменилось. Откройте актуальное распределение; правки не отправлены.")
        if existing.get("allocation_basis") == "net":
            raise ReviewError("Распределение без НДС редактируется в карточке фактуры в разделе «Расходы».")
        if pending and pending.get("server_document_id") != existing.get("id"):
            raise ReviewError("Проверьте связь правки с фактурой в обычном реестре.")
        problems = self.issues(document_id, cleaned)
        if problems:
            raise ReviewError("\n".join(problems))
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            revision, previous = self.latest(document_id)
            if revision != expected_revision:
                raise ReviewError("Карточка изменена в другом окне. Обновите распределение.")
            changes = {key: {"before": previous.get(key), "after": value}
                       for key, value in cleaned.items() if previous.get(key) != value}
            changes["_server_before"] = existing
            self.conn.execute("INSERT INTO revisions VALUES (?,?,?,?,?)", (
                document_id, revision + 1, packed(cleaned),
                packed(changes),
                datetime.now(timezone.utc).isoformat()))
            self.conn.execute("UPDATE register SET payload_json=?,revision=? WHERE document_id=?",
                              (packed(cleaned), revision + 1, document_id))
            if conflict_revision is None:
                self.conn.execute("DELETE FROM deliveries WHERE document_id=?", (document_id,))
        self.deliver(self.card(document_id), conflict_revision=conflict_revision)
        return revision + 1

    def action(self, document_id):
        row = self.conn.execute("SELECT revision,action FROM document_actions WHERE document_id=? "
                                "ORDER BY revision DESC LIMIT 1", (document_id,)).fetchone()
        return (row["revision"], row["action"]) if row else (0, None)

    def set_action(self, document_id, action, expected_revision):
        if action not in ("ignore", "later", "expense"):
            raise ReviewError("Неизвестное действие документа.")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.base(document_id)
            revision, previous = self.action(document_id)
            if revision != expected_revision:
                raise ReviewError("Статус изменён в другом окне. Откройте документ заново.")
            if self.card(document_id):
                raise ReviewError("Расход уже создан: статус не отменяет расход. Измените существующую запись.")
            sha = self.conn.execute("SELECT sha256 FROM documents WHERE id=?", (document_id,)).fetchone()["sha256"]
            if previous == action:
                if action == "ignore":
                    self.conn.execute("INSERT OR REPLACE INTO mail_excluded_pdfs VALUES (?,?)",
                                      (sha, "Не фактура"))
                else:
                    self.conn.execute("DELETE FROM mail_excluded_pdfs WHERE sha256=?", (sha,))
                return revision
            self.conn.execute("INSERT INTO document_actions VALUES (?,?,?,?)", (
                document_id, revision + 1, action, datetime.now(timezone.utc).isoformat()))
            if action == "ignore":
                self.conn.execute("INSERT OR REPLACE INTO mail_excluded_pdfs VALUES (?,?)",
                                  (sha, "Не фактура"))
            else:
                self.conn.execute("DELETE FROM mail_excluded_pdfs WHERE sha256=?", (sha,))
        return revision + 1

    def exclusion_reason(self, document_id):
        row = self.conn.execute("""
            SELECT e.reason FROM documents d
            JOIN mail_excluded_pdfs e ON e.sha256=d.sha256
            WHERE d.id=?
        """, (document_id,)).fetchone()
        return row["reason"] if row else None

    def cost_fields(self, document_id):
        from document_costs import extract_cost_fields
        base = self.base(document_id)
        if base.get("object_cost_fields"):
            return base["object_cost_fields"]
        return extract_cost_fields([{"page": 1, "text": base.get("raw_text") or ""}], base)

    def payment_receipt_parent(self, document_id):
        row = self.conn.execute(
            "SELECT document_id FROM register WHERE json_extract(payload_json, '$.payment_receipt_id')=?",
            (document_id,),
        ).fetchone()
        return row[0] if row else None

    def payment_receipt_candidates(self, document_id, invoice):
        base = self.base(document_id)
        if (base.get("document_type") != "invoice" or not base.get("prepaid")
                or parse_invoice_money(base.get("amount_due")) != Decimal(0)):
            return []
        supplier = str(invoice.get("supplier_name") or "").strip().casefold()
        amount = parse_invoice_money(invoice.get("gross_amount"))
        currency = invoice.get("currency_code")
        date_value = invoice.get("document_date")
        if not supplier or not date_value or not currency or currency == "UNKNOWN" or amount is None or amount <= 0:
            return []
        candidates = []
        for row in self.conn.execute(
            "SELECT id FROM documents WHERE id<>? AND json_extract(base_json, '$.document_type')='receipt' ORDER BY id",
            (document_id,),
        ):
            receipt_id = row[0]
            receipt = self.base(receipt_id)
            if (receipt.get("document_type") == "receipt" and not self.card(receipt_id)
                    and self.payment_receipt_parent(receipt_id) in (None, document_id)
                    and self.action(receipt_id)[1] != "ignore"
                    and str(receipt.get("supplier_name") or "").strip().casefold() == supplier
                    and receipt.get("currency_code") == currency and receipt.get("document_date") == date_value
                    and parse_invoice_money(receipt.get("gross_amount")) == amount):
                candidates.append(receipt_id)
        return candidates

    def transfer(self, document_id, expected_revision):
        if self.payment_receipt_parent(document_id) is not None:
            raise ReviewError("Чек уже используется как подтверждение оплаты. Второй расход не создан.")
        if self.action(document_id)[1] in ("ignore", "later"):
            raise ReviewError("Сначала выберите «Учесть как расход».")
        revision, reviewed = self.latest(document_id)
        if revision != expected_revision or not revision:
            raise ReviewError("Сохраните актуальные исправления перед добавлением.")
        problems = self.issues(document_id, reviewed)
        if problems:
            raise ReviewError("\n".join(problems))
        if getattr(self.host, "_incoming_costs_supported", False) is None:
            try:
                self.host.refresh_incoming_capabilities()
            except (OSError, ValueError, RuntimeError) as error:
                self.host._incoming_costs_supported = None
                raise ReviewError("Не удалось проверить поддержку сервера. Обновите соединение и повторите передачу.") from error
        if not getattr(self.host, "_incoming_costs_supported", False):
            raise ReviewError("Сервер ещё не поддерживает расходы объекта без платёжных условий. "
                              "Обновите соединение с сервером; черновик и PDF сохранены.")
        self._check_existing_register(document_id, reviewed)
        if self.action(document_id)[1] is None:
            action_revision, _ = self.action(document_id)
            self.set_action(document_id, "expense", action_revision)
        card = self.card(document_id)
        if card is None:
            import uuid
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                if self.latest(document_id)[0] != revision:
                    raise ReviewError("Черновик изменён в другом окне. Откройте его заново.")
                if self.action(document_id)[1] in ("ignore", "later"):
                    raise ReviewError("Статус изменён: сначала выберите «Учесть как расход».")
                if self.card(document_id) is None:
                    if self.payment_receipt_parent(document_id) is not None:
                        raise ReviewError("Чек уже используется как подтверждение оплаты.")
                    linked_client = self._check_existing_register(document_id, reviewed)
                    receipt_id = reviewed.get("payment_receipt_id")
                    if receipt_id is not None:
                        if receipt_id not in self.payment_receipt_candidates(document_id, reviewed):
                            raise ReviewError("Чек больше не доступен или его реквизиты отличаются. Сверьте оригиналы.")
                        receipt_sha = self.conn.execute("SELECT sha256 FROM documents WHERE id=?", (receipt_id,)).fetchone()[0]
                        try:
                            snapshot = self.host.incoming_register_snapshot()
                        except ValueError as error:
                            raise ReviewError(str(error)) from error
                        for existing in snapshot:
                            if (receipt_sha in (existing.get("required_attachment_sha256") or [])
                                    or any(item.get("sha256") == receipt_sha for item in existing.get("attachments") or [])):
                                raise ReviewError("Чек уже есть в реестре или очереди. Сверьте существующий расход.")
                    if linked_client and self.conn.execute(
                            "SELECT 1 FROM register WHERE client_id=?", (linked_client,)).fetchone():
                        raise ReviewError("Этот оригинал уже связан с другой карточкой. "
                                          "Нужна ручная сверка, второй расход не создан.")
                    # Совпавший оригинал связывает карточку с существующей записью реестра:
                    # перенос обновляет её по текущей версии, второй расход не создаётся.
                    self.conn.execute("""INSERT INTO register
                        (document_id,client_id,revision,business_key,payload_json,sha256,debt_amount,created_at)
                        VALUES (?,?,?,?,?,?,?,?)""", (
                            document_id, linked_client or uuid.uuid4().hex, revision, str(document_id),
                            packed(reviewed),
                            digest(self.original(document_id).read_bytes()), "0.00",
                            datetime.now(timezone.utc).isoformat()))
            card = self.card(document_id)
        return self.deliver(card, confirming=True)

    def latest(self, document_id):
        revision, payload = super().latest(document_id)
        if revision == 0:
            base = self.base(document_id)
            costs = self.cost_fields(document_id)
            tax_decision = base.get("document_type") == "tax_decision"
            reviewed = bool(self.allocations(payload) or payload.get("confirmed_type")
                            or payload.get("original_checked"))
            for key in EDITABLE:
                manual = any(source.get("kind") == "manual"
                             for source in base.get("field_sources", {}).get(key, []))
                if key in costs and not (reviewed or manual):
                    # Устаревший пустой снимок cost_fields (поле распозналось позже
                    # снимка) не должен затирать сохранённое значение фактуры/чека.
                    if (not tax_decision and costs[key] in (None, "", "UNKNOWN")
                            and payload.get(key) not in (None, "", "UNKNOWN")):
                        continue
                    payload[key] = costs[key]
            amounts = [parse_invoice_money(base.get(key)) for key in ("net_amount", "vat_amount")]
            gross_manual = any(source.get("kind") == "manual"
                               for source in base.get("field_sources", {}).get("gross_amount", []))
            if (not reviewed and not gross_manual
                    and all(value is not None for value in amounts)
                    and base.get("document_type") != "tax_decision"):
                net_plus_vat = sum(amounts)
                rounding = parse_invoice_money(base.get("rounding_amount"))
                amount_due = parse_invoice_money(base.get("amount_due"))
                if (not base.get("prepaid") and rounding is not None and amount_due is not None
                        and net_plus_vat + rounding == amount_due):
                    payload["gross_amount"] = decimal_text(amount_due)
                else:
                    payload["gross_amount"] = decimal_text(net_plus_vat)
        return revision, payload

    def currency_evidence(self, document_id, revision, payload):
        """Read-only enrichment of previously imported, untouched invoices."""
        from invoice_currency import apply_invoice_currency
        if (revision or payload.get("confirmed_type") or payload.get("original_checked")
                or self.card(document_id) or self.action(document_id)[1] == "ignore"):
            return {}
        base = self.base(document_id)
        if base.get("document_type") != "invoice":
            return {}
        fields = {**base, **payload}
        if not fields.get("currency_warning") and fields.get("currency_code") in (None, "", "UNKNOWN"):
            row = self.conn.execute(
                "SELECT filename, sha256 FROM originals JOIN documents USING(sha256) WHERE documents.id=?",
                (document_id,)).fetchone()
            if row:
                path = self.root / "originals" / row["filename"]
                if path.is_file():
                    apply_invoice_currency(fields, [path], row["sha256"])
                else:
                    # Original may still exist only as a blob in a read-only journal.
                    from invoice_currency import scan_stored_original
                    payments = scan_stored_original(self.conn, row["sha256"], Path(row["filename"]).suffix)
                    apply_invoice_currency(fields, [path], payments=payments)
        return fields

    def provenance(self, document_id, payload=None):
        result = super().provenance(document_id, payload)
        base = self.base(document_id)
        if base.get("document_type") == "tax_decision":
            costs = self.cost_fields(document_id)
            current = payload or self.latest(document_id)[1]
            for key, value in costs.items():
                if key in result and value not in (None, "", "UNKNOWN") and current.get(key) == value:
                    sources = costs.get("field_sources", {}).get(key) or []
                    result[key] = "Считано из решения — требуется сверка"
                    if sources:
                        result[key] += ": " + "; ".join(source.get("text", "") for source in sources)
            if costs.get("gross_amount") is None:
                candidate = next((candidate for candidate in costs.get("amount_candidates", [])
                                  if candidate["amount"] == current.get("gross_amount")), None)
                if candidate:
                    result["gross_amount"] = "Выбрано из считанных сумм — сверьте оригинал: " + "; ".join(
                        item["text"] for item in candidate["evidence"])
            return result
        current = payload or self.latest(document_id)[1]
        amounts = [parse_invoice_money(base.get(key)) for key in ("net_amount", "vat_amount")]
        if all(value is not None for value in amounts):
            total = decimal_text(sum(amounts))
            rounding = parse_invoice_money(base.get("rounding_amount"))
            amount_due = parse_invoice_money(base.get("amount_due"))
            if (not base.get("prepaid") and rounding is not None and amount_due is not None
                    and sum(amounts) + rounding == amount_due
                    and current.get("gross_amount") == decimal_text(amount_due)
                    and decimal_text(amount_due) != base.get("gross_amount")):
                result["gross_amount"] = (
                    "Вычислено: нетто + НДС + подтверждённое округление; "
                    "совпадает с суммой к оплате"
                )
            elif current.get("gross_amount") == total and total != base.get("gross_amount"):
                result["gross_amount"] = "Вычислено: нетто + НДС; округление хранится отдельно"
        return result

    def issues(self, document_id, payload):
        base = current_classification(self.base(document_id))
        problems = []
        if base.get("suggested_document_type") == "payment_reminder":
            problems.append("Напоминание не является новым расходом: сверьте исходный документ.")
        if payload.get("original_checked") is not True:
            problems.append("Подтвердите сверку оригинала.")
        parts = self.allocations(payload)
        ids = {row["id"] for row in self.objects()}
        destinations = []
        for part in parts:
            object_id = part.get("object_id")
            destination = part.get("destination") or ("object" if object_id is not None else "unselected")
            destinations.append(destination)
            if destination == "company" and object_id is not None:
                problems.append("Общие расходы фирмы не должны быть привязаны к объекту.")
            elif destination == "object" and object_id not in ids:
                problems.append("Выберите действующий объект для каждой части.")
            elif destination not in {"company", "object"}:
                problems.append("Выберите назначение каждой части: общие расходы фирмы или объект.")
        if not parts:
            problems.append("Распределите сумму на общие расходы фирмы или объект.")
        if destinations.count("company") > 1:
            problems.append("Объедините общую часть фирмы в одну строку.")
        amounts = [parse_invoice_money(part.get("gross_amount")) for part in parts]
        if any(amount is None or not amount.is_finite() or amount <= 0 for amount in amounts):
            problems.append("Укажите положительную сумму каждой части.")
        elif sum(amounts, Decimal(0)) != parse_invoice_money(payload.get("gross_amount")):
            problems.append("Сумма частей должна точно совпадать с общей суммой документа.")
        object_ids = [part.get("object_id") for part, destination in zip(parts, destinations)
                      if destination == "object"]
        if len(set(object_ids)) != len(object_ids):
            problems.append("Укажите каждый объект одной строкой.")
        required_fields = {
            "supplier_name": "Укажите поставщика.",
            "document_date": "Укажите дату документа.",
            "gross_amount": "Укажите сумму расхода.",
        }
        for key, message in required_fields.items():
            if payload.get(key) in (None, "", "UNKNOWN"):
                problems.append(message)
        if payload.get("currency_code") not in {
                "SEK", "EUR", "NOK", "DKK", "USD", "GBP", "CHF", "PLN"}:
            problems.append("Выберите валюту.")
        if payload.get("document_date") not in (None, ""):
            try:
                date.fromisoformat(payload["document_date"])
            except (ValueError, TypeError):
                problems.append("Укажите корректную дату документа.")
        gross = parse_invoice_money(payload.get("gross_amount"))
        vat = parse_invoice_money(payload.get("vat_amount"))
        if gross is None or not gross.is_finite() or gross <= 0:
            problems.append("Укажите положительную сумму расхода.")
        if payload.get("vat_amount") not in (None, "") and (
                vat is None or not vat.is_finite() or vat < 0 or gross is not None and vat > gross):
            problems.append("Проверьте НДС; неизвестный НДС оставьте пустым.")
        return problems

    def add_pdf(self, content, filename, result):
        return self.add_original(content, filename, result, ".pdf")

    def add_original(self, content, filename, result, suffix, *, provenance=None):
        if suffix not in (".pdf", ".jpg", ".png"):
            raise ReviewError("Неподдерживаемый тип оригинала.")
        sha = digest(content)
        fields = current_classification(result.get("fields") or {})
        fields["_recognition_state"] = result.get("state")
        source = {"original": sha + suffix, "result": result,
                  "sources": [{"filename": filename, **(provenance or {})}]}
        initial = {**{key: fields.get(key) for key in EDITABLE},
                   "confirmed_type": None, "object_id": None, "original_checked": False}
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            if self.conn.execute("SELECT 1 FROM mail_excluded_pdfs WHERE sha256=?", (sha,)).fetchone():
                return False
            self.conn.execute("INSERT OR IGNORE INTO originals VALUES (?,?,?)", (sha, content, sha + suffix))
            cursor = self.conn.execute("INSERT OR IGNORE INTO documents(sha256,source_json,base_json) VALUES (?,?,?)",
                                       (sha, packed(source), packed(fields)))
            if not cursor.rowcount:
                return False
            self.conn.execute("INSERT INTO revisions VALUES (?,?,?,?,?)",
                              (cursor.lastrowid, 0, packed(initial), "{}",
                               datetime.now(timezone.utc).isoformat()))
        return True

    def record_recognition(
        self, document_id, result, *, replace_automatic=False,
        expected_revision=None, expected_payload=None, expected_base=None,
    ):
        fields = current_classification(result.get("fields") or {})
        fields["_recognition_state"] = result.get("state")
        revision, current_payload = self.latest(document_id)
        if revision or self.card(document_id):
            raise ReviewError("Распознавание не заменяет сохранённые ручные исправления.")
        base = self.base(document_id)
        if (expected_revision is not None
                and (revision != expected_revision or current_payload != expected_payload
                     or base != expected_base)):
            raise ReviewError("Документ изменился во время повторного распознавания; обновите список.")

        def missing(value):
            return value in (None, "", "UNKNOWN")

        if replace_automatic:
            if result.get("errors") or result.get("state") == "failed":
                raise ReviewError("Повторное распознавание завершилось ошибкой; прежние данные сохранены.")
            if (self.allocations(current_payload) or current_payload.get("original_checked")
                    or current_payload.get("confirmed_type")
                    or any(source.get("kind") == "manual"
                           for sources in base.get("field_sources", {}).values() for source in sources)):
                raise ReviewError("Распознавание не заменяет проверку оригинала или сохранённое распределение.")
            source_json, base_json = self.conn.execute(
                "SELECT source_json,base_json FROM documents WHERE id=?", (document_id,)
            ).fetchone()
            source = json.loads(source_json)
            source.setdefault("recognition_history", []).append({
                "created_at": datetime.now(timezone.utc).isoformat(),
                "base": json.loads(base_json), "payload": current_payload,
                "reason": "explicit_automatic_recognition_refresh",
            })
            payload = dict(current_payload)
            payload.update({
                key: fields[key] for key in EDITABLE
                if key in fields and key not in {
                    "confirmed_type", "object_id", "original_checked", "settlement_status",
                } and not missing(fields[key])
            })
            refreshed_base = dict(base)
            if (base.get("non_invoice_document_type") == "order_confirmation"
                    and fields.get("document_type") == "receipt" and fields.get("prepaid")
                    and not fields.get("non_invoice_document_type")):
                refreshed_base.pop("non_invoice_document_type", None)
            for key, value in fields.items():
                if key == "field_sources":
                    sources = dict(refreshed_base.get(key) or {})
                    sources.update({field: evidence for field, evidence in value.items() if evidence})
                    refreshed_base[key] = sources
                elif key == "review_reasons":
                    refreshed_base[key] = list(value or [])
                elif key != "recognition_conflicts" and not missing(value):
                    refreshed_base[key] = value
            refreshed_base["recognition_conflicts"] = []
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                row = self.conn.execute(
                    "SELECT MAX(revision) FROM revisions WHERE document_id=?", (document_id,)
                ).fetchone()
                if (row[0] != 0 or self.card(document_id)
                        or self.latest(document_id)[1] != current_payload
                        or self.base(document_id) != base):
                    raise ReviewError("Документ изменился во время распознавания; обновите список.")
                self.conn.execute(
                    "UPDATE documents SET base_json=?,source_json=? WHERE id=?",
                    (packed(refreshed_base), packed(source), document_id),
                )
                self.conn.execute(
                    "UPDATE revisions SET payload_json=? WHERE document_id=? AND revision=0",
                    (packed(payload), document_id),
                )
            return []
        merged_base = dict(base)
        merged_payload = dict(current_payload)
        conflicts = []
        filled = set()

        for key in EDITABLE:
            existing = current_payload.get(key)
            if missing(existing) and not missing(base.get(key)):
                existing = base[key]
                merged_payload[key] = existing
            recognized = fields.get(key)
            if missing(existing) and not missing(recognized):
                merged_payload[key] = recognized
                merged_base[key] = recognized
                filled.add(key)
            elif not missing(existing) and not missing(recognized) and existing != recognized:
                conflicts.append({"field": key, "current": existing, "recognized": recognized})

        current_type = base.get("document_type")
        recognized_type = fields.get("document_type")
        if current_type in (None, "", "unclassified") and not missing(recognized_type):
            merged_base["document_type"] = recognized_type
        elif not missing(current_type) and not missing(recognized_type) and current_type != recognized_type:
            conflicts.append({"field": "document_type", "current": current_type,
                              "recognized": recognized_type})

        for key, value in fields.items():
            if key in EDITABLE or key in {
                    "document_type", "field_sources", "review_reasons", "recognition_conflicts"}:
                continue
            if key == "object_cost_fields":
                merged_base[key] = value
                continue
            if key == "_recognition_state" or missing(merged_base.get(key)) and not missing(value):
                merged_base[key] = value

        sources = dict(base.get("field_sources") or {})
        for key in filled:
            if key in (fields.get("field_sources") or {}):
                sources[key] = fields["field_sources"][key]
        if sources:
            merged_base["field_sources"] = sources
        merged_base["recognition_conflicts"] = conflicts
        merged_base["review_reasons"] = list(fields.get("review_reasons") or [])
        for conflict in conflicts:
            merged_base["review_reasons"].append(
                f"Повторное распознавание предложило {conflict['recognized']} для поля "
                f"{conflict['field']}; сохранено прежнее значение {conflict['current']}."
            )
        with self.conn:
            self.conn.execute("UPDATE documents SET base_json=? WHERE id=?",
                              (packed(merged_base), document_id))
            self.conn.execute("UPDATE revisions SET payload_json=? WHERE document_id=? AND revision=0",
                              (packed(merged_payload), document_id))
        return conflicts

    def recognize_document(self, document_id, recognizer=None):
        from invoice_processing import recognize_invoice
        try:
            result = (recognizer or recognize_invoice)([self.original(document_id)])
        except (OSError, ValueError, RuntimeError):
            result = {"fields": {}, "state": "failed",
                      "errors": ["recognition_failed_original_retained_manual_fields_available"]}
        result = dict(result)
        result["conflicts"] = self.record_recognition(document_id, result)
        return result

    def reassign(self, document_id, object_id, expected_revision):
        card = self.card(document_id)
        revision, payload = self.latest(document_id)
        if card is None or revision != expected_revision:
            raise ReviewError("Обновите документ перед сменой объекта.")
        existing = self._existing(card["client_id"], required=True)
        if (len(self.allocations(payload)) != 1 or existing and
                (len(existing.get("allocations", [])) != 1 or
                 existing["allocations"][0].get("object_id") != payload.get("object_id"))):
            raise ReviewError("Фактура распределена или изменена на сервере. Откройте актуальное распределение.")
        if existing and payload.get("server_version") != existing.get("sync_version"):
            raise ReviewError("Откройте актуальное распределение перед изменением объекта.")
        if object_id not in {row["id"] for row in self.objects()}:
            raise ReviewError("Выберите действующий объект.")
        if payload["object_id"] == object_id:
            return card
        self._existing(card["client_id"], required=True)
        previous = payload["object_id"]
        payload["object_id"] = object_id
        payload["allocations"] = [{"destination": "object", "object_id": object_id,
                                   "gross_amount": payload["gross_amount"]}]
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if self.latest(document_id)[0] != revision:
                raise ReviewError("Привязка изменена в другом окне. Обновите документ.")
            self.conn.execute("INSERT INTO revisions VALUES (?,?,?,?,?)", (
                document_id, revision + 1, packed(payload),
                packed({"object_id": {"before": previous, "after": object_id}}),
                datetime.now(timezone.utc).isoformat()))
            self.conn.execute("UPDATE register SET payload_json=?,revision=? WHERE document_id=?",
                              (packed(payload), revision + 1, document_id))
            self.conn.execute("DELETE FROM deliveries WHERE document_id=?", (document_id,))
        return self.deliver(self.card(document_id))

    def _existing(self, client_id, required=False):
        matches = [row for row in self.host.incoming_register_snapshot() if row.get("client_id") == client_id]
        if required and not matches:
            raise ReviewError("Сначала синхронизируйте документ и обновите реестр; новая карточка не создаётся.")
        return next((row for row in matches if row.get("id") and not row.get("local_pending")), None)

    def accounting_status(self, document_id):
        parent = self.payment_receipt_parent(document_id)
        if parent is not None:
            return f"Подтверждение оплаты к документу №{parent}", self.accounting_status(parent)[1]
        card = self.card(document_id)
        if card is None:
            action = self.action(document_id)[1]
            if (action not in ("ignore", "later") and self.base(
                    document_id).get("suggested_document_type") == "payment_reminder"):
                return "Напоминание / требование оплаты — не новая покупка; перенос запрещён", False
            return {"ignore": "Не учитывать — PDF сохранён, расход не создан",
                    "later": "Разобрать позже — PDF сохранён, расход не создан",
                    "expense": "Проверьте данные и выберите назначение — расход ещё не создан"}.get(
                        action, "Выберите действие — расход не создан"), False
        pending = dict(self.host.incoming_delivery_pending(card["client_id"]) or {})
        if pending:
            if (pending.get("state") == "conflict" and pending.get("operation") == "upsert"
                    and pending.get("server_document_id") is not None):
                return "Сервер отклонил правку. " + (pending["last_error"] or "Сверьте распределение."), False
            return ("Сохранено локально — ожидает синхронизации"
                    if not pending["last_error"] else "Не учтён на сервере: " + pending["last_error"]), False
        if not self.conn.execute("SELECT 1 FROM deliveries WHERE document_id=?", (document_id,)).fetchone():
            return "Передача прервана — нажмите повтор передачи", False
        try:
            existing = self._existing(card["client_id"])
        except ValueError:
            return "Обновите реестр для проверки сохранения", False
        if existing and existing.get("verification_status") == "confirmed":
            allocations = existing.get("allocations") or []
            has_company = any(row.get("destination") == "company" for row in allocations)
            has_object = any(row.get("destination") != "company" and row.get("object_id") is not None
                             for row in allocations)
            if has_company and has_object:
                return "Учтён: общие расходы и объекты", True
            return ("Учтён как общий расход фирмы" if has_company else "Учтён на объекте"), True
        return "Ожидает проверки в реестре", False

    def attention_reasons(self, document_id):
        if self.payment_receipt_parent(document_id) is not None:
            return []
        if self.action(document_id)[1] == "ignore":
            return []
        card = self.card(document_id)
        _, fields = self.current_review(document_id)
        reasons = []
        gross = parse_invoice_money(fields.get("gross_amount"))
        if gross is not None and not gross.is_finite():
            gross = None
        currency = fields.get("currency_code")
        if currency in (None, "", "UNKNOWN"):
            currency = None
        parts = self.allocations(fields)
        if gross is None:
            reasons.append("Не определена сумма")
        if fields.get("supplier_name") in (None, "", "UNKNOWN"):
            reasons.append("Не указан поставщик или эмитент")
        if fields.get("document_date") in (None, "", "UNKNOWN"):
            reasons.append("Не указана дата")
        if currency is None:
            reasons.append("Не указана валюта")
        if any((part.get("destination") or
                ("object" if part.get("object_id") is not None else "unselected")) == "unselected"
               for part in parts) or not parts:
            reasons.append("Не выбрано назначение")
        amounts = [parse_invoice_money(part.get("gross_amount")) for part in parts]
        if gross is not None and amounts and all(amount is not None and amount.is_finite()
                                                  for amount in amounts):
            remaining = gross - sum(amounts, Decimal(0))
            if remaining > 0:
                reasons.append(f"Осталось распределить {decimal_text(remaining)} {currency or 'валюта не указана'}")
            elif remaining < 0:
                reasons.append("Распределение превышает сумму документа")
        if not fields.get("original_checked"):
            reasons.append("Нужно сверить данные с оригиналом")
        if self.base(document_id).get("suggested_document_type") == "payment_reminder":
            reasons.append("Напоминание — не новая покупка")
        if card:
            status, accounted = self.accounting_status(document_id)
            if not accounted:
                reasons.append(status)
        elif self.action(document_id)[1] == "later":
            reasons.append("Разобрать позже")
        if not card:
            reasons.append("расход не создан")
        return reasons

    @staticmethod
    def due_fields(base, reviewed):
        unchanged = reviewed.get("due_date") == base.get("due_date")
        return {
            "due_date_kind": (base.get("due_date_kind") or
                              ("explicit" if reviewed.get("due_date") else "absent")) if unchanged
                             else ("manual" if reviewed.get("due_date") else "absent"),
            "due_date_review_required": unchanged and base.get("due_date_review_required") is True,
            "due_date_reviewed": unchanged and base.get("due_date_reviewed") is True,
            "due_date_evidence": (base.get("due_date_evidence") or []) if unchanged else [],
        }

    def _check_existing_register(self, document_id, payload):
        # Host supplies the cached ordinary register, never triggers a read/network request.
        own = self.card(document_id)
        try:
            snapshot = self.host.incoming_register_snapshot()
        except ValueError as error:
            raise ReviewError(str(error)) from error
        sha256 = self.conn.execute("SELECT sha256 FROM documents WHERE id=?",
                                   (document_id,)).fetchone()[0]
        linked_client = next(
            (existing.get("client_id") for existing in snapshot
             if any(row.get("sha256") == sha256 for row in existing.get("attachments") or [])),
            None)
        skipped = {client for client in ((own["client_id"] if own else None), linked_client) if client}
        for existing in snapshot:
            if existing.get("client_id") in skipped:
                # Запись с тем же оригиналом — это тот же документ, а не второй расход.
                continue
            if (str(existing.get("supplier_name") or "").strip().casefold() ==
                    str(payload.get("supplier_name") or "").strip().casefold()
                    and (
                        payload.get("invoice_number") and str(existing.get("invoice_number") or "").strip().casefold() ==
                        str(payload["invoice_number"]).strip().casefold()
                        or existing.get("document_date") == payload.get("document_date")
                        and existing.get("gross_amount") == payload.get("gross_amount"))):
                raise ReviewError("В обычном реестре или очереди уже есть такая фактура. "
                                  "Нужна ручная сверка, второй расход не создан.")
            if any(row.get("sha256") == sha256 for row in existing.get("attachments", [])):
                raise ReviewError("Этот PDF уже есть в реестре. Второй расход не создан.")
        for row in self.conn.execute("SELECT document_id,payload_json FROM register WHERE document_id<>?",
                                     (document_id,)):
            other = json.loads(row["payload_json"])
            if (other.get("supplier_name", "").strip().casefold() == payload["supplier_name"].strip().casefold()
                    and (payload.get("invoice_number") and other.get("invoice_number") == payload["invoice_number"]
                         or other.get("document_date") == payload["document_date"]
                         and other.get("gross_amount") == payload["gross_amount"])):
                raise ReviewError("Возможный повтор покупки с другим PDF. Нужна ручная сверка.")
        return linked_client

    def deliver(self, card, *, confirming=False, conflict_revision=None):
        delivered = self.conn.execute(
            "SELECT * FROM deliveries WHERE document_id=?", (card["document_id"],)).fetchone()
        if delivered and conflict_revision is None:
            return card
        payload = json.loads(card["payload_json"])
        receipt_id = payload.pop("payment_receipt_id", None)
        base = self.base(card["document_id"])
        existing = self._existing(card["client_id"])
        document_type = (payload.get("confirmed_type")
                         or (existing.get("document_type") if existing else None)
                         or base.get("document_type") or "manual")
        payload.update(
            client_id=card["client_id"], document_type=document_type, allocation_basis="gross", usage="object_cost",
            cost_operation_id=f"{card['client_id']}:{card['revision']}",
            requires_incoming_preservation_v1=True,
            verification_status=("confirmed" if confirming or not existing
                                 else existing.get("verification_status")),
            required_attachment_sha256=[card["sha256"]],
            allocations=[{
                **part,
                "destination": part.get("destination") or
                    ("object" if part.get("object_id") is not None else "unselected"),
            } for part in self.allocations(payload)],
        )
        for key in ("amount_due", "settlement_status", "due_date"):
            payload.pop(key, None)
        if existing:
            for key in ("expense_category", "document_comment"):
                if key in existing:
                    payload[key] = existing[key]
        else:
            payload["recognized_text"] = base.get("raw_text") or ""
        # Retry the same client_id through the normal outbox. The queue is durable before
        # recording delivery; a lost response cannot change the document's identity.
        original = self.original(card["document_id"])
        paths = [str(original)]
        if receipt_id is not None:
            receipt = self.original(receipt_id)
            paths.append(str(receipt))
            payload["required_attachment_sha256"].append(digest(receipt.read_bytes()))
        staged = self.host._store_expense_originals(paths, card["client_id"])
        try:
            self.host.queue_expense_document_operation(
                card["client_id"], "upsert", payload,
                server_document_id=existing.get("id") if existing else None,
                server_version=payload.get("server_version") if payload.get("server_version") is not None
                               else existing.get("sync_version") if existing else None,
                attachment_paths=staged, conflict_revision=conflict_revision)
        except ValueError as error:
            raise ReviewError(str(error)) from error
        with self.conn:
            self.conn.execute("INSERT INTO deliveries VALUES (?,'queued',?) ON CONFLICT(document_id) DO NOTHING",
                              (card["document_id"], card["client_id"]))
        callback = getattr(self.host, "incoming_after_queue", None)
        if callback:
            callback()
        return card


def open_incoming(host, root, document_id=None, *, for_mail=False):
    if not enabled():
        raise ReviewError("Функция «Входящие документы» выключена.")
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtWidgets import QFileDialog, QMessageBox, QPushButton
    from offline_review_ui import OfflineReviewWindow

    store = IncomingStore(root, host)
    window = OfflineReviewWindow(store, integrated=True, document_id=document_id)
    window.setParent(host, Qt.WindowType.Window)
    window.setWindowTitle("SmartReport — Входящие документы")
    retry = QPushButton("Повторить передачу подтверждённого документа")

    def repeat():
        card = store.card(getattr(window, "document_id", None))
        if card is None:
            QMessageBox.warning(window, "Передача запрещена", "Сначала явно подтвердите документ.")
            return
        try:
            store.transfer(window.document_id, card["revision"])
        except (ReviewError, OSError, sqlite3.Error) as error:
            QMessageBox.warning(window, "Передача не завершена", str(error))
            return
        window.status.setText("Документ находится в обычной очереди синхронизации. Повтор не создаёт карточку.")

    retry.clicked.connect(repeat)
    refresh = QPushButton("Проверить обычный реестр для поиска дублей")

    def refresh_register():
        try:
            host.refresh_incoming_capabilities()
        except (OSError, ValueError, RuntimeError) as error:
            QMessageBox.warning(window, "Поддержка сервера не проверена", str(error))
            return
        host._schedule_expense_read((None, None))
        window.select_document()
        window.status.setText("Запрошен полный снимок обычного реестра. До успешного получения перенос запрещён.")

    refresh.clicked.connect(refresh_register)
    window.diagnostics_layout.addWidget(refresh)
    load = QPushButton("Открыть сохранённый локальный снимок очереди — без почты")

    def import_snapshot():
        folder = QFileDialog.getExistingDirectory(window, "Каталог сохранённой очереди")
        if not folder:
            return
        try:
            store.import_snapshot(Path(folder))
        except (ReviewError, OSError, sqlite3.Error, ValueError) as error:
            QMessageBox.warning(window, "Снимок не открыт", str(error))
            return
        if not window.close():
            return
        host._incoming_viewer = None
        host.open_incoming_documents()

    load.clicked.connect(import_snapshot)
    window.diagnostics_layout.addWidget(load)
    window.diagnostics_layout.addWidget(retry)
    from folder_mail import open_import_dialog, recent_period, RECENT_DAYS, IMPORT_START_DATE
    def mail_caption():
        start, end = recent_period()
        if end < IMPORT_START_DATE:
            return "Получение фактур с 01.11.2026 · до этой даты почта не подключается"
        return f"Получить документы · INBOX · последние {RECENT_DAYS} дней ({start} — {end})"

    mail = QPushButton(mail_caption())
    mail.setObjectName("incoming_receive_mail")
    mail.setToolTip("По дате получения письма. Обработанные UID пропускаются без скачивания и OCR.")
    mail.clicked.connect(lambda: open_import_dialog(
        window, on_complete=getattr(host, "mail_import_completed", None)))
    window.layout().insertWidget(1, mail)
    archive = QPushButton("Загрузить архив")
    archive.setObjectName("incoming_mail_archive")
    archive.clicked.connect(lambda: open_import_dialog(
        window, archive=True, on_complete=getattr(host, "mail_import_completed", None)))
    window.layout().insertWidget(2, archive)
    files = QPushButton("Открыть PDF и распознать")

    def import_files():
        paths, _ = QFileDialog.getOpenFileNames(window, "Открыть документы", "", "PDF (*.pdf)")
        if not paths or not window.keep_unsaved():
            return
        try:
            for name in paths:
                path = Path(name)
                content = path.read_bytes()
                if store.add_pdf(content, path.name, {"fields": {}, "state": "pending"}):
                    doc_id = store.conn.execute("SELECT id FROM documents WHERE sha256=?",
                                                (digest(content),)).fetchone()[0]
                    store.recognize_document(doc_id)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            QMessageBox.warning(window, "Документ не загружен", str(error))
        window.reload_documents()

    files.clicked.connect(import_files)
    window.layout().insertWidget(3, files)
    if for_mail:
        # Receiving mail only saves drafts. Check server support when a transfer is requested.
        host._incoming_costs_supported = None
    else:
        try:
            host.refresh_incoming_capabilities()
        except (OSError, ValueError, RuntimeError):
            host._incoming_costs_supported = False
            window.status.setText("Сервер недоступен. Можно получать и править черновики; добавление заблокировано до проверки сервера.")
    host._schedule_expense_read((None, None))
    window.finished.connect(lambda _result: store.close())
    window.status_timer = QTimer(window)

    def update_status():
        mail.setText(mail_caption())
        if window.document_id is None:
            return
        text, green = store.accounting_status(window.document_id)
        if store.card(window.document_id) and not window.original_error:
            window.status.setText(text)
            from desktop_theme import apply_style
            apply_style(window.status, "background:#1c4532;color:#68d391;padding:6px" if green else "")
        window.refresh_document_labels(server_changed=store.card(window.document_id) is not None)

    window.status_timer.timeout.connect(update_status)
    window.status_timer.start(2000)
    window.finished.connect(lambda _result: window.status_timer.stop())
    return window
