"""Transient highlights in the original document. Never edit OCR or file contents."""
import math
import re

from PyQt6.QtCore import QEvent, QObject, QRectF, Qt
from PyQt6.QtGui import QBrush, QColor, QPen
from PyQt6.QtWidgets import QLabel

from expense_documents import extract_local_document, parse_invoice_money


_FIELDS = {
    "vat_amount": ("НДС", "#d56b06", r"\b(?:moms|vat|inr\s+vara)\b"),
    "gross_amount": ("Итог", "#00846f", r"\b(?:summa|att betala|total(?:t|tsek)?|brutto)\b"),
    "amount_due": ("К оплате", "#00846f", r"\b(?:att betala|summa|total(?:t|tsek)?|amount due)\b"),
    "net_amount": ("Без НДС", "#236eca", r"\b(?:netto|exkl\.?\s*moms|subtotal)\b"),
}
_MONEY = re.compile(r"(?<![\d.,])[-−]?(?:\d{1,3}(?:[ \u00a0\u202f.]\d{3})+|\d+)[.,]\d{2}(?![\d.,]|\s*%)")


def preview_pages(extraction, attachment=0):
    return [
        {"attachment_index": attachment, "page": number, "elements": elements,
         "ocr_pdf": number in getattr(extraction, "ocr_pdf_pages", ())}
        for number, elements in enumerate(extraction.page_elements or (), 1)
    ]


def _rect(cell):
    try:
        coords = [float(cell[key]) for key in ("x0", "y0", "x1", "y1")]
    except (KeyError, ValueError, TypeError):
        return None
    if not all(map(math.isfinite, coords)):
        return None
    x, y, right, bottom = coords
    box = QRectF(x, y, right - x, bottom - y)
    return box if box.isValid() else None


def _candidates(elements):
    cells = [(str(c.get("text") or "").strip(), _rect(c)) for c in elements]
    cells = [(text, box) for text, box in cells if text and box is not None]
    for index, (text, box) in enumerate(cells):
        # PDF text commonly splits "3 125,00" at the thousands separator.
        parts = [text]
        for prefix, before in reversed(cells[max(0, index - 3):index]):
            if (not re.fullmatch(r"\d{1,3}", prefix)
                    or not re.fullmatch(r"\d{3}(?: \d{3})*[.,]\d\d", " ".join(parts))
                    or abs(before.center().y() - box.center().y()) > box.height() * .45
                    or not -1 <= box.left() - before.right() <= box.height() * .65):
                break
            parts.insert(0, prefix)
            box = box.united(before)
        text = " ".join(parts)
        for match in _MONEY.finditer(text):
            value = parse_invoice_money(match.group())
            if value is None:
                continue
            # An OCR element may contain a full tax row. Limit the overlay to
            # the matching substring instead of painting all three amounts.
            width = box.width() / len(text)
            amount_box = QRectF(box.left() + match.start() * width, box.top(),
                                (match.end() - match.start()) * width, box.height())
            yield value, amount_box, box, text, cells, index


def locate_amount(pages, key, value, sources):
    target = parse_invoice_money(value)
    if target is None:
        return None
    matches = {}
    source_keys = [key]
    if key in ("amount_due", "gross_amount"):
        source_keys.append("amount_due" if key == "gross_amount" else "gross_amount")
    for page in pages:
        coord = page.get("attachment_index", 0), page["page"]
        refs = [src for k in source_keys for src in (sources.get(k) or ())
                if isinstance(src, dict) and (src.get("attachment_index", 0), src.get("page", 1)) == coord]
        for amount, rect, cell, text, cells, index in _candidates(page.get("elements") or ()):
            if amount != target:
                continue
            score = 0
            for src in refs:
                box = src.get("box")
                if isinstance(box, (list, tuple)) and len(box) == 4 and all(isinstance(n, (int, float)) for n in box):
                    if QRectF(box[0], box[1], box[2]-box[0], box[3]-box[1]).contains(rect.center()):
                        score = 5
            pattern = _FIELDS[key][2]
            # A slanted till photo can put Summa[2] slightly above the total.
            # Prefer the actual till total over the card payment or tax breakdown.
            if key in ("amount_due", "gross_amount") and index:
                previous, before = cells[index-1]
                if (re.fullmatch(r"(?:summa(?:\[\d+\])?|att betala|totalt?)\s*:?", previous, re.I)
                        and before.right() <= rect.left()
                        and abs(before.center().y()-cell.center().y()) <= cell.height()*1.25):
                    score = max(score, 4)
            if re.search(pattern, text, re.I):
                score = max(score, 3)
            elif any(b.right() <= rect.left() and abs(b.center().y()-cell.center().y()) < cell.height() * .65
                     and re.search(pattern, t, re.I) for t, b in cells):
                score = max(score, 2)
            elif refs:
                score = max(score, 1)
            matches[(*coord, *rect.getRect())] = score, page, rect
    if not matches:
        return None
    highest = max(item[0] for item in matches.values())
    best = [item for item in matches.values() if item[0] == highest]
    return best[0][1:] if len(best) == 1 else None


class AmountHighlight(QObject):
    def __init__(self, gallery, inputs, paths, pages, sources):
        super().__init__(gallery)
        self.gallery = gallery
        self.paths = paths
        self.note = QLabel()
        self.note.setObjectName("amountHighlightHint")
        self.note.setWordWrap(True)
        self.note.hide()
        gallery.layout().insertWidget(gallery.layout().count()-1, self.note)
        self.fields = {widget: key for key, widget in inputs.items() if key in _FIELDS}
        self.overlay = None
        for field in self.fields:
            field.installEventFilter(self)
            field.textChanged.connect(self.clear)
            field.setToolTip("Нажмите, чтобы увидеть сумму на оригинале")
        self.reset(pages, sources)

    def reset(self, pages, sources):
        self.clear()
        self.pages = pages
        self.sources = sources or {}

    def clear(self):
        if self.overlay is not None:
            self.gallery.preview.scene().removeItem(self.overlay)
            self.overlay = None
        self.note.hide()

    def eventFilter(self, field, event):
        if (field in self.fields and self.gallery.isVisible()
                and (event.type() == QEvent.Type.MouseButtonPress
                     or event.type() == QEvent.Type.FocusIn and event.reason() in (
                         Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason))):
            self.show_amount(self.fields[field], field.text())
        return False

    def show_amount(self, key, value):
        self.clear()
        if self.pages is None:
            self.pages = []
            for attachment, path in enumerate(self.paths):
                try:
                    self.pages.extend(preview_pages(extract_local_document(path), attachment))
                except Exception:
                    self.pages = []
                    break
        match = locate_amount(self.pages, key, value, self.sources)
        label, color, _ = _FIELDS[key]
        if not match:
            self.note.setText(f"{label} · Не удалось однозначно найти сумму. Сверьте оригинал.")
            self.note.show()
            return
        page, rect = match
        gallery = self.gallery
        attachment = page.get("attachment_index", 0)
        if not 0 <= attachment < len(gallery._attachment_offsets):
            return
        index = gallery._attachment_offsets[attachment] + page["page"] - 1
        if not 0 <= index < len(gallery._pages):
            return
        if gallery._page_index != index:
            gallery.show_page(index)
        view = gallery.preview
        scale = 1.0
        if gallery._pages[index][0] == "pdf":
            scale = .75 if page.get("ocr_pdf") else 1.5
        box = QRectF(*(n * scale for n in rect.getRect()))
        bounds = view._image.boundingRect()
        if not bounds.contains(box.center()):
            return
        pen = QPen(QColor(color), 2)
        pen.setCosmetic(True)
        fill = QColor(color)
        fill.setAlpha(50)
        self.note.setText(f"{label} · {value}   ·   стр. {page['page']}")
        self.note.show()
        self.overlay = view.scene().addRect(box.adjusted(-4, -3, 4, 3).intersected(bounds),
                                            pen, QBrush(fill))
        self.overlay.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        view.centerOn(self.overlay)
