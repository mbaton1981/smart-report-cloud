"""Expense suggestions independent of invoice validation and settlement fields."""
from __future__ import annotations

import re
from decimal import Decimal

from expense_documents import (
    _date_value, decimal_text, is_service_category, non_invoice_document_type,
    normalize_object_marking, object_marking_matches, parse_invoice_money,
)


def propose_object_allocations(fields, objects):
    """Build a review-only proposal from verified order/item evidence, never save it."""
    from decimal import ROUND_DOWN
    orders = fields.get("order_proposals") or []
    result = {"parts": [], "warnings": [], "errors": [], "rounding": "0.00", "total": None}
    result["errors"].extend(fields.get("order_proposal_warnings") or [])
    if not orders:
        result["errors"].append(
            "Подтверждённые суммы заказов не распознаны; автоматическое распределение недоступно. "
            "Доступно ручное распределение."
        )
        return result
    grouped, seen = {}, set()
    for order in orders:
        marker = str(order.get("project_code") or order.get("original_marker") or "").strip()
        if marker in {".", "-", "—"}:
            marker = ""
        identifier = order.get("order_id")
        net, vat = (parse_invoice_money(order.get(key)) for key in ("net_amount", "vat_amount"))
        if (not identifier or identifier in seen or order.get("ambiguous")
                or net is None or vat is None or not net.is_finite() or not vat.is_finite()
                or net < 0 or vat < 0):
            result["errors"].append("Есть неоднозначный заказ, маркировка или сумма. Автоприменение запрещено.")
            continue
        seen.add(identifier)
        items = order.get("vat_items") or []
        values = [[parse_invoice_money(item.get(key)) for item in items]
                  for key in ("net_amount", "vat_amount")]
        if (not items or any(value is None or not value.is_finite() for row in values for value in row)
                or sum(values[0], Decimal(0)) != net or sum(values[1], Decimal(0)) != vat):
            result["errors"].append(f"{marker}: позиции не подтверждают сумму и НДС заказа.")
            continue
        known_marker = bool(re.fullmatch(r"[A-Za-z]*\s*\d(?:[A-Za-z0-9 -]*[A-Za-z0-9])?", marker))
        key = normalize_object_marking(marker) if known_marker else f"unmarked:{marker.casefold() or identifier}"
        part = grouped.setdefault(key, {"marker": marker,
                                         "net": Decimal(0), "vat": Decimal(0),
                                         "pages": set(), "orders": [], "content": []})
        part["net"] += net
        part["vat"] += vat
        part["orders"].append(identifier)
        part["content"].extend(item["description"] for item in items if item.get("description"))
        part["pages"].update(int(item["page"]) for item in items)
    net, vat = (parse_invoice_money(fields.get(key)) for key in ("net_amount", "vat_amount"))
    rounding = parse_invoice_money(fields.get("rounding_amount")) if fields.get("rounding_amount") not in (None, "") else Decimal(0)
    if (net is None or vat is None or rounding is None
            or any(not value.is_finite() for value in (net, vat, rounding))):
        result["errors"].append("Итог, НДС или округление документа не определены.")
        return result
    gross = net + vat
    total = gross + rounding
    if (not grouped or gross <= 0 or total <= 0 or abs(rounding) > Decimal("1.00")
            or sum((p["net"] for p in grouped.values()), Decimal(0)) != net
            or sum((p["vat"] for p in grouped.values()), Decimal(0)) != vat):
        result["errors"].append("Суммы блоков не сходятся с итогом документа или округление требует ручной проверки.")
        return result
    # Allocate only the stated rounding, in cents, using largest remainders.
    count = int(abs(rounding) * 100)
    shares = {key: Decimal(count) * (part["net"] + part["vat"]) / gross for key, part in grouped.items()}
    cents = {key: int(value.to_integral_value(rounding=ROUND_DOWN)) for key, value in shares.items()}
    for key in sorted(shares, key=lambda k: (-(shares[k] - cents[k]), k))[:count - sum(cents.values())]:
        cents[key] += 1
    for key, part in grouped.items():
        matches = [obj for obj in objects if part["marker"] and
                   re.fullmatch(r"[A-Za-z]*\s*\d(?:[A-Za-z0-9 -]*[A-Za-z0-9])?", part["marker"])
                   and not is_service_category(obj) and object_marking_matches(
            part["marker"], str(obj.get("markning") or "")
        )]
        options = [{
            "id": int(obj["id"]), "name": str(obj.get("name") or ""),
            "markning": str(obj.get("markning") or ""),
            "company": str(obj.get("company") or ""),
            "is_active": str(obj.get("is_active", 1)).strip().casefold() not in {"0", "false", "no"},
        } for obj in matches]
        object_id = None
        recognized_marker = bool(re.fullmatch(
            r"[A-Za-z]*\s*\d(?:[A-Za-z0-9 -]*[A-Za-z0-9])?", part["marker"]))
        if not recognized_marker:
            warning = (f"Маркировка «{part['marker']}» не распознана — выберите вручную"
                       if part["marker"] else
                       "Неизвестная маркировка — выберите объект или общие расходы")
        elif len(options) == 1 and options[0]["is_active"]:
            object_id = options[0]["id"]
            warning = ""
        elif not matches:
            warning = "Неизвестная маркировка — выберите объект или общие расходы"
        elif len(matches) > 1:
            warning = "Маркировка совпала с несколькими объектами — выберите вручную"
        else:
            warning = "Объект неактивен — выберите объект или общие расходы"
        adjustment = Decimal(cents[key]) / 100 * (-1 if rounding < 0 else 1)
        from expense_categories import suggest_expense_category
        content = "\n".join(dict.fromkeys(part["content"]))
        category, evidence = suggest_expense_category({}, {"note": content})
        result["parts"].append({
            "marker": part["marker"], "object_id": object_id,
            "object_name": options[0]["name"] if object_id is not None else "",
            "object_options": options, "warning": warning,
            "net_amount": decimal_text(part["net"]), "vat_amount": decimal_text(part["vat"]),
            "before_rounding": decimal_text(part["net"] + part["vat"]),
            "rounding": decimal_text(adjustment),
            "gross_amount": decimal_text(part["net"] + part["vat"] + adjustment),
            "pages": sorted(part["pages"]), "orders": part["orders"],
            "content": content, "expense_category": category,
            "expense_category_source": "suggested", "expense_category_evidence": evidence,
        })
        if warning:
            result["warnings"].append(f"{part['marker'] or 'Без маркировки'}: {warning}")
    result.update(rounding=decimal_text(rounding), total=decimal_text(total))
    return result


def _verified_original_order_proposal(
    pages, document, objects, *, allow_missing_saved_tax_fields, use_layout=False,
):
    from expense_documents import allocation_vat_from_items, parse_invoice_pages, parse_project_order_allocations

    fields = parse_invoice_pages(pages)
    if fields.get("non_invoice_document_type") or fields.get("invoice_number") != document["invoice_number"]:
        raise ValueError("Оригинал не подтверждает номер или тип фактуры.")
    for key in ("net_amount", "vat_amount", "rounding_amount"):
        saved = parse_invoice_money(document.get(key))
        original = parse_invoice_money(fields.get(key))
        if saved != original and not (allow_missing_saved_tax_fields and saved is None):
            raise ValueError("Оригинал не подтверждает " + key + "; автоматическое дополнение НДС отклонено.")
    if use_layout:
        # Match order headers to their values by coordinates, just like the item parser.
        from expense_documents import invoice_layout_rows, invoice_order_lines
        layout_pages = []
        for page in pages:
            lines, sources = invoice_order_lines(invoice_layout_rows(page.get("elements") or []))
            layout_pages.append({**page, "text": "\n".join(lines), "line_sources": sources})
        original_orders = parse_project_order_allocations(layout_pages)
    else:
        original_orders = parse_project_order_allocations(pages)
    fields["order_proposals"] = allocation_vat_from_items(
        pages, original_orders["orders"], fields["net_amount"], fields["vat_amount"],
        **({"report_details": True} if use_layout else {}))
    fields["order_proposal_warnings"] = original_orders["warnings"]
    # The item-level VAT check supersedes warnings about absent order-level VAT captions.
    fields["order_proposal_warnings"] = [
        warning for warning in fields["order_proposal_warnings"]
        if not (warning.startswith("НДС для заказа ") and "не распознан" in warning)]
    proposal = propose_object_allocations(fields, objects)
    return fields, proposal


def verified_original_order_allocation_proposal(pages, document, objects, *, include_items=False):
    """Return original-backed parts without changing a saved confirmed allocation."""
    fields, proposal = _verified_original_order_proposal(
        pages, document, objects, allow_missing_saved_tax_fields=True, use_layout=include_items,
    )
    saved_gross = parse_invoice_money(document.get("gross_amount"))
    original_gross = parse_invoice_money(fields.get("gross_amount"))
    amount_due = parse_invoice_money(fields.get("amount_due"))
    if saved_gross is None or saved_gross not in {
        value for value in (original_gross, amount_due) if value is not None
    }:
        raise ValueError("Сумма оригинала не совпадает с сохранённой суммой фактуры.")
    saved_currency = str(document.get("currency_code") or "").strip().upper()
    original_currency = str(fields.get("currency_code") or "").strip().upper()
    if not saved_currency or saved_currency == "UNKNOWN" or saved_currency != original_currency:
        raise ValueError("Валюта оригинала не совпадает с сохранённой валютой фактуры.")
    if proposal["errors"]:
        raise ValueError("Заказы оригинала не прошли полную сверку: " + "; ".join(proposal["errors"]))
    if include_items:
        for key in ("supplier_name", "document_date"):
            saved = " ".join(str(document.get(key) or "").casefold().split())
            actual = " ".join(str(fields.get(key) or "").casefold().split())
            if not saved or saved != actual:
                raise ValueError("Поставщик или дата не подтверждены оригиналом.")
        orders = {order["order_id"]: order["vat_items"] for order in fields["order_proposals"]}
        for part in proposal["parts"]:
            part["items"] = [dict(item, order_id=number) for number in part["orders"]
                             for item in orders[number]]
    return proposal["parts"]


def verified_saved_allocation_vat(pages, document, allocations, objects):
    """Enrich an existing gross split only when original items reproduce it exactly."""
    fields, proposal = _verified_original_order_proposal(
        pages, document, objects, allow_missing_saved_tax_fields=False,
    )
    if proposal["errors"] or len(proposal["parts"]) != len(allocations):
        raise ValueError("Позиции не воспроизводят сохранённые части: " + "; ".join(proposal["errors"]))
    remaining = list(proposal["parts"])
    result = []
    for saved in allocations:
        candidates = [part for part in remaining
                      if len(part["object_options"]) == 1
                      and part["object_options"][0]["id"] == saved["object_id"]
                      and saved.get("destination", "object") == "object"
                      and parse_invoice_money(part["gross_amount"]) == parse_invoice_money(saved["allocated_gross"])]
        if len(candidates) != 1:
            raise ValueError("Маркировка и сумма оригинала не подтверждают однозначно сохранённое назначение.")
        part = candidates[0]
        remaining.remove(part)
        result.append({**part, "allocation_id": saved["id"]})
    if sum((parse_invoice_money(p["gross_amount"]) for p in result), Decimal(0)) != parse_invoice_money(fields["amount_due"]):
        raise ValueError("Итог частей не совпадает с суммой к оплате оригинала.")
    return result, fields["order_proposals"]


def extract_cost_fields(pages, fields):
    text = "\n\n".join(str(page.get("text") or "") for page in pages)
    tax = non_invoice_document_type(text) == "tax_decision"
    infrastructure_fee = (
        fields.get("document_subtype") == "infrastructure_fee_decision"
        or bool(re.search(r"^\s*Beslut\s+om\s+infrastrukturavgift\s*$",
                          text, re.IGNORECASE | re.MULTILINE))
    )
    result = {key: fields.get(key) for key in (
        "supplier_name", "document_date", "due_date", "invoice_number", "payment_reference",
        "currency_code", "gross_amount", "net_amount", "vat_amount")}
    result["field_sources"] = dict(fields.get("field_sources") or {})
    result["amount_candidates"] = []
    result["recipient_name"] = None
    if not tax:
        return result

    supplier_sources = (fields.get("field_sources") or {}).get("supplier_name", [])
    result.update(supplier_name=None, document_date=None, due_date=None, invoice_number=None,
                  payment_reference=None, gross_amount=None, net_amount=None, vat_amount=None)
    result["field_sources"] = {}
    if infrastructure_fee:
        result["document_subtype"] = "infrastructure_fee_decision"
        recipient_candidates = {}
        for source in supplier_sources:
            name = source.get("text")
            if (source.get("kind") in {"seller_address_block", "seller_registration_block"}
                    and isinstance(name, str) and name.strip()
                    and name.strip().casefold() != "transportstyrelsen"):
                recipient_candidates[name.strip()] = source
        if len({name.casefold() for name in recipient_candidates}) == 1:
            recipient_name, source = next(iter(recipient_candidates.items()))
            result["recipient_name"] = recipient_name
            result["field_sources"]["recipient_name"] = [
                {**source, "kind": "recipient_address_block"}]
    references = [item for item in (fields.get("field_sources") or {}).get("payment_reference", [])
                  if re.fullmatch(r"\d{5,30}", item.get("text", ""))
                  and re.search(r"OCR", item.get("caption", ""), re.IGNORECASE)]
    if len({item["text"] for item in references}) == 1:
        result["payment_reference"] = references[0]["text"]
        result["field_sources"]["payment_reference"] = references
    evidence = []
    money = r"(-?(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[,.]\d{2})?)"
    for page_index, page in enumerate(pages):
        lines = [line.strip() for line in str(page.get("text") or "").splitlines() if line.strip()]
        for index, line in enumerate(lines):
            source = {"page": page.get("page", page_index + 1),
                      "attachment_index": page.get("attachment_index", 0), "text": line,
                      "kind": "stated_tax_decision"}
            compact = re.sub(r"\s+", "", line).casefold()
            total_label = re.match(r"^(?:totaltattbetala|summaattbetala)", compact)
            tax_line = re.match(r"^trängselskatt\s+för\b", line, re.IGNORECASE)
            # Monthly tax line or a labelled total: never prose about a possible late fee.
            amount = None
            if (total_label or tax_line) and not re.search(
                    r"tilläggsavgift|försen|registrerade\s+passage", line, re.IGNORECASE):
                match = re.search(r"(?<![\d-])" + money + r"\s*(?:SEK|kr(?:onor)?)?\s*$", line, re.IGNORECASE)
                if match:
                    # A bare year after "för september 2026" is not a monetary value.
                    tail = line[:match.start()].strip()
                    if total_label or re.search(r"\b\d{4}\s*$", tail):
                        amount = parse_invoice_money(match.group(1))
                if amount is None and total_label and index + 1 < len(lines):
                    next_line = lines[index + 1]
                    match = re.fullmatch(money + r"\s*(?:SEK|kr(?:onor)?)?", next_line, re.IGNORECASE)
                    if match:
                        amount = parse_invoice_money(match.group(1))
                        source["text"] += "\n" + next_line
                    else:
                        match = re.search(
                            r"\bsenast\s+(\d{4}[-./]\d{1,2}[-./]\d{1,2})\s+" + money
                            + r"\s*(?:SEK|kr(?:onor)?)?\s*$",
                            next_line, re.IGNORECASE,
                        )
                        if match:
                            result["due_date"] = _date_value(match.group(1))
                            if result["due_date"]:
                                result["field_sources"]["due_date"] = [source]
                            amount = parse_invoice_money(match.group(2))
                            source["text"] += "\n" + next_line
            if amount is not None and amount.is_finite() and amount > 0:
                evidence.append({"amount": decimal_text(amount), **source})
            if not result["document_date"] and re.fullmatch(r"(?:Beslutsdatum|Datum)\s*:?", line, re.IGNORECASE):
                value = _date_value(lines[index + 1]) if index + 1 < len(lines) else None
                if value:
                    result["document_date"] = value
                    result["field_sources"]["document_date"] = [source]
            if not result["payment_reference"] and re.fullmatch(r"OCR[- ]nummer\s*:?", line, re.IGNORECASE):
                reference_values = {
                    value for value in lines[index + 1:index + 5]
                    if re.fullmatch(r"\d{5,30}", value)
                }
                if len(reference_values) == 1:
                    result["payment_reference"] = next(iter(reference_values))
                    result["field_sources"]["payment_reference"] = [{
                        **source, "text": line + "\n" + result["payment_reference"]}]

    if re.search(r"\bTransportstyrelsen(?:s)?\b", text, re.IGNORECASE):
        result["supplier_name"] = "Transportstyrelsen"
        result["field_sources"]["supplier_name"] = [
            {"kind": "stated_issuer", "text": "Transportstyrelsen"}]
    if result.get("currency_code") in (None, "", "UNKNOWN") and re.search(r"\b(?:kr|kronor|SEK)\b", text, re.IGNORECASE):
        result["currency_code"] = "SEK"
    amounts = sorted({item["amount"] for item in evidence}, key=Decimal)
    result["amount_candidates"] = [
        {"amount": amount, "evidence": [item for item in evidence if item["amount"] == amount]}
        for amount in amounts]
    if len(amounts) == 1:
        result["gross_amount"] = amounts[0]
        result["field_sources"]["gross_amount"] = evidence
    else:
        result["field_sources"].pop("gross_amount", None)
    return result
