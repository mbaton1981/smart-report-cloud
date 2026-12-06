"""Editable Swedish employment agreements. Archived PDFs carry their own printable terms."""
from io import BytesIO
import json
from xml.sax.saxutils import escape

from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


KINDS = {"trial": "Provanställning · испытательный срок", "continuation": "Tillsvidareanställning · бессрочный"}
EMPLOYER = {"company": "Namn", "org": "Org.nr", "company_address": "Adress", "company_post": "Postadress",
            "company_phone": "Telefon", "company_email": "E-post", "representative": "Namnförtydligande, arbetsgivare"}
PERSON = {"employee": "Namn", "identifier": "Personnummer", "address": "Adress", "post": "Postadress",
          "bank": "Bank", "clearing": "Clearingnr / BIC", "account": "Kontonr / IBAN"}
TERMS = {"role": "Anställning/befattning", "start": "Tillträdesdatum", "form": "Anställningsform",
         "period_from": "Fr.o.m.", "period_to": "T.o.m.", "duties": "Arbetsuppgifter", "place": "Arbetsplats",
         "pay": "Överenskommen lön", "hours": "Överenskommen arbetstid", "holiday": "Semester",
         "insurance": "Försäkring", "notice": "Uppsägningstid", "other": "Övrigt", "signed_date": "Datum"}
FIELDS = EMPLOYER | PERSON | TERMS
TRIAL = {
    "role": "Byggnadsarbetare",
    "form": "Den anställde är anställd på provanställningen som löper i högst sex månader, med möjlighet för förlängning.",
    "duties": "Den anställde anställs för att arbeta som Byggnadsarbetare, olika varjerande uppgifter inom bygget\n"
              "Din organisatoriska placering och uppdrag är i olika regioner i Stockholms län. Som anställd på bolaget "
              "förväntar vi oss att du förutom att utföra ditt arbete , följer givna ordning-och arbetsmiljöregler samt "
              "naturligtvis samarbetar med dina kollegor och är lojal. Du ska även tillvarata Bolags intressen och under "
              "anställningstiden får du inte arbetshindrande eller bedriva konkurrerande bisysla. Bisyssla som kan vara av "
              "arbetshindrande eller förtroendeskadlig karaktär ska vara accepterad och godkänd av arbetsgivaren. "
              "Beroende på ekonomiska och/eller affärsmässiga skäl kan din anställning innebära att du får nya arbetsuppgifter.",
    "place": "Den anställdes arbetsplats är varierande efter behov.",
    "pay": "Timlön utgår med {rate} kr och utbetalas den 25:e i månaden efter intjänandemånaden.\n"
           "Om den 25:e dagen i månaden är en helgdag utbetalas lönen dagen innan helgledigheten.",
    "hours": "Den anställde anställs på heltid med arbetstid mellan kl 7:00 och 16:00 alla dagar i veckan, "
             "eller enligt arbetschema från arbetsgivaren. Lunchrast är i förekommande fall 60 minuter.",
    "holiday": "Semesterersättning utgår med 12% av bruttolönen enligt semesterlagen. Den anställde har rätt till 25 dagars semesterledighet.",
    "insurance": "FORA",
    "notice": "Vill arbetsgivaren avsluta provanställningen ska arbetstagaren underrättas minst två veckor i förväg.",
    "other": "Den anställde skall följa arbetsgivarens ordningsregler, arbetsmiljöregler, samarbeta, vara lojal och verka I "
             "arbetsgivarens intressen samt iakttaga sekretess under och efter sin tid som anställd hos arbetsgivaren.",
}
ARCHIVE_PREFIX = "SmartReport-Anstallningsavtal-"
FORMAT = "SmartReport employment agreement v1"
CONTINUATION = dict(TRIAL, form="Anställningen gäller tills vidare.", notice="")


def new_agreement(kind, template, employer, record=None):
    values = dict.fromkeys(FIELDS, "")
    values.update({k: employer.get(k, "") for k in EMPLOYER})
    values.update({k: template[k] for k in TERMS if k in template})
    rate = None
    if record:
        card = record["card"]
        foreign = card["account_type"] == "foreign"
        values.update(employee=record["name"], identifier=card["identifier"], address=card["address"],
                      post=" ".join(filter(None, (card["postal_code"], card["city"]))), bank=card["bank_name"],
                      clearing=card["bic" if foreign else "clearing"], account=card["iban" if foreign else "account_number"])
        values["start"] = card["start_date"]
        if kind == "trial":
            values.update(period_from=card["start_date"], period_to=card["end_date"])
        rate = record.get("salary_rate")
    rate_text = f"{rate:.2f}".rstrip("0").rstrip(".").replace(".", ",") if rate and rate > 0 else "________"
    values["pay"] = values["pay"].replace("{rate}", rate_text)
    return values


def read_agreement(raw):
    metadata = PdfReader(BytesIO(raw)).metadata
    if not metadata or metadata.title != "Anställningsavtal":
        raise ValueError("Этот PDF не содержит редактируемой версии SmartReport.")
    data = json.loads(metadata.subject or "{}")
    if (not isinstance(data, dict) or data.get("format") != FORMAT or data.get("kind") not in KINDS
            or not isinstance(data.get("fields"), dict) or data["fields"].keys() != FIELDS.keys()
            or not all(isinstance(v, str) for v in data["fields"].values())):
        raise ValueError("Не удалось прочитать сохранённые условия договора.")
    return data["kind"], data["fields"]


def agreement_pdf(kind, values):
    regular, bold = ("CustomArial", "CustomArialBold") if "CustomArialBold" in pdfmetrics.getRegisteredFontNames() else ("Helvetica", "Helvetica-Bold")
    def para(text, size=9, strong=False):
        style = ParagraphStyle("avtal", fontName=bold if strong else regular, fontSize=size,
                               leading=size * 1.2, textColor=colors.HexColor("#172737"))
        return Paragraph(escape(text or "________________").replace("\n", "<br/>"), style)

    stream = BytesIO()
    width = A4[0] - 68
    pdf = SimpleDocTemplate(stream, pagesize=A4, leftMargin=28, rightMargin=28, topMargin=22, bottomMargin=24,
                            title="Anställningsavtal", author=values["company"],
                            subject=json.dumps(dict(format=FORMAT, kind=kind, fields=values), ensure_ascii=True))
    story = [para("Anställningsavtal", 19, True), Spacer(1, 6)]
    def pair(label, text):
        return [para(label, 8, True), para(text)]
    left = [para("Arbetsgivare", 12, True), Spacer(1, 4)]
    right = [para("Anställd", 12, True), Spacer(1, 4)]
    for column, keys in ((left, ("company", "org", "company_address", "company_post", "company_phone", "company_email")),
                         (right, ("employee", "identifier", "address", "post", "bank", "clearing", "account"))):
        for key in keys:
            column.append(para(f"{FIELDS[key]}: {values[key] or '________________'}"))
    story += [Table([[left, right]], colWidths=[width/2]*2, style=[("VALIGN",(0,0),(-1,-1),"TOP"),
               ("BACKGROUND",(0,0),(-1,-1),colors.HexColor("#edf2f5"))]), Spacer(1, 7)]
    rows = [pair(TERMS[k], values[k]) for k in TERMS
            if k != "signed_date" and (k != "period_to" or kind == "trial")]
    table = Table(rows, colWidths=[110, width-110], splitInRow=1)
    table.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP"),
        ("LINEBELOW",(0,0),(-1,-1),0.35,colors.HexColor("#b9c9d1")),
        ("TOPPADDING",(0,0),(-1,-1),3), ("BOTTOMPADDING",(0,0),(-1,-1),3)]))
    story += [table, KeepTogether([Spacer(1, 8), para("Datum och underskrifter", 11, True),
              para("Datum: " + (values["signed_date"] or "________________")), Spacer(1, 18),
              Table([[para("_______________________________"), para("_______________________________")],
                     [para("Arbetsgivare · " + values["representative"]), para("Anställd · " + values["employee"])]],
                    colWidths=[width/2]*2)])]
    pdf.build(story)
    return stream.getvalue()
