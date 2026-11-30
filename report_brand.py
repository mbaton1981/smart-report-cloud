"""Print-sized company wordmark and title row for SmartReport PDFs."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image as PillowImage
from reportlab.lib import colors
from reportlab.platypus import Image, Table, TableStyle


@lru_cache(maxsize=1)
def _wordmark_png():
    with PillowImage.open(Path(__file__).resolve().parent / "assets" / "bygger-wordmark.png") as original:
        mark = original.crop(original.getbbox())
        mark.thumbnail((800, 200), PillowImage.Resampling.LANCZOS)
        white = PillowImage.new("L", mark.size, 255)
        white.paste(mark.convert("L"), mask=mark.getchannel("A"))
        stream = BytesIO()
        white.save(stream, format="PNG")
        return stream.getvalue()


def report_wordmark(width):
    logo = Image(BytesIO(_wordmark_png()))
    logo.drawWidth = width
    logo.drawHeight = width * logo.imageHeight / logo.imageWidth
    return logo


def report_heading(*paragraphs):
    logo = report_wordmark(100)
    return Table([[list(paragraphs), logo]], colWidths=["*", 114], hAlign="LEFT", spaceAfter=7,
                 style=TableStyle([
                     ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                     ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                     ("LEFTPADDING", (0, 0), (-1, -1), 0),
                     ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                     ("TOPPADDING", (0, 0), (-1, -1), 0),
                     ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                     ("LINEBELOW", (0, 0), (-1, -1), 0.6, colors.HexColor("#9ab6ad")),
                 ]))
