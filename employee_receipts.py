"""Private employee outlays, reviewed independently of wages and project albums."""
from collections import defaultdict
from calendar import monthrange
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
import hashlib
import hmac
import re
import secrets
from zoneinfo import ZoneInfo

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, session, url_for
from PIL import Image, ImageOps, UnidentifiedImageError
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from report_weeks import with_weeks


STATUS = {"pending": "На проверке", "approved": "К возмещению", "paid": "Выплачено", "rejected": "Отклонено"}
LIMIT = 12 * 1024 * 1024


def ensure_receipts_schema(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS employee_outlays (
        id INTEGER PRIMARY KEY, employee_id INTEGER NOT NULL REFERENCES meta_employees(id),
        purchase_date TEXT NOT NULL, payroll_date TEXT NOT NULL, description TEXT NOT NULL,
        cents INTEGER NOT NULL CHECK(cents>0), digest TEXT NOT NULL UNIQUE,
        image BLOB NOT NULL, mime TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','paid','rejected')),
        reviewed_by INTEGER, reviewed_at TEXT, paid_by INTEGER, paid_at TEXT)""")
    cursor.execute("CREATE INDEX IF NOT EXISTS outlays_period ON employee_outlays(status,payroll_date)")
    cursor.execute("CREATE INDEX IF NOT EXISTS outlays_match ON employee_outlays(employee_id,purchase_date,cents)")
    if "submitted_on" not in {row[1] for row in cursor.execute("PRAGMA table_info(employee_outlays)")}:
        cursor.execute("ALTER TABLE employee_outlays ADD COLUMN submitted_on TEXT")


def money(cents):
    whole, fraction = divmod(cents, 100)
    return f"{whole:,}".replace(",", " ") + f",{fraction:02d}"


def valid_date(value):
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value:
            return day
    except (TypeError, ValueError):
        pass
    abort(400, "Проверьте дату.")


def receipt_pages(data):
    if data.startswith(b"%PDF-"):
        import pypdfium2 as pdfium
        try:
            with pdfium.PdfDocument(data) as document:
                if not 1 <= len(document) <= 5:
                    raise ValueError
                for page_number in range(len(document)):
                    page = document[page_number]
                    try:
                        w, h = page.get_size()
                        if not (1 <= w <= 15000 and 1 <= h <= 15000):
                            raise ValueError
                        bitmap = page.render(scale=min(2.5, 2700 / max(w, h)))
                        try:
                            out = BytesIO()
                            bitmap.to_pil().convert("RGB").save(out, "JPEG", quality=86)
                            yield "application/pdf", out.getvalue()
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
        except pdfium.PdfiumError as error:
            raise ValueError from error
        return
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as img:
        if img.width * img.height > 55_000_000 or getattr(img, "is_animated", False):
            raise ValueError
        mime = Image.MIME[img.format]
        img.draft("RGB", (3000, 3000))
        img.thumbnail((3000, 3000))
        out = BytesIO()
        ImageOps.exif_transpose(img).convert("RGB").save(out, "JPEG", quality=88)
    yield mime, out.getvalue()


def appendix(db, rows, start, end):
    from object_reports import _pdf_font
    from reportlab.lib.utils import simpleSplit
    font = _pdf_font()
    output = BytesIO()
    pdf = Canvas(output, pagesize=A4, pageCompression=1, invariant=1)
    pdf.setTitle("Ersättning för egna utlägg")
    totals = defaultdict(int)
    for row in rows:
        totals[row["employee_id"], row["name"]] += row["cents"]
    y = 0
    for (_, name), amount in totals.items():
        if y < 70:
            if y:
                pdf.showPage()
            pdf.setFont("Helvetica-Bold", 17)
            pdf.drawString(40, 790, "Ersättning för egna utlägg")
            pdf.setFont(font, 11)
            pdf.drawString(40, 765, with_weeks(f"Löneperiod {start} - {end}", start, end))
            pdf.drawString(40, 749, "Godkända privata utlägg, SEK")
            y = 730
        pdf.drawString(40, y, name)
        pdf.drawRightString(552, y, money(amount))
        y -= 22
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(40, y, "Summa att ersätta")
    pdf.drawRightString(552, y, money(sum(totals.values())) + " SEK")
    for row in rows:
        data = db.execute("SELECT image FROM employee_outlays WHERE id=?", (row["id"],)).fetchone()[0]
        for _, preview in receipt_pages(data):
            pdf.showPage()
            pdf.setFont(font, 14)
            pdf.drawString(36, 795, f"Utlägg #{row['id']}  |  {row['name']}")
            pdf.setFont(font, 11)
            receipt_date = (f"Inköpsdatum {row['purchase_date']}" if row["purchase_date"]
                            else f"Inskickat {row['submitted_on']}")
            pdf.drawString(36, 772, f"{receipt_date}   |   {money(row['cents'])} SEK")
            y = 752
            for line in simpleSplit(row["description"], font, 11, 520):
                pdf.drawString(36, y, line)
                y -= 14
            pdf.drawImage(ImageReader(BytesIO(preview)), 36, 36, 523, y - 42,
                          preserveAspectRatio=True, anchor="n")
    pdf.save()
    return output.getvalue()


def register_receipts(app, connect, resolve_employee, desktop_admin):
    bp = Blueprint("outlays", __name__)

    @bp.before_request
    def authorize():
        if request.endpoint == "outlays.report" and desktop_admin():
            return
        if not session.get("user_id"):
            return redirect("/?open=receipts") if request.endpoint == "outlays.page" else abort(403)
        if request.method == "POST":
            token = session.get("outlay_token", "")
            if not token or not hmac.compare_digest(token.encode(), request.form.get("token", "").encode()):
                abort(403)

    @bp.after_request
    def private(response):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def owner(db):
        if session.get("role") != "admin":
            try:
                resolve_employee(db.cursor())
            except (ValueError, PermissionError):
                abort(403)
        return session.get("employee_id")

    @bp.get("/employee-receipts")
    def page():
        admin = session.get("role") == "admin"
        month = request.args.get("month", datetime.now(ZoneInfo("Europe/Stockholm")).strftime("%Y-%m"))
        first = valid_date(month + "-01")
        last = first.replace(day=monthrange(first.year, first.month)[1])
        with closing(connect()) as db:
            employee = owner(db)
            rows = db.execute("""SELECT r.id,e.name,r.purchase_date,r.submitted_on,r.payroll_date,r.description,
                       r.cents,r.status,EXISTS(SELECT 1 FROM employee_outlays other WHERE other.id<>r.id
                         AND other.employee_id=r.employee_id
                         AND COALESCE(NULLIF(other.purchase_date,''),other.submitted_on)
                             =COALESCE(NULLIF(r.purchase_date,''),r.submitted_on)
                         AND other.cents=r.cents AND other.status<>'rejected') AS possible_duplicate
                       FROM employee_outlays r JOIN meta_employees e ON e.id=r.employee_id
                       WHERE (? OR r.employee_id=?) AND (r.status='pending' OR substr(r.payroll_date,1,7)=?)
                       ORDER BY (r.status='pending') DESC,COALESCE(NULLIF(r.purchase_date,''),r.submitted_on) DESC,r.id DESC""",
                              (admin, employee, month)).fetchall()
        return render_template("employee_receipts.html", rows=rows, admin=admin, employee=employee,
                               month=month, money=money, statuses=STATUS,
                               start=first.isoformat(), end=last.isoformat(),
                               has_approved=any(row["status"] == "approved" for row in rows),
                               token=session.setdefault("outlay_token", secrets.token_hex(24)))

    @bp.post("/employee-receipts")
    def submit():
        with closing(connect()) as db, db:
            employee = owner(db)
            if not employee:
                abort(403)
            submitted = datetime.now(ZoneInfo("Europe/Stockholm")).date()
            purchased = valid_date(request.form["date"]) if request.form.get("date") else None
            period_day = (purchased or submitted).isoformat()
            amount = request.form.get("amount", "").strip().replace(",", ".")
            description = request.form.get("description", "").strip()
            if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", amount) or Decimal(amount) <= 0:
                abort(400, "Укажите сумму покупки в SEK.")
            if len(description) > 160 or (purchased and purchased > submitted):
                abort(400, "Проверьте дату и описание покупки.")
            file = request.files.get("image")
            if not file:
                abort(400, "Приложите фотографию чека.")
            data = file.stream.read(LIMIT + 1)
            if len(data) > LIMIT:
                abort(413, "Фотография должна быть не больше 12 МБ.")
            try:
                for mime, _ in receipt_pages(data):
                    pass  # Validate every page before storing the original.
            except (OSError, ValueError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError):
                abort(400, "Выберите фотографию JPEG, PNG, WebP или открытый PDF до 5 страниц.")
            result = db.execute("""INSERT INTO employee_outlays
                (employee_id,purchase_date,submitted_on,payroll_date,description,cents,digest,image,mime)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(digest) DO NOTHING""",
                (employee, purchased.isoformat() if purchased else "", submitted.isoformat(), period_day,
                 description, int(Decimal(amount)*100),
                 hashlib.sha256(data).hexdigest(), data, mime))
            flash("Чек отправлен на проверку." if result.rowcount else "Такая фотография уже зарегистрирована.")
        return redirect(url_for("outlays.page", month=period_day[:7]), 303)

    @bp.get("/employee-receipts/<int:key>/image")
    def original(key):
        with closing(connect()) as db:
            row = db.execute("""SELECT image,mime FROM employee_outlays WHERE id=?
                             AND (? OR employee_id=?)""", (key, session.get("role") == "admin", owner(db))).fetchone()
        if not row:
            abort(404)
        response = Response(row["image"], mimetype=row["mime"])
        if row["mime"] == "application/pdf":
            response.headers["Content-Disposition"] = f'attachment; filename="kvitto-{key}.pdf"'
        return response

    @bp.post("/employee-receipts/<int:key>/review")
    def review(key):
        if session.get("role") != "admin":
            abort(403)
        action = request.form.get("action")
        month = request.form.get("month", "")
        valid_date(month + "-01")
        with closing(connect()) as db, db:
            if action in ("approved", "rejected"):
                result = db.execute("""UPDATE employee_outlays SET status=?,reviewed_by=?,reviewed_at=CURRENT_TIMESTAMP,
                    payroll_date=CASE WHEN substr(COALESCE(NULLIF(purchase_date,''),submitted_on),1,7)=?
                        THEN COALESCE(NULLIF(purchase_date,''),submitted_on) ELSE ? END
                    WHERE id=? AND status='pending'""", (action, session["user_id"], month, month+"-01", key))
            elif action == "paid":
                result = db.execute("""UPDATE employee_outlays SET status='paid',paid_by=?,paid_at=CURRENT_TIMESTAMP
                    WHERE id=? AND status='approved'""", (session["user_id"], key))
            elif action == "pending":
                result = db.execute("""UPDATE employee_outlays SET status='pending',reviewed_by=NULL,reviewed_at=NULL
                    WHERE id=? AND status IN ('approved','rejected')""", (key,))
            else:
                abort(400)
            if not result.rowcount:
                abort(409, "Чек уже изменён. Обновите список.")
        return redirect(url_for("outlays.page", month=month), 303)

    @bp.get("/api/employee-outlays/report")
    def report():
        if session.get("role") != "admin" and not desktop_admin():
            abort(403)
        start, end = (valid_date(request.args.get(key)) for key in ("start", "end"))
        if end < start:
            abort(400)
        name = request.args.get("employee", "")
        with closing(connect()) as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT r.id,r.employee_id,e.name,r.purchase_date,r.submitted_on,r.description,r.cents
                FROM employee_outlays r JOIN meta_employees e ON e.id=r.employee_id
                WHERE r.status='approved' AND r.payroll_date BETWEEN ? AND ? AND (?='' OR e.name=?)
                ORDER BY e.name,r.employee_id,r.purchase_date,r.id""", (start.isoformat(), end.isoformat(), name, name)).fetchall()
            if not rows:
                return Response(status=204)
            return Response(appendix(db, rows, start, end), mimetype="application/pdf")

    app.register_blueprint(bp)
