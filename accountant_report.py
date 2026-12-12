"""Build an invoice handoff from the selected work and supplier allocations."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import re

from report_brand import report_heading
from report_attachments import prepare_attachments, review_message
from xml.sax.saxutils import escape

from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Flowable, LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, TableStyle

from customer_billing import expense_quote, priced_report
from customer_pricing import row_prices
from customer_report import REPORT_ISSUER_NAME
from expense_categories import CATEGORY_SUBCONTRACTOR_WORK, confirmed_expense_category
from expense_documents import parse_decimal
from object_package_report import _prepare_sources, expense_document_key
from object_package_swedish import swedish_category
from payroll_auto import PREMIUM
from swedish_translation import CYRILLIC


REPORT_TITLE = "Faktureringsunderlag"


def _object_heading(obj, separator=" · "):
    return separator.join(str(x) for x in (obj.get("markning"), obj["name"]) if x)


def accountant_pdf_filename(obj, cutoff, *, period_start=None, draft=False):
    scope = " ".join(_object_heading(obj, " - ").split())
    scope = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", scope)
    # Keep Swedish letters and reserve room for the period even for long addresses.
    scope = scope[:96].encode("utf-8")[:180].decode("utf-8", "ignore").strip(" .-")
    period = f"{period_start} till {cutoff}" if period_start else f"till och med {cutoff}"
    parts = ("Utkast" if draft else "", REPORT_TITLE, scope, period)
    return " - ".join(part for part in parts if part) + ".pdf"


TIME_LABELS = {
    "day": "Ordinarie arbete",
    "ob1": "OB 1",
    "ob2": "OB 2",
    "ob3": "OB 3 natt",
    "helg": "OB helg",
    "ot_a": "Övertid A",
    "ot_b": "Övertid B",
    "ot_c": "Övertid C",
    "ot_d": "Övertid D",
    "unknown": "Arbetstid att kontrollera",
}
CENT = Decimal("0.01")
ZERO = Decimal(0)


class _AppendixReference(Flowable):
    """Reserve a line for a PDF page number resolved after the journal is paginated."""

    def __init__(self, number):
        super().__init__()
        self.number = number
        self.height = 12

    def draw(self):
        self.canv.doForm(f"appendix-page-{self.number}")


def decimal(value):
    return Decimal(str(value))


def money(value, currency="SEK"):
    if value is None:
        return "Att kontrollera"
    text = f"{decimal(value):,.2f}".replace(",", " ").replace(".", ",")
    return f"{text} {currency}"


def quantity(value):
    return f"{decimal(value):.4f}".rstrip("0").rstrip(".").replace(".", ",")


def work_parts(report, row):
    parts = report.get("accountant_payroll", {}).get(row["sync_id"], {}).get("segments", [])
    if parts and abs(sum(part["hours"] for part in parts) - float(row["hours"])) < .00001:
        return parts
    return [{"hours": row["hours"], "category": "unknown"}]


def line_details(report, row):
    lines = []
    for part in work_parts(report, row):
        interval = ""
        if part.get("start_time") and part.get("end_time"):
            interval = f"{part['start_time']}-{part['end_time']} "
        lines.append(f"{interval}{TIME_LABELS[part['category']]}: {quantity(part['hours'])} h")
    return "\n".join(lines)


def summarize_accountant(report, entries, *, include_trips=True, rates=None, use_saved_terms=True, material_percent=0,
                        subcontract_percent=0):
    rates = rates or {}
    expenses, shifts = [], []
    for entry in entries:
        (shifts if entry["member"]["kind"] == "shift" else expenses).append(entry)
    work = defaultdict(Decimal)
    materials = defaultdict(lambda: {"known": ZERO, "count": 0, "missing": 0, "markup": None})
    markups = defaultdict(lambda: {"base": ZERO, "markup": ZERO, "count": 0, "missing": 0})
    stored_terms = []
    for entry in shifts:
        row = entry["row"]
        try:
            prices = row_prices(row)
        except (TypeError, ValueError, KeyError):
            prices = {"base": None, "travel": None}
        if prices.get("fixed") or (use_saved_terms and any(
                prices.get(key) for key in ("supplement_allocation", "interval_terms", "ob"))):
            stored_terms.append(row)
            continue
        base = rates.get("day", prices["base"])
        for part in work_parts(report, row):
            category = part["category"]
            rate = rates.get(category)
            if rate is None and base is not None and category != "unknown":
                percent = rates.get(category + "_percent", decimal(PREMIUM[category]) * 100)
                rate = decimal(base) * (1 + decimal(percent) / 100)
            if rate is not None:
                rate = decimal(rate).quantize(CENT, rounding=ROUND_HALF_UP)
            work[TIME_LABELS[category], "h", rate] += decimal(part["hours"])
        if include_trips and row.get("transport"):
            travel = rates.get("trip", prices["travel"])
            work["Resor", "st", decimal(travel) if travel is not None else None] += decimal(row["transport"])
    lines = [
        (label, count, unit, rate, (count * rate).quantize(CENT, rounding=ROUND_HALF_UP)
         if rate is not None else None)
        for (label, unit, rate), count in work.items()
    ]
    if stored_terms:
        try:
            stored = priced_report(report, stored_terms)
        except (ValueError, KeyError, TypeError):
            lines.append(("Sparade kundvillkor", None, "", None, None))
        else:
            for line in stored["cost_lines"]:
                count = decimal(line["quantity"])
                rate = decimal(line["rate"]) if line["rate"] is not None else None
                amount = decimal(line["amount"]) if line["amount"] is not None else None
                if line["label"].startswith("Resa"):
                    if not include_trips:
                        continue
                    if "trip" in rates:
                        rate = rates["trip"]
                        amount = (count * rate).quantize(CENT, rounding=ROUND_HALF_UP)
                lines.append((line["label"], count, line["unit"], rate, amount))
    hours = sum((decimal(entry["row"]["hours"]) for entry in shifts), ZERO)
    trips = sum((decimal(entry["row"].get("transport") or 0) for entry in shifts), ZERO) if include_trips else ZERO
    for entry in expenses:
        allocation = entry.get("display_allocation", entry["allocation"])
        part = entry["allocation"]
        category = entry.get("category") or confirmed_expense_category(
            part.get("expense_category"), part.get("expense_category_source"))[0]
        supplier = ""
        if category == CATEGORY_SUBCONTRACTOR_WORK:
            supplier = " ".join((entry["document"].get("supplier_name") or "").split()) or "Leverantör saknas"
        key = (swedish_category(category), entry["currency"], supplier.casefold())
        group = materials[key]
        group.setdefault("supplier", supplier)
        net = parse_decimal(allocation.get("net_amount"))
        quote = expense_quote(part, material_percent, net, subcontract_percent)
        if quote:
            currency_markup = markups[category, entry["currency"]]
            if group["markup"] is None:
                group["markup"] = ZERO
            if net is None:
                currency_markup["missing"] += 1
            else:
                currency_markup["count"] += 1
                currency_markup["base"] += net
                currency_markup["markup"] += Decimal(quote["markup"])
                group["markup"] += Decimal(quote["markup"])
        if net is None:
            group["missing"] += 1
        else:
            group["count"] += 1
            group["known"] += net
    known = sum((line[-1] for line in lines if line[-1] is not None), ZERO)
    known += sum((item["known"] for (_, currency, _), item in materials.items() if currency == "SEK"), ZERO)
    known += sum((item["markup"] for (_, currency), item in markups.items() if currency == "SEK"), ZERO)
    complete = all(line[-1] is not None for line in lines) and all(
        currency == "SEK" and not item["missing"] for (_, currency, _), item in materials.items()
    )
    return dict(shifts=shifts, expenses=expenses, lines=lines, materials=materials, hours=hours, trips=trips,
                total=known if complete else None, known=known, markups=markups, stored_terms=bool(stored_terms))


def write_accountant_report(filepath, obj, entries, report, cutoff, *, font, bold_font, period_start=None,
                            include_trips=True, include_journal=True, rates=None, use_saved_terms=True,
                            copy_documents=(), source_paths=None, source_errors=None, material_percent=0, subcontract_percent=0,
                            attachment_mode="auto", copy_indexes=None):
    """Render the handoff and merge selected supplier copies after its own pages."""
    filepath = Path(filepath)
    summary = summarize_accountant(report, entries, include_trips=include_trips,
                                   rates=rates, use_saved_terms=use_saved_terms, material_percent=material_percent,
                                   subcontract_percent=subcontract_percent)
    selected = defaultdict(set)
    display = defaultdict(dict)
    for entry in summary["expenses"]:
        key = expense_document_key(entry["document"])
        index = entry["member"].get("index")
        if copy_indexes is None or index in copy_indexes.get(key, ()):
            selected[key].add(index)
            display[key][index] = entry.get("display_allocation", entry["allocation"])
    documents = [d for d in copy_documents if expense_document_key(d) in selected] if attachment_mode != "none" else []
    copies = _prepare_sources(documents, source_paths or {}, source_errors or {}, filepath.parent)
    for copy in copies:
        key = expense_document_key(copy["document"])
        copy.update(indexes=selected[key], display=display[key])
    extracts = prepare_attachments(copies, obj, attachment_mode, font, bold_font) if copies else None
    extract_count = len(extracts.pages) if extracts else 0
    appendix_numbers = {expense_document_key(item["document"]): i for i, item in enumerate(copies, 1)}
    style = ParagraphStyle("AccountantBody", fontName=font, fontSize=9, leading=12,
                           textColor=colors.HexColor("#173346"))
    title = ParagraphStyle("AccountantTitle", parent=style, fontName=bold_font, fontSize=20, leading=25)
    heading = ParagraphStyle("AccountantHeading", parent=style, fontName=bold_font, fontSize=12, leading=16)
    cell_header = ParagraphStyle("AccountantHeader", parent=style, fontName=bold_font)
    amount_style = ParagraphStyle("InvoiceAmount", parent=heading, alignment=2)
    total_style = ParagraphStyle("InvoiceTotal", parent=amount_style, fontSize=14, leading=18,
                                 textColor=colors.HexColor("#133c32"))

    def paragraph(value, selected_style=style):
        return Paragraph(escape(str(value)).replace("\n", "<br/>"), selected_style)

    def table(rows, widths):
        result = LongTable([[value if isinstance(value, Flowable) else
                             paragraph(value, cell_header if i == 0 else style) for value in row]
                            for i, row in enumerate(rows)], colWidths=widths, repeatRows=1, hAlign="LEFT")
        result.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#dceaf2")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f6f8")]),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, 0), (-1, 0), .6, colors.HexColor("#558197")),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        return result

    scope = _object_heading(obj)
    if report.get("translation_draft"):
        scope = "UTKAST – ofullständig översättning · " + scope
    headline = f"Arbetade timmar: {quantity(summary['hours'])} h"
    if include_trips:
        headline += f"  ·  Resor: {quantity(summary['trips'])}"
    period = f"{period_start} - {cutoff}" if period_start else f"Till och med {cutoff}"
    story = [report_heading(paragraph(REPORT_ISSUER_NAME, heading), paragraph(REPORT_TITLE, title)),
             paragraph(scope, heading), paragraph(f"{period} · Markerade poster"),
             Spacer(1, 11), paragraph(headline, heading), Spacer(1, 6)]
    rows = [["Att fakturera", "Beräkning / leverantör", paragraph("Belopp exkl. moms", amount_style)]]
    for label, count, unit, rate, amount in summary["lines"]:
        calculation = f"{quantity(count)} {unit} × {money(rate)}" if count is not None else "—"
        rows.append([label, calculation, paragraph(money(amount), amount_style)])
    foreign_rows = []
    for (label, currency, _), item in sorted(summary["materials"].items()):
        purchase, markup = item["known"], item["markup"]
        calculation = item["supplier"]
        if markup is not None:
            surcharge = f"UE-påslag {subcontract_percent} %" if calculation else f"Materialpåslag {material_percent} %"
            calculation = "\n".join(filter(None, (calculation, f"Inköp {money(purchase, currency)}",
                                                  f"{surcharge} · {money(markup, currency)}")))
        amount = money(purchase + (markup or ZERO), currency)
        if item["missing"]:
            amount = f"{amount} (känd del)" if item["count"] else "Att kontrollera"
            if not item["count"] and markup is not None:
                calculation = item["supplier"]
        if currency == "SEK":
            rows.append([label, calculation, paragraph(amount, amount_style)])
        else:
            foreign_rows.append([label, calculation, amount])
    total_label = "Totalt exkl. moms" if summary["total"] is not None else "Totalt exkl. moms: att kontrollera"
    rows.append([paragraph(total_label, heading), "Känd del i SEK" if summary["total"] is None else "",
                 paragraph(money(summary["known"]), total_style)])
    totals_table = table(rows, [156, 192, 155])
    totals_table.setStyle(TableStyle([
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#dcefe7")),
        ("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor("#538574")),
    ]))
    story.append(totals_table)
    if foreign_rows:
        story.extend([Spacer(1, 6), table([["Utanför SEK-summan", "Beräkning", "Belopp i originalvaluta"],
                                           *foreign_rows], [156, 192, 155])])
    story.append(paragraph("Kontrollera kundpriserna före fakturering."))
    if summary["stored_terms"]:
        story.append(paragraph("Sparade kundvillkor ingår i beräkningen. Dagboken visar tid enligt lönereglerna."))

    if summary["expenses"]:
        story.extend([Spacer(1, 13), paragraph("Leverantörsdokument och fördelade kostnader", heading)])
        rows = [["Datum", "Leverantör / dokument", "Exkl. moms", "Inkl. moms", "Bilaga / PDF-sida"]]
        for entry in summary["expenses"]:
            part = entry.get("display_allocation", entry["allocation"])
            number = appendix_numbers.get(expense_document_key(entry["document"]))
            reference = "—"
            if number and entry["member"].get("index") in copies[number - 1]["indexes"]:
                copy = copies[number - 1]
                if copy["page_count"] or copy.get("extract"):
                    reference = _AppendixReference(number)
                else:
                    reference = "Kopia saknas"
            rows.append([entry["date"], entry["label"], money(parse_decimal(part.get("net_amount")), entry["currency"]),
                         money(parse_decimal(part.get("gross_amount")), entry["currency"]), reference])
        story.append(table(rows, [63, 174, 91, 91, 84]))
    if include_journal and summary["shifts"]:
        story.extend([PageBreak(), paragraph("Dagbok", title), paragraph(scope, heading), Spacer(1, 8)])
        rows = [["Datum", "Medarbetare", "Arbetsbeskrivning / tid", "Timmar", *(["Resor"] if include_trips else [])]]
        translations = report.get("journal_translations", {})
        for entry in summary["shifts"]:
            row = entry["row"]
            description = (translations.get(row["sync_id"]) or "").strip()
            if not description or CYRILLIC.search(description):
                description = ("Svensk översättning saknas" if (row.get("comment") or "").strip()
                               else "Arbetsbeskrivning saknas")
            details = f"{description}\n{line_details(report, row)}"
            rows.append([row["date"], row["employee"], details, quantity(row["hours"]),
                         *([quantity(row.get("transport") or 0)] if include_trips else [])])
        story.append(table(rows, [63, 104, 225, 61, 50] if include_trips else [63, 104, 275, 61]))
    if copies and not extracts:
        story.extend([PageBreak(), paragraph("Bilagor", title),
                      paragraph("Kostnadsandelar och bifogade leverantörsdokument."),
                      Spacer(1, 7)])
        for index, item in enumerate(copies, 1):
            doc = item["document"]
            label = " · ".join(str(x) for x in (doc.get("supplier_name"), doc.get("invoice_number")) if x)
            count = item["page_count"]
            note = "1 sida" if count == 1 else f"{count} sidor" if count else "Kopia saknas"
            if item["error"] and item["page_count"]:
                note += " (ofullständig kopia)"
            story.append(paragraph(f"Bilaga {index} · {label or doc['id']} · {note}"))

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont(font, 8)
        canvas.drawRightString(A4[0] - 42, 20, f"Sida {document.page}")
        canvas.restoreState()

    class AppendixCanvas(Canvas):
        def save(self):
            # ReportLab has finished all body pages. Supplier originals follow in this order.
            first = self.getPageNumber()
            next_page = first + extract_count
            for number, copy in enumerate(copies, 1):
                if not copy["page_count"] and not copy.get("extract"):
                    continue
                page = first + copy["extract_page"] - 1 if copy.get("extract") else next_page
                self.beginForm(f"appendix-page-{number}")
                self.setFont(font, 9)
                self.setFillColor(style.textColor)
                self.drawString(0, 2, f"{number} · s. {page}" + (" (delvis)" if copy["error"] and not copy.get("extract") else ""))
                self.endForm()
                next_page += copy["page_count"]
            super().save()

    main = filepath.with_name("accountant-main.pdf") if copies else filepath
    SimpleDocTemplate(str(main), pagesize=A4, leftMargin=40, rightMargin=40,
                      topMargin=35, bottomMargin=35, title=REPORT_TITLE).build(
                          story, onFirstPage=footer, onLaterPages=footer, canvasmaker=AppendixCanvas)
    if copies:
        writer = PdfWriter()
        writer.append(PdfReader(str(main)), import_outline=False)
        first = len(writer.pages)
        if extracts:
            writer.append(extracts, import_outline=False)
        for index, item in enumerate(copies, 1):
            doc = item["document"]
            bookmark = " · ".join(str(x) for x in
                                  (f"Bilaga {index}", doc.get("supplier_name"), doc.get("invoice_number")) if x)
            if item.get("extract"):
                writer.add_outline_item(bookmark, first + item["extract_page"] - 1)
            for part_index, path in enumerate(item["source_paths"], 1):
                writer.append(str(path), outline_item=bookmark if part_index == 1 else None,
                              import_outline=False)
        with filepath.open("wb") as output:
            writer.write(output)
        writer.close()
    return review_message(copies)
