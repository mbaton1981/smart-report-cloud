"""Read-only project appendices shared by full reports and invoice handoffs."""
from decimal import Decimal
from io import BytesIO
import logging
import re
from xml.sax.saxutils import escape

from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, TableStyle

from document_costs import verified_original_order_allocation_proposal
from expense_category_automation import original_order_pages
from expense_documents import normalize_object_marking, parse_decimal


MODES = (
    ("Автоматически", "auto"),
    ("Выписки по объекту", "extract"),
    ("Полные оригиналы", "original"),
    ("Без приложений", "none"),
)


def _total(rows, field):
    values = [parse_decimal(row.get(field)) for row in rows]
    if values and all(value is not None and value.is_finite() for value in values):
        return sum(values, Decimal(0))
    return None


def _verified_rows(doc, obj, paths, selected, amounts):
    if len(paths) != 1 or not obj.get("markning") or not doc.get("invoice_number"):
        return []
    code = normalize_object_marking(obj["markning"])
    # Do not match on amounts alone, even for identical purchases on the same day.
    if not code or any(str(a.get("object_id")) == str(obj["id"]) or normalize_object_marking(a.get("markning")) == code
                       for i, a in enumerate(doc["allocations"])
                       if i not in selected):
        return []
    pages = original_order_pages(paths)
    parts = verified_original_order_allocation_proposal(pages, doc, [obj], include_items=True)
    matches = [p for p in parts if normalize_object_marking(p["marker"]) == code and
               len(p["object_options"]) == 1 and p["object_options"][0]["id"] == int(obj["id"])]
    if len(matches) != 1:
        return []
    part = matches[0]
    if amounts["gross_amount"] is None:
        return []
    for field in ("net_amount", "vat_amount", "gross_amount", "rounding_amount"):
        value = amounts[field]
        if value is None:
            continue
        if field == "gross_amount" and doc.get("allocation_basis") == "net":
            expected = part["before_rounding"]
        elif field == "rounding_amount" and doc.get("allocation_basis") == "net":
            expected = "0.00"
        else:
            expected = part["rounding" if field == "rounding_amount" else field]
        if parse_decimal(expected) != value:
            return []
    return part["items"]


def _plan(entry, obj, mode):
    doc = entry["document"]
    if mode == "original":
        return
    allocations = doc.get("allocations") or []
    selected = entry["indexes"]
    target = obj.get("server_id", doc.get("report_object_id", obj.get("id")))
    if target is None or not selected or any(type(i) is not int or i < 0 or i >= len(allocations) for i in selected):
        raise ValueError("Не удалось определить долю объекта для приложения.")
    rows = [allocations[i] for i in sorted(selected)]
    if any(str(row.get("object_id")) != str(target) or row.get("company_expense")
           or row.get("destination") == "company" for row in rows):
        raise ValueError("В приложение попала доля другого объекта. Проверьте выбор.")
    display = entry.get("display", {})
    amounts = {key: _total([display.get(i, allocations[i]) for i in selected], key)
               for key in ("net_amount", "vat_amount", "gross_amount", "rounding_amount")}
    gross = amounts["gross_amount"]
    code = normalize_object_marking(obj.get("markning"))
    markers_match = all(not row.get("markning") or normalize_object_marking(row["markning"]) == code
                        for row in rows)
    whole = (len(selected) == len(allocations) and gross is not None
             and gross == parse_decimal(doc.get("gross_amount"))
             and all(amounts[key] is None or doc.get(key) is None or amounts[key] == parse_decimal(doc[key])
                     for key in ("net_amount", "vat_amount"))
             and not doc.get("supporting_documents") and not doc.get("supporting_document_ids")
             and not entry["error"] and len(entry["source_paths"]) == 1 and markers_match)
    if mode == "auto" and whole and not _other_project_marked(entry["source_paths"][0], obj.get("markning")):
        return
    # From here on no original bytes, cover sheets or full-document notes may be exported.
    paths = entry["source_paths"]
    entry.update(source_paths=[], page_count=0, extract=True, amounts=amounts, items=[])
    if not entry["error"] and not doc.get("supporting_documents") and markers_match:
        try:
            entry["items"] = _verified_rows(doc, dict(obj, id=target), paths, selected, amounts)
        except Exception as error:
            logging.info("No verified project lines for document %s (%s)", doc.get("id"), type(error).__name__)
    if not entry["items"]:
        entry["review"] = str(doc.get("invoice_number") or doc.get("id") or "—")


def _other_project_marked(path, marking):
    """A full saved share must not override explicit conflicting project references."""
    try:
        for page in PdfReader(path).pages:
            text = page.extract_text() or ""
            markers = re.findall(r"(?:Proj\.?\s*nr\.?|Märke/Ordnr\.?|Lev\.adr|Märkning|Projektnummer)"
                                 r"\s*:?\s*(P\s*\d{4,6})\b", text, re.I)
            if any(normalize_object_marking(marker) != normalize_object_marking(marking) for marker in markers):
                return True
    except Exception:
        return True
    return False


def prepare_attachments(entries, obj, mode, font, bold_font, *, swedish=True):
    """Replace mixed sources before merging. Several extracts can share the same page."""
    if mode not in ("auto", "original", "extract"):
        raise ValueError("Неизвестный режим приложений.")
    for number, entry in enumerate(entries, 1):
        entry["number"] = number
        _plan(entry, obj, mode)
    extracts = [entry for entry in entries if entry.get("extract")]
    if not extracts:
        return None
    return _render(extracts, obj, font, bold_font, swedish)


def review_message(entries):
    numbers = [entry["review"] for entry in entries if entry.get("review")]
    if not numbers:
        return ""
    return ("Не удалось сверить товарные строки. В PDF только доля объекта без оригинала. "
            "Проверьте документы № " + ", ".join(numbers[:8]) +
            (f" и ещё {len(numbers) - 8}" if len(numbers) > 8 else "") + ".")


def _money(amount):
    return "—" if amount is None else f"{amount:,.2f}".replace(",", " ").replace(".", ",")


def _render(extracts, obj, font, bold, sv):
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, leftMargin=36, rightMargin=36,
                            topMargin=68, bottomMargin=48, title="Kostnadsspecifikation")
    ink = colors.HexColor("#183649")
    teal = colors.HexColor("#106658")
    body = ParagraphStyle("row", fontName=font, fontSize=9, leading=12, textColor=ink)
    right = ParagraphStyle("number", parent=body, alignment=2)
    header = ParagraphStyle("supplier", parent=body, fontName=bold, fontSize=11, leading=15,
                            spaceBefore=14, spaceAfter=5, keepWithNext=True)
    strong = ParagraphStyle("total", parent=right, fontName=bold, textColor=teal)
    scope = " · ".join(str(x) for x in (obj.get("markning"), obj.get("name")) if x)

    def decorate(c, _):
        c.saveState()
        c.setFillColor(ink)
        c.setFont(bold, 15)
        c.drawString(42, A4[1]-34, "Kostnadsspecifikation" if sv else "Расходы по объекту")
        c.setFont(font, 9)
        label = scope[:180] + "…" if len(scope) > 180 else scope
        while c.stringWidth(label, font, 9) > A4[0]-90:
            label = label[:-4] + "…"
        c.drawString(42, A4[1]-51, label)
        c.setStrokeColor(teal)
        c.line(42, A4[1]-59, A4[0]-42, A4[1]-59)
        c.drawString(42, 27, "Utdrag ur leverantörsunderlag. Endast kostnader för detta objekt visas."
                     if sv else "Указана только доля объекта. Оригинал хранится отдельно.")
        c.restoreState()

    def record_page(flowable):
        if hasattr(flowable, "attachment"):
            flowable.attachment["extract_page"] = doc.page

    doc.afterFlowable = record_page
    story = []
    for entry in extracts:
        source = entry["document"]
        title = " · ".join(str(x) for x in (
            ("Bilaga " if sv else "Приложение ") + str(entry["number"]), source.get("supplier_name"),
            source.get("invoice_number"), source.get("document_date")) if x)
        heading = Paragraph(escape(title), header)
        heading.attachment = entry
        story.append(heading)
        amounts = entry["amounts"]
        currency = str(source.get("currency_code") or "—")
        rows = []
        items = entry["items"]
        if items:
            rows.append(["Order", "Artikel / beskrivning", "Antal", "Exkl. moms"] if sv else
                        ["Заказ", "Товар / описание", "Кол-во", "Без НДС"])
            for item in items:
                description = item.get("product") or item.get("description") or item["item"]
                rows.append([item["order_id"], description[:400], item.get("quantity") or "—",
                             _money(parse_decimal(item["net_amount"]))])
        else:
            rows.append(["Bekräftad kostnadsandel. Artikelspecifikation saknas." if sv else
                         "Подтверждённая доля объекта. Детализация товаров недоступна.", "", "", ""])
        net, vat, gross = (_money(amounts[key]) for key in ("net_amount", "vat_amount", "gross_amount"))
        summary = (f"Exkl. moms {net}  ·  Moms {vat}" if sv else f"Без НДС {net}  ·  НДС {vat}")
        if amounts["rounding_amount"]:
            summary += ("    Avrundning " if sv else "    Округление ") + _money(amounts["rounding_amount"])
        rows.append([summary, "", "", ("Inkl. moms " if sv else "С НДС ") + f"{gross} {currency}"])
        cells = [[Paragraph(escape(str(value)), strong if i == len(rows)-1 and j == 3 else
                            right if j == 3 else body) for j, value in enumerate(row)]
                 for i, row in enumerate(rows)]
        table = LongTable(cells, colWidths=[84, 210, 63, 152], repeatRows=1 if items else 0)
        styles = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E3EDF4")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#F4F8FA")]),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#DDF1E9")),
            ("SPAN", (0, -1), (2, -1)), ("NOSPLIT", (0, -2), (-1, -1)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]
        if not items:
            styles.append(("SPAN", (0, 0), (-1, 0)))
        table.setStyle(TableStyle(styles))
        story.append(table)
    doc.build(story, onFirstPage=decorate, onLaterPages=decorate)
    return PdfReader(BytesIO(output.getvalue()))
