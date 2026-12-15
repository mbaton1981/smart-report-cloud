import sys
import os
import shutil
import traceback
import sqlite3
import math
import requests
import json
import logging
import time
import uuid
import tempfile
import mimetypes
import hashlib
from PyQt6 import sip
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from xml.sax.saxutils import escape
from datetime import date, datetime, timedelta, timezone

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QComboBox, QPushButton, QTableWidget,
    QTableWidgetItem, QHeaderView, QMessageBox, QTabWidget,
    QFrame, QFormLayout, QCheckBox, QFileDialog, QInputDialog,
    QDialog, QDialogButtonBox, QDoubleSpinBox, QScrollArea, QSizePolicy, QProgressDialog,
    QTextEdit, QSplitter, QGraphicsView, QGraphicsScene, QAbstractItemView,
    QListWidget, QListWidgetItem,
    QGridLayout, QMenu, QToolButton
)
from PyQt6.QtCore import (
    Qt, QDate, QTimer, QThread, pyqtSignal, QEvent, QObject, QRunnable, QThreadPool,
    QItemSelectionModel, QSignalBlocker, QEventLoop, QLocale,
)
from PyQt6.QtGui import QIcon, QColor, QDesktopServices, QFont, QImage, QPixmap
from PyQt6.QtCore import QUrl

# Импорты для генерации PDF
from reportlab.lib.pagesizes import A4, landscape
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, LongTable, KeepTogether
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from report_brand import report_heading
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from customer_report import WORK_TYPES, format_quantity, money, positive_rate, prepare_customer_costs, write_customer_pdf
from object_package_report import (
    _recover_report_share_tax, collect_object_expenses, expense_document_key,
    write_object_report_package,
)
import customer_intervals
from customer_intervals_desktop import CustomerIntervalsMixin, cache_terms
from customer_supplements_ui import calculate_supplements
from customer_pricing import NEW_SHIFT_PRICE_SOURCE, new_shift_pricing, apply_catalog_price, catalog_price_preview, checked_rate, ensure_pricing_schema, fill_missing_prices, require_final_prices, row_prices, store_pricing, reopen_invoiced_shifts
from fixed_pricing import fixed_quote, report_agreements, signature
import payroll_history
from payroll_management import project_hour_breakdown, swedish_public_holidays, swedish_workday_norm
from service_categories import (
    ABSENCE_TYPES, SERVICE_OBJECTS as SPECIAL_OBJECTS, SERVICE_TYPE_MARKINGS,
    UNPAID_LEAVE as RECORD_TYPE_UNPAID_LEAVE, UNPAID_LEAVE_NAME, UNPAID_LEAVE_LABEL_RU,
)
import payroll_ui
import payroll_carry
from payroll_preview import open_saved_pdf
from report_originals import ReportOriginalCache, download_originals
import employee_cards
import desktop_theme
import input_safety
from date_widgets import CalendarDateEdit
from ob_calculator import (
    calculate_work_interval,
    describe_category_time_ranges,
    round_time_to_half_hour,
)
from invoice_currency import apply_invoice_currency, cached_invoices, currency_label, review_currency
from expense_documents import (
    apply_expense_documents_migration, build_project_order_allocations, decimal_text, document_storage_root,
    extract_local_document, find_document_duplicates, get_object_expense_summary, is_service_category,
    match_objects, normalize_object_marking, object_marker_evidence, object_marking_matches,
    pages_with_insufficient_text,
    parse_decimal, parse_document_text, parse_project_order_allocations,
    safe_folder_name, sha256_file,
    store_original_file,
    validate_allocations,
)
from expense_documents import (
    non_invoice_document_type, parse_invoice_pages, parse_invoice_money, net_invoice_issues,
    invoice_context, due_date_issues, due_date_edit,
)
from expense_categories import (
    CATEGORY_MATERIALS, CATEGORY_OTHER, CATEGORY_SUBCONTRACTOR_MIXED,
    CATEGORY_SUBCONTRACTOR_WORK, CATEGORY_UNCLASSIFIED, EXPENSE_CATEGORIES,
    confirmed_expense_category, suggest_expense_category,
)
from desktop_ui import ReportTable as QTableWidget
import desktop_ui
from object_picker import ObjectPickerComboBox

import desktop_auth
import bcm_expenses
from company_debts import document_text as debt_pdf_text, ledger as debt_ledger

EXPENSE_REGISTER_ROW_COLORS = {
    "unassigned": "#4a3b24",
    "distributed": "#26394b",
    "accounted": "#1c4532",
    "neutral": "#30343b",
}
EXPENSE_REGISTER_TRANSFER_ERROR_COLOR = "#632c2c"

try:
    desktop_auth.use_data_dir_as_working_directory()
except desktop_auth.AuthError as error:
    if not getattr(sys, "frozen", False):
        raise
    application = QApplication.instance() or QApplication(sys.argv)
    QMessageBox.critical(None, "SmartReport — рабочий профиль", str(error))
    sys.exit(1)

# Локальная база данных SQLite и папки
DB_FILE = os.environ.get("SMARTREPORT_DB_FILE", "smart_report.db")
BACKUP_DIR = "backups"
REPORTS_DIR = "reports"
SALARIES_DIR = "salaries"

# 🌐 Адрес облачного сервера на Render и ваш секретный ключ синхронизации
CLOUD_URL = desktop_auth.server_url()
ISOLATED_CANDIDATE = desktop_auth.isolated_candidate_mode()
ASSISTANT_CANDIDATE = os.environ.get("SMARTREPORT_ASSISTANT_CANDIDATE") == "1"
SYNC_API_KEY = os.environ.get("SYNC_API_KEY", "")  # только для тестов; в установщике ключа нет


def sync_headers(extra=None):
    headers = dict(extra or {})
    from sync_dataset import HEADER, file_dataset
    dataset = file_dataset(DB_FILE)
    if dataset:
        headers[HEADER] = dataset
    if SYNC_API_KEY:
        headers["X-Sync-Key"] = SYNC_API_KEY
    elif desktop_auth.current_token():
        headers["Authorization"] = f"Bearer {desktop_auth.current_token()}"
    return headers


def has_sync_credentials():
    return not ISOLATED_CANDIDATE and bool(SYNC_API_KEY or desktop_auth.current_token())


def raise_for_sync_response(response):
    if response.ok:
        return
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, str) and error.strip():
        raise RuntimeError(
            f"Сервер отклонил синхронизацию (HTTP {response.status_code}): {error.strip()}"
        )
    response.raise_for_status()


def ensure_sync_dataset(session=None):
    from sync_dataset import file_dataset, require_response_dataset
    dataset = file_dataset(DB_FILE)
    if dataset:
        get = session.get if session is not None else requests.get
        response = get(
            f"{CLOUD_URL.rstrip('/')}/sync/capabilities", headers=sync_headers(), timeout=4
        )
        require_response_dataset(response, dataset)
        raise_for_sync_response(response)
        return response
    return None


def request_expense_api(method, path, **kwargs):
    if not has_sync_credentials():
        raise RuntimeError("Не задан ключ доступа к общему реестру документов: выполните вход.")
    headers = sync_headers(kwargs.pop("headers", {}))
    ensure_sync_dataset()
    response = requests.request(
        method, f"{CLOUD_URL.rstrip('/')}{path}", headers=headers, timeout=kwargs.pop("timeout", 20), **kwargs
    )
    from sync_dataset import file_dataset, require_response_dataset
    require_response_dataset(response, file_dataset(DB_FILE))
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not response.ok:
        raise RuntimeError(payload.get("error") or f"Сервер вернул HTTP {response.status_code}.")
    return payload


def fetch_management_analytics(parameters):
    settings = payroll_ui.read_auto_settings(sys.modules[__name__])
    if settings["schedules"]:
        return request_expense_api("POST", "/api/admin/analytics", params=parameters,
                                   json={"schedule_settings": settings})
    return request_expense_api("GET", "/api/admin/analytics", params=parameters)


EXPENSE_DOCUMENT_PAGE_SIZE = 1000


def fetch_all_expense_documents(date_from=None, date_to=None, *, object_id=None):
    """Fetch every expense page or fail rather than treating a truncated page as complete."""
    params = {"limit": EXPENSE_DOCUMENT_PAGE_SIZE, "offset": 0}
    if object_id is not None:
        params["object_id"] = object_id
    if date_from:
        params["date_from"] = date_from
    if date_to:
        params["date_to"] = date_to
    documents = []
    document_ids = set()
    expected_total = None
    offset = 0
    while True:
        params["offset"] = offset
        result = request_expense_api("GET", "/api/expense-documents", params=params)
        page = result.get("documents")
        if not isinstance(page, list) or len(page) > EXPENSE_DOCUMENT_PAGE_SIZE:
            raise RuntimeError("Сервер вернул некорректную страницу реестра расходов.")

        if "total" not in result or "has_more" not in result or "offset" not in result:
            if offset or len(page) >= EXPENSE_DOCUMENT_PAGE_SIZE:
                raise RuntimeError(
                    "Сервер не подтвердил полноту выборки расходов; пакет не сформирован."
                )
            documents.extend(page)
            break

        try:
            total = int(result["total"])
            response_offset = int(result["offset"])
        except (TypeError, ValueError) as error:
            raise RuntimeError("Сервер вернул некорректные сведения о страницах реестра.") from error
        if total < 0 or response_offset != offset:
            raise RuntimeError("Сервер вернул несогласованные сведения о страницах реестра.")
        if expected_total is None:
            expected_total = total
        elif total != expected_total:
            raise RuntimeError(
                "Реестр расходов изменился во время чтения; повторите формирование отчёта."
            )
        for document in page:
            identity = str(document.get("client_id") or document.get("id") or "")
            if not identity or identity in document_ids:
                raise RuntimeError("В страницах реестра есть запись без устойчивого ID или дубликат.")
            document_ids.add(identity)
        documents.extend(page)
        has_more = bool(result["has_more"])
        if has_more != (offset + len(page) < total):
            raise RuntimeError("Сервер вернул неполную или несогласованную страницу расходов.")
        if not has_more:
            if len(documents) != total:
                raise RuntimeError("Получена неполная выборка реестра расходов.")
            break
        if not page:
            raise RuntimeError("Сервер сообщил о следующей странице без записей.")
        offset += len(page)
    return documents


RECORD_TYPE_WORK = "work"
RECORD_TYPE_ATF = "atf"
RECORD_TYPE_SICK = "sick"
RECORD_TYPE_VACATION = "vacation"
RECORD_TYPE_HOLIDAY = "holiday"
RECORD_TYPE_OB = "ob"
RECORD_TYPE_REVIEW = "review"
RECORD_TYPE_LABELS = {
    RECORD_TYPE_WORK: "Обычная работа",
    RECORD_TYPE_OB: "OB / Сверхурочные",
    RECORD_TYPE_ATF: "АТФ",
    RECORD_TYPE_SICK: "Больничный",
    RECORD_TYPE_VACATION: "Отпуск / Semestertimmar",
    RECORD_TYPE_HOLIDAY: "Красные дни / Röda dagar",
    RECORD_TYPE_UNPAID_LEAVE: f"{UNPAID_LEAVE_LABEL_RU} / {UNPAID_LEAVE_NAME}",
    RECORD_TYPE_REVIEW: "Требует проверки",
}

def record_type_short_label(record_type):
    mapping = {
        RECORD_TYPE_WORK: "Работа",
        RECORD_TYPE_OB: "OB",
        RECORD_TYPE_ATF: "АТФ",
        RECORD_TYPE_SICK: "Больничный",
        RECORD_TYPE_VACATION: "Отпуск",
        RECORD_TYPE_HOLIDAY: "Красные дни",
        RECORD_TYPE_UNPAID_LEAVE: UNPAID_LEAVE_LABEL_RU,
        RECORD_TYPE_REVIEW: "Проверка",
    }
    return mapping.get(record_type, "Работа")

def format_ob_detail(start_time, end_time, total_hours, segments=None):
    if segments and (not start_time or not end_time):
        start_time = segments[0].get("start_time")
        end_time = segments[-1].get("end_time")
    if not start_time or not end_time:
        return ""
    cat_short = {
        "weekday_day": "День",
        "weekday_early_evening": "OB1",
        "weekday_late_evening_night": "OB2",
        "saturday": "Сб",
        "sunday": "Вс",
        "weekday_early_morning_unpaid_pending_confirmation": "Утро",
    }
    interval_str = f"{start_time}–{end_time} ({float(total_hours):g} ч)"
    if not segments:
        return interval_str
    parts = []
    for s in segments:
        short_cat = cat_short.get(s.get("category"), s.get("category", "OB"))
        hrs = float(s.get("hours", 0.0))
        parts.append(f"{hrs:g} ч {short_cat}")
    breakdown_str = " / ".join(parts)
    return f"{interval_str}: {breakdown_str}" if breakdown_str else interval_str
SERVICE_TYPE_DESCRIPTIONS = {
    RECORD_TYPE_ATF: (
        "АТФ: часы выделяются отдельно от обычной работы и клиентского счёта. "
        "В сохранённой зарплатной истории участвуют в расчёте ATF/KLS по действующим параметрам."
    ),
    RECORD_TYPE_SICK: (
        "Больничный: часы выделяются отдельно от обычной работы и клиентского счёта. "
        "В сохранённой зарплатной истории участвуют в расчёте sick pay по действующим параметрам."
    ),
    RECORD_TYPE_VACATION: (
        "Отпуск: часы выделяются отдельно от обычной работы и клиентского счёта. "
        "Зарплатная история применяет действующую отпускную надбавку к обычной оплате."
    ),
    RECORD_TYPE_HOLIDAY: (
        "Красные дни: часы выделяются отдельно от обычной работы и клиентского счёта. "
        "В текущей зарплатной истории они отображаются отдельно и не получают отдельную оплату."
    ),
    RECORD_TYPE_UNPAID_LEAVE: (
        "Отпуск за свой счёт · P1003. Часы отсутствия видны бухгалтеру отдельно. "
        "Оплата по этой записи — 0 SEK."
    ),
}


def matches_special_object(object_name, marking, reference):
    expected_name, expected_marking = reference
    return marking == expected_marking and (
        expected_name is None or object_name == expected_name
    )


def legacy_service_type(object_name, marking):
    for service_type, reference in SPECIAL_OBJECTS.items():
        if matches_special_object(object_name, marking, reference):
            return service_type
    return None


def ensure_local_service_category_schema(cursor):
    cursor.execute("CREATE TABLE IF NOT EXISTS service_category_aliases ("
                   "sync_id TEXT NOT NULL, company TEXT NOT NULL, name TEXT NOT NULL, "
                   "PRIMARY KEY (sync_id, company, name))")
    cursor.execute("PRAGMA table_info(objects)")
    columns = {row["name"] for row in cursor.fetchall()}
    for column_name, definition in (
        ("service_type", "TEXT"),
        ("service_builtin", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column_name not in columns:
            cursor.execute(f"ALTER TABLE objects ADD COLUMN {column_name} {definition}")
    for service_type, (expected_name, marking) in SPECIAL_OBJECTS.items():
        if service_type == RECORD_TYPE_UNPAID_LEAVE:
            continue
        if expected_name is None:
            cursor.execute(
                "UPDATE objects SET service_type = ?, service_builtin = 1 "
                "WHERE service_type IS NULL AND COALESCE(markning, '') = ?",
                (service_type, marking),
            )
        else:
            cursor.execute(
                "UPDATE objects SET service_type = ?, service_builtin = 1 "
                "WHERE service_type IS NULL AND name = ? AND COALESCE(markning, '') = ?",
                (service_type, expected_name, marking),
            )


def get_db_connection():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_local_object_sync_schema(conn):
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(objects)")
    columns = {row["name"] for row in cursor.fetchall()}
    for column_name, definition in (
        ("sync_id", "TEXT"),
        ("server_id", "INTEGER"),
        ("is_active", "INTEGER NOT NULL DEFAULT 1"),
        ("sync_version", "INTEGER NOT NULL DEFAULT 0"),
        ("service_type", "TEXT"),
        ("service_builtin", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column_name not in columns:
            cursor.execute(f"ALTER TABLE objects ADD COLUMN {column_name} {definition}")
    ensure_local_service_category_schema(cursor)
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_objects_sync_id ON objects(sync_id) WHERE sync_id IS NOT NULL")

    cursor.execute("PRAGMA index_list(objects)")
    indexes = cursor.fetchall()
    unique_name_only = False
    index_sql = []
    for index in indexes:
        index_name = str(index["name"])
        escaped_name = index_name.replace('"', '""')
        cursor.execute(f'PRAGMA index_info("{escaped_name}")')
        indexed_columns = tuple(row["name"] for row in cursor.fetchall())
        if index["unique"] and indexed_columns == ("name",):
            unique_name_only = True
            continue
        definition = cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (index_name,)
        ).fetchone()
        if definition and definition[0]:
            index_sql.append(str(definition[0]))

    if not unique_name_only:
        conn.commit()
        return

    triggers = [row[0] for row in cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'objects' AND sql IS NOT NULL"
    ).fetchall()]
    conn.commit()
    foreign_keys_enabled = bool(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE objects_sync_migration (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                markning TEXT,
                company TEXT,
                rate REAL DEFAULT 0.0,
                transport_rate REAL DEFAULT 0.0,
                sync_id TEXT UNIQUE,
                server_id INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                sync_version INTEGER NOT NULL DEFAULT 0,
                service_type TEXT,
                service_builtin INTEGER NOT NULL DEFAULT 0,
                UNIQUE(name, company)
            )
        """)
        conn.execute("""
            INSERT INTO objects_sync_migration (
                id, name, markning, company, rate, transport_rate, sync_id, server_id,
                is_active, sync_version, service_type, service_builtin
            )
            SELECT id, name, markning, company, rate, transport_rate, sync_id, server_id,
                   is_active, sync_version, service_type, service_builtin
            FROM objects
        """)
        conn.execute("DROP TABLE objects")
        conn.execute("ALTER TABLE objects_sync_migration RENAME TO objects")
        for statement in index_sql:
            conn.execute(statement)
        for statement in triggers:
            conn.execute(statement)
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError("Object identity migration would break existing foreign-key links.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if foreign_keys_enabled:
            conn.execute("PRAGMA foreign_keys = ON")

def init_db_once():
    is_new_db = not os.path.exists(DB_FILE)
    
    for d in [REPORTS_DIR, SALARIES_DIR, BACKUP_DIR]:
        if not os.path.exists(d):
            os.makedirs(d)

    conn = get_db_connection()
    cursor = conn.cursor()
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS objects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            markning TEXT,
            company TEXT,
            rate REAL DEFAULT 0.0,
            transport_rate REAL DEFAULT 0.0,
            sync_id TEXT UNIQUE,
            server_id INTEGER,
            is_active INTEGER NOT NULL DEFAULT 1,
            sync_version INTEGER NOT NULL DEFAULT 0,
            service_type TEXT,
            service_builtin INTEGER NOT NULL DEFAULT 0,
            UNIQUE(name, company)
        )
    ''')
    
    cursor.execute("PRAGMA table_info(objects)")
    obj_columns = [col[1] for col in cursor.fetchall()]
    if 'rate' not in obj_columns:
        cursor.execute("ALTER TABLE objects ADD COLUMN rate REAL DEFAULT 0.0")
    if 'transport_rate' not in obj_columns:
        cursor.execute("ALTER TABLE objects ADD COLUMN transport_rate REAL DEFAULT 0.0")
    ensure_local_object_sync_schema(conn)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS object_sync_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation_id TEXT NOT NULL UNIQUE,
            object_id INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
            sync_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_object_sync_outbox_pending ON object_sync_outbox(id)")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS employees (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            salary_rate REAL DEFAULT 0.0,
            is_active INTEGER NOT NULL DEFAULT 1
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS employee_sync_outbox (
            operation_id TEXT PRIMARY KEY,
            employee_name TEXT NOT NULL,
            employee_key TEXT,
            revision INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    ''')
    employee_cards.ensure_schema(cursor, "employees")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_employee_sync_outbox_name ON employee_sync_outbox(employee_name)")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS employee_sync_state (
            employee_key TEXT PRIMARY KEY,
            employee_name TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('deleted', 'active')),
            sync_version INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS employee_restore_outbox (
            operation_id TEXT PRIMARY KEY,
            employee_key TEXT NOT NULL,
            employee_name TEXT NOT NULL,
            salary_rate REAL,
            revision INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_employee_restore_outbox_order ON employee_restore_outbox(created_at, operation_id)")
    for table_name, columns_to_add in (
        ("employee_sync_outbox", (("employee_key", "TEXT"), ("revision", "INTEGER NOT NULL DEFAULT 0"))),
        ("employee_sync_state", (("sync_version", "INTEGER NOT NULL DEFAULT 0"),)),
        ("employee_restore_outbox", (("salary_rate", "REAL"), ("revision", "INTEGER NOT NULL DEFAULT 0"))),
    ):
        cursor.execute(f"PRAGMA table_info({table_name})")
        existing_columns = {column[1] for column in cursor.fetchall()}
        for column_name, column_definition in columns_to_add:
            if column_name not in existing_columns:
                cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition}")
    cursor.execute("SELECT operation_id, employee_name FROM employee_sync_outbox WHERE employee_key IS NULL")
    for pending_delete in cursor.fetchall():
        employee_key = employee_sync_key(pending_delete["employee_name"])
        updated_at = datetime.now(timezone.utc).isoformat()
        cursor.execute(
            "UPDATE employee_sync_outbox SET employee_key = ?, revision = MAX(revision, 1) WHERE operation_id = ?",
            (employee_key, pending_delete["operation_id"]),
        )
        cursor.execute("""
            INSERT OR IGNORE INTO employee_sync_state (employee_key, employee_name, state, sync_version, updated_at)
            VALUES (?, ?, 'deleted', 1, ?)
        """, (
            employee_key, pending_delete["employee_name"], updated_at,
        ))
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS object_sync_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation_id TEXT NOT NULL UNIQUE,
            object_id INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
            sync_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_object_sync_outbox_order ON object_sync_outbox(id)")

    cursor.execute("PRAGMA table_info(employees)")
    emp_columns = [col[1] for col in cursor.fetchall()]
    if 'is_active' not in emp_columns:
        cursor.execute("ALTER TABLE employees ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS companies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            employee TEXT NOT NULL,
            company TEXT NOT NULL,
            object_name TEXT NOT NULL,
            hours REAL NOT NULL,
            rate REAL NOT NULL,
            transport REAL DEFAULT 0.0,
            comment TEXT,
            invoiced INTEGER DEFAULT 0,
            hours_confirmed INTEGER NOT NULL DEFAULT 0
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS balance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            employee TEXT NOT NULL,
            description TEXT NOT NULL,
            change_amount REAL NOT NULL
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS company_expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            category TEXT NOT NULL,
            description TEXT,
            amount REAL NOT NULL
        )
    ''')

    ensure_pricing_schema(cursor, "shifts")
    payroll_history.ensure_schema(cursor)
    cursor.execute("PRAGMA table_info(shifts)")
    columns = [col[1] for col in cursor.fetchall()]
    if 'invoiced' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN invoiced INTEGER DEFAULT 0")
    if 'hours_confirmed' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN hours_confirmed INTEGER NOT NULL DEFAULT 0")
    if 'sync_id' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN sync_id TEXT")
    if 'sync_version' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN sync_version INTEGER NOT NULL DEFAULT 0")
    entry_type_added = 'entry_type' not in columns
    if entry_type_added:
        cursor.execute("ALTER TABLE shifts ADD COLUMN entry_type TEXT NOT NULL DEFAULT 'work'")
        named_special_objects = {
            record_type: reference for record_type, reference in SPECIAL_OBJECTS.items()
            if reference[0] is not None
        }
        cursor.execute(
            f"SELECT id, company, object_name FROM shifts WHERE object_name IN "
            f"({','.join('?' for _ in named_special_objects)})",
            tuple(reference[0] for reference in named_special_objects.values()),
        )
        for old_shift in cursor.fetchall():
            matching_types = []
            for record_type, (object_name, marking) in named_special_objects.items():
                if old_shift['object_name'] != object_name:
                    continue
                cursor.execute(
                    "SELECT id FROM objects WHERE company = ? AND name = ? AND COALESCE(markning, '') = ?",
                    (old_shift['company'], object_name, marking)
                )
                if len(cursor.fetchall()) == 1:
                    matching_types.append(record_type)
            migrated_type = matching_types[0] if len(matching_types) == 1 else RECORD_TYPE_REVIEW
            cursor.execute("UPDATE shifts SET entry_type = ? WHERE id = ?", (migrated_type, old_shift['id']))
    cursor.execute("PRAGMA table_info(shifts)")
    columns = {col[1] for col in cursor.fetchall()}
    if 'work_rate_cache' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN work_rate_cache REAL NOT NULL DEFAULT 0.0")
    if 'work_transport_cache' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN work_transport_cache REAL NOT NULL DEFAULT 0.0")
    if 'start_time' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN start_time TEXT")
    if 'end_time' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN end_time TEXT")
    if 'ob_base_rate' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN ob_base_rate REAL")
    cursor.execute("UPDATE shifts SET work_rate_cache = COALESCE(rate, 0.0), work_transport_cache = COALESCE(transport, 0.0) WHERE entry_type = 'work'")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS ob_segments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shift_id TEXT NOT NULL,
            segment_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            hours REAL NOT NULL,
            category TEXT NOT NULL,
            premium_percent REAL NOT NULL,
            multiplier REAL NOT NULL,
            base_rate REAL NOT NULL,
            calculated_rate REAL NOT NULL,
            amount REAL NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (shift_id, segment_date, start_time, end_time, category)
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ob_segments_shift_id ON ob_segments(shift_id, segment_date)")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS shift_sync_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation_id TEXT NOT NULL UNIQUE,
            sync_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            base_version INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_shift_sync_outbox_pending ON shift_sync_outbox(state, sync_id, id)")
    cursor.execute("UPDATE shift_sync_outbox SET state = 'blocked' WHERE state = 'pending' AND sync_id IN (SELECT sync_id FROM shifts WHERE entry_type <> ?)", (RECORD_TYPE_WORK,))
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS shift_sync_state (
            name TEXT PRIMARY KEY,
            value INTEGER NOT NULL DEFAULT 0
        )
    ''')
    cursor.execute("INSERT OR IGNORE INTO shift_sync_state (name, value) VALUES ('cursor', 0)")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS expense_document_outbox (
            client_id TEXT PRIMARY KEY,
            operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
            server_document_id INTEGER,
            server_version INTEGER,
            revision INTEGER NOT NULL DEFAULT 1,
            payload_json TEXT NOT NULL,
            attachment_paths_json TEXT NOT NULL DEFAULT '[]',
            state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'conflict')),
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    ''')
    cursor.execute("PRAGMA table_info(expense_document_outbox)")
    expense_outbox_columns = {column[1] for column in cursor.fetchall()}
    if "server_version" not in expense_outbox_columns:
        cursor.execute("ALTER TABLE expense_document_outbox ADD COLUMN server_version INTEGER")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_expense_document_outbox_pending "
        "ON expense_document_outbox(state, updated_at, client_id)"
    )

    cursor.execute("SELECT id, date, employee, company, object_name, hours, rate, transport, comment, "
                   "invoiced, hours_confirmed, sync_id, entry_type FROM shifts")
    existing_shifts = cursor.fetchall()
    for shift in existing_shifts:
        sync_id = shift['sync_id'] or str(uuid.uuid4())
        if not shift['sync_id']:
            cursor.execute("UPDATE shifts SET sync_id = ? WHERE id = ?", (sync_id, shift['id']))
            payload = {
                "date": shift['date'], "employee": shift['employee'], "company": shift['company'],
                "object_name": shift['object_name'], "hours": shift['hours'], "rate": shift['rate'],
                "transport": shift['transport'] or 0.0, "comment": shift['comment'] or "",
                "record_type": shift['entry_type'],
                "invoiced": shift['invoiced'] or 0,
                "hours_confirmed": shift['hours_confirmed'] or 0
            }
            cursor.execute('''
                INSERT OR IGNORE INTO shift_sync_outbox
                    (operation_id, sync_id, operation, base_version, payload_json, created_at)
                VALUES (?, ?, 'upsert', 0, ?, ?)
            ''', (str(uuid.uuid4()), sync_id, json.dumps(payload), datetime.utcnow().isoformat()))
    cursor.execute("UPDATE shift_sync_outbox SET state = 'blocked' WHERE state = 'pending' AND sync_id IN (SELECT sync_id FROM shifts WHERE entry_type <> ?)", (RECORD_TYPE_WORK,))
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_shifts_sync_id ON shifts(sync_id) WHERE sync_id IS NOT NULL")

    cursor.execute("SELECT COUNT(*) FROM employees")
    if cursor.fetchone()[0] == 0 and not cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE name='desktop_fresh_profile'"
    ).fetchone():
        cursor.execute("INSERT OR IGNORE INTO employees (name, salary_rate) VALUES (?, ?)", ("Aliaksei Patonich", 0.0))

    if is_new_db:
        initial_data = [
            ("Privat", "Badbacken 2", "p1010", 520.0, 0.0),
            ("Privat", "Koksgaatan 40", "p1011", 520.0, 0.0),
            ("Privat", "Tallvagen 12", "p1001", 520.0, 0.0),
            ("Dvaliks", "Klockargardsstigen 3", "***", 550.0, 0.0),
            ("Privat", "Norra vagen 7", "p1013", 520.0, 0.0),
            ("Privat", "Punchvagen 5", "p1012", 520.0, 0.0),
            ("Privat", "Storholmsvagen 24", "p1014", 520.0, 0.0),
            ("Privat", "Östra vägen 13", "p1017", 520.0, 0.0),
            ("Privat", "Punchvagen 5 Ext", "p1016", 520.0, 0.0),
            ("SBT", "Teknologgatan 7", "p2086", 580.0, 0.0),
            ("SBT", "Bisittargatan 20A", "p2083", 580.0, 0.0),
            ("Dvaliks", "Kronstigen 12", "***", 550.0, 0.0),
            ("Dvaliks", "Gustav 3 boulevard 167", "Gustav 3", 550.0, 0.0),
            ("SBT", "Krogtappan 97", "***", 580.0, 0.0),
            ("Privat", "Badbacken 2 Altan", "p1018", 520.0, 0.0),
            ("Privat", "Punchvagen 5 roof altan", "p1019", 520.0, 0.0),
            ("SBT", "Hamarby Alle 3b", "***", 580.0, 0.0),
            ("Privat", "Norra vagen 18 Niklas", "p1020", 520.0, 0.0),
            ("Privat", "Tallvagen 12 Fasad Mal", "p1021", 520.0, 0.0),
            ("Privat", "Badbacken 5 ext", "p1022", 520.0, 0.0),
            ("Privat", "Östra vägen 7B", "p1023", 520.0, 0.0),
            ("Privat", "Johan Hammarstrom", "p1024", 520.0, 0.0),
            ("Privat", "Norra vagen 26 Katarina", "p1025", 520.0, 0.0),
            ("Privat", "Tallvagen 14 Egil", "p1026", 520.0, 0.0),
            ("SBT", "Kraftriket 21", "p2152", 580.0, 0.0),
            ("SBT", "Teknikringen 35 Hogdel", "p2154", 580.0, 0.0),
            ("Dvaliks", "Drottning vag 123", "***", 550.0, 0.0),
            ("Pareto Properties AB", "Sonnebovagen 16 Sollentuna", "p1027", 600.0, 0.0),
            ("Dvaliks", "Soderproken 16 Lidingo", "p1028", 550.0, 0.0),
            ("SBT", "Alvsjoborgatan 1-3", "p2166", 580.0, 0.0),
            ("Dvaliks", "Nyneshamn", "p1029", 550.0, 0.0),
            ("SBT", "Vikingshillsvägen 15", "***", 580.0, 0.0),
            ("Pareto Properties AB", "Alfred Nobels Alle 109", "p1030", 600.0, 0.0),
            ("Renatur", "Tomteboda glass", "p1031", 550.0, 0.0),
            ("Renatur", "Tomteboda doors", "p1032", 550.0, 0.0),
            ("Privat", "Uddens vag 12 Tomas", "p1033", 520.0, 0.0),
            ("SBT", "Karlsviksgatan 15", "p2128", 580.0, 0.0),
            ("Renatur", "Tomteboda arbetsledning", "***", 550.0, 0.0),
            ("Renatur", "Tomteboda ÄTA", "p1034", 550.0, 0.0),
            ("Privat", "Tallvagen 11 1:116, Lidingö Kejill", "p1035", 520.0, 0.0),
            ("Privat", "Kolarbacken 52 136 48 Handen/Vega Daniel", "p1036", 520.0, 0.0),
            ("Renatur", "Tomteboda ÄTA Hotel", "****", 550.0, 0.0),
            ("Privat", "Tallvagen 11 1:116, Lidingö Kejill ÄTA", "p1037", 520.0, 0.0)
        ]

        unique_companies = sorted(list(set(item[0] for item in initial_data)))
        for comp in unique_companies:
            cursor.execute("INSERT OR IGNORE INTO companies (name) VALUES (?)", (comp,))

        for comp, name, mark, rate, tr in initial_data:
            cursor.execute('''
                INSERT OR IGNORE INTO objects (name, markning, company, rate, transport_rate) VALUES (?, ?, ?, ?, ?)
            ''', (name, mark, comp, rate, tr))

    ensure_object_name_history(cursor)
    conn.commit()
    conn.close()
    apply_expense_documents_migration(
        DB_FILE, Path(DB_FILE).resolve().parent / BACKUP_DIR
    )


def ensure_object_name_history(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS object_name_history (
            sync_id TEXT NOT NULL, company TEXT NOT NULL, name TEXT NOT NULL,
            PRIMARY KEY (sync_id, company, name)
        )
    """)
    cursor.execute("""
        INSERT OR IGNORE INTO object_name_history (sync_id, company, name)
        SELECT sync_id, company, name FROM objects WHERE sync_id IS NOT NULL
    """)


def invoice_object_names(cursor, object_row):
    names = {object_row['name']}
    exists = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='object_name_history'"
    ).fetchone()
    if exists and object_row['sync_id']:
        names.update(row[0] for row in cursor.execute(
            "SELECT name FROM object_name_history WHERE sync_id=? AND company=?",
            (object_row['sync_id'], object_row['company']),
        ))
    placeholders = ','.join('?' for _name in names)
    parameters = (object_row['company'], *sorted(names), object_row['id'])
    collision = cursor.execute(
        f"SELECT id FROM objects WHERE company=? AND name IN ({placeholders}) AND id<>? LIMIT 1",
        parameters,
    ).fetchone()
    if exists and not collision:
        collision = cursor.execute(
            "SELECT other.id FROM object_name_history history JOIN objects other ON other.sync_id=history.sync_id "
            f"WHERE history.company=? AND history.name IN ({placeholders}) AND other.id<>? LIMIT 1",
            parameters,
        ).fetchone()
    if collision:
        raise ValueError("Историческое название связано с несколькими объектами; автоматический отбор заблокирован.")
    return sorted(names)


def enqueue_object_sync_event(cursor, object_id, operation, extra=None):
    row = cursor.execute("SELECT * FROM objects WHERE id = ?", (int(object_id),)).fetchone()
    extra_payload = dict(extra or {})
    sync_id = row["sync_id"] if row is not None else None
    if operation == "link_legacy" and not sync_id:
        sync_id = extra_payload.pop("sync_id", None)
    if row is None or not sync_id:
        raise ValueError("Объект legacy не сопоставлен с серверным ID; синхронизация заблокирована.")
    service_type = row["service_type"] or legacy_service_type(
        row["name"], row["markning"] or ""
    )
    service_builtin = bool(row["service_builtin"]) or (
        row["service_type"] is None and service_type is not None
    )
    if row["service_type"] is None and service_type is not None:
        cursor.execute(
            "UPDATE objects SET service_type = ?, service_builtin = ? WHERE id = ?",
            (service_type, int(service_builtin), int(row["id"])),
        )
        row = cursor.execute("SELECT * FROM objects WHERE id = ?", (int(row["id"]),)).fetchone()
    revision = int(row["sync_version"] or 0) + 1
    event = {
        "operation_id": str(uuid.uuid4()),
        "sync_id": str(sync_id),
        "revision": revision,
        "operation": str(operation),
        "object_id": int(row["id"]),
        "object": {
            "name": str(row["name"]), "company": str(row["company"] or ""),
            "markning": str(row["markning"] or ""),
            "rate": float(row["rate"] or 0.0),
            "transport_rate": float(row["transport_rate"] or 0.0),
            "service_type": service_type,
            "service_builtin": int(service_builtin),
        },
    }
    if service_type:
        event["object"]["service_aliases"] = [
            alias["name"] for alias in cursor.execute(
                "SELECT name FROM service_category_aliases WHERE sync_id = ? AND company = ? ORDER BY name",
                (sync_id, row["company"] or ""),
            ).fetchall()
        ]
    if extra:
        event["object"].update(extra_payload)
    cursor.execute("""
        INSERT INTO object_sync_outbox (
            operation_id, object_id, sync_id, operation, payload_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
    """, (
        event["operation_id"], int(row["id"]), event["sync_id"], event["operation"],
        json.dumps(event, ensure_ascii=False, sort_keys=True), datetime.now(timezone.utc).isoformat(),
    ))
    if operation == "link_legacy":
        cursor.execute(
            "UPDATE objects SET sync_id = ?, sync_version = ? WHERE id = ?",
            (event["sync_id"], revision, int(row["id"])),
        )
    else:
        cursor.execute("UPDATE objects SET sync_version = ? WHERE id = ?", (revision, int(row["id"])))
    return event


def merge_server_object_catalog(cursor, remote_objects):
    if not isinstance(remote_objects, list) or len(remote_objects) > 2000:
        raise ValueError("Серверный справочник объектов имеет неверный формат или размер.")

    stats = {
        "imported": 0, "updated": 0, "linked": 0, "unresolved_legacy": 0,
        "conflicts": 0, "unresolved_reasons": {}, "conflict_reasons": {},
    }

    def record_reason(bucket, reason):
        bucket[reason] = bucket.get(reason, 0) + 1

    def merge_service_aliases(sync_id, company, aliases):
        if not isinstance(aliases, list):
            raise ValueError("Список прежних названий служебной категории имеет неверный формат.")
        for alias in aliases:
            name = str(alias or "").strip()
            if not name or len(name) > 200:
                raise ValueError("Некорректное прежнее название служебной категории.")
            collision = cursor.execute(
                "SELECT id FROM objects WHERE company = ? AND name = ? AND sync_id <> ?",
                (company, name, sync_id),
            ).fetchone()
            alias_collision = cursor.execute(
                "SELECT 1 FROM service_category_aliases WHERE company = ? AND name = ? AND sync_id <> ?",
                (company, name, sync_id),
            ).fetchone()
            if collision or alias_collision:
                raise ValueError("Прежнее название категории уже связано с другой записью.")
            cursor.execute(
                "INSERT OR IGNORE INTO service_category_aliases (sync_id, company, name) VALUES (?, ?, ?)",
                (sync_id, company, name),
            )

    remote_legacy_counts = {}
    for item in remote_objects:
        if not isinstance(item, dict) or str(item.get("sync_id") or "").strip():
            continue
        remote_key = (
            str(item.get("name") or "").strip(),
            " ".join(str(item.get("company") or "").split()),
            str(item.get("markning") or "").strip(),
        )
        remote_legacy_counts[remote_key] = remote_legacy_counts.get(remote_key, 0) + 1

    for remote in remote_objects:
        if not isinstance(remote, dict):
            raise ValueError("Некорректная запись серверного объекта.")
        try:
            server_id = int(remote.get("id"))
            name = str(remote.get("name") or "").strip()
            company = " ".join(str(remote.get("company") or "").split())
            markning = str(remote.get("markning") or "").strip()
            sync_id = str(remote.get("sync_id") or "").strip() or None
            rate = float(remote.get("rate") or 0.0)
            transport_rate = float(remote.get("transport_rate") or 0.0)
            service_type = str(remote.get("service_type") or "").strip() or None
            service_builtin = int(bool(remote.get("service_builtin", 0)))
            service_aliases = remote.get("service_aliases", [])
            active_value = remote.get("is_active", 1)
            if active_value not in (0, 1, False, True):
                raise ValueError()
            is_active = int(active_value)
            server_revision = int(remote.get("sync_version") or 0)
        except (TypeError, ValueError):
            raise ValueError("Некорректные поля серверного объекта.")
        if (server_id <= 0 or not name or len(name) > 200 or not company or len(company) > 150
                or len(markning) > 50 or server_revision < 0):
            raise ValueError("Некорректные поля серверного объекта.")
        if service_type is not None and service_type not in SPECIAL_OBJECTS:
            raise ValueError("Серверный объект содержит неизвестный тип служебной категории.")
        if not 0 <= rate <= 100000 or not 0 <= transport_rate <= 100000 or not math.isfinite(rate) or not math.isfinite(transport_rate):
            raise ValueError("Некорректные ставки серверного объекта.")

        if sync_id:
            local = cursor.execute(
                "SELECT id, name, markning, company, rate, transport_rate, is_active, sync_version, "
                "service_type, service_builtin "
                "FROM objects WHERE sync_id = ?",
                (sync_id,),
            ).fetchone()
            if local:
                if local["company"] != company:
                    stats["conflicts"] += 1
                    record_reason(stats["conflict_reasons"], "sync_id закреплён за другой фирмой")
                    continue
                pending = cursor.execute(
                    "SELECT 1 FROM object_sync_outbox WHERE sync_id = ? LIMIT 1", (sync_id,)
                ).fetchone()
                if pending:
                    continue
                local_revision = int(local["sync_version"] or 0)
                if server_revision < local_revision:
                    stats["conflicts"] += 1
                    record_reason(stats["conflict_reasons"], "серверная revision ниже локальной")
                    continue
                if server_revision == local_revision:
                    local_state = (
                        local["name"], local["markning"] or "", local["company"],
                        float(local["rate"] or 0.0), float(local["transport_rate"] or 0.0),
                        int(bool(local["is_active"])),
                    )
                    remote_state = (name, markning, company, rate, transport_rate, is_active)
                    local_service_upgrade = (
                        local["service_type"] is None and service_type is not None
                        and local_state == remote_state
                    )
                    if local_state != remote_state or (
                        not local_service_upgrade
                        and (local["service_type"] != service_type
                             or int(bool(local["service_builtin"])) != service_builtin)
                    ):
                        stats["conflicts"] += 1
                        record_reason(stats["conflict_reasons"], "одинаковая revision содержит разные данные")
                        continue
                    if local_service_upgrade:
                        cursor.execute(
                            "UPDATE objects SET service_type = ?, service_builtin = ? WHERE id = ?",
                            (service_type, service_builtin, int(local["id"])),
                        )
                    if service_type:
                        merge_service_aliases(sync_id, company, service_aliases)
                    if local_revision == server_revision:
                        cursor.execute(
                            "UPDATE objects SET server_id = ? WHERE id = ? AND sync_id = ? "
                            "AND (server_id IS NULL OR server_id <> ?)",
                            (server_id, int(local["id"]), sync_id, server_id),
                        )
                        continue
                if local['name'] != name:
                    if not service_type:
                        ensure_object_name_history(cursor)
                cursor.execute("""
                    UPDATE objects
                    SET name = ?, markning = ?, rate = ?, transport_rate = ?, is_active = ?,
                        server_id = ?, sync_version = ?, service_type = ?, service_builtin = ?
                    WHERE id = ? AND sync_id = ?
                """, (
                    name, markning, rate, transport_rate, is_active, server_id, server_revision,
                    service_type, service_builtin, int(local["id"]), sync_id,
                ))
                if service_type:
                    merge_service_aliases(sync_id, company, service_aliases)
                stats["updated"] += 1
                continue

        collision = cursor.execute(
            "SELECT id FROM objects WHERE name = ? AND company = ?", (name, company)
        ).fetchone()
        if collision:
            legacy_key = (name, company, markning)
            local_candidates = cursor.execute(
                "SELECT id, sync_id, server_id, sync_version, rate, transport_rate, is_active "
                "FROM objects WHERE name = ? AND company = ? AND COALESCE(markning, '') = ?",
                legacy_key,
            ).fetchall()
            reasons = []
            if sync_id:
                reasons.append("серверная запись уже связана с другим sync_id")
            if len(local_candidates) == 0:
                reasons.append("локальная запись не совпадает по markning")
            elif len(local_candidates) > 1:
                reasons.append("найдено несколько локальных записей с тем же markning")
            if not sync_id and remote_legacy_counts.get(legacy_key) != 1:
                reasons.append("найдено несколько серверных Legacy-кандидатов")
            if len(local_candidates) == 1:
                local = local_candidates[0]
                pending = cursor.execute(
                    "SELECT 1 FROM object_sync_outbox WHERE object_id = ? LIMIT 1",
                    (int(local["id"]),),
                ).fetchone()
                local_rate = float(local["rate"] or 0.0)
                local_transport = float(local["transport_rate"] or 0.0)
                rate_compatible = local_rate == rate or (rate == 0 and local_rate > 0)
                transport_compatible = (
                    local_transport == transport_rate
                    or (transport_rate == 0 and local_transport > 0)
                )
                if local["sync_id"] is not None:
                    reasons.append("локальная запись уже связана с другим sync_id")
                if local["server_id"] is not None:
                    reasons.append("у локальной записи уже задан server_id")
                if pending:
                    reasons.append("для объекта уже есть ожидающее sync-событие")
                if int(local["sync_version"] or 0) != server_revision or server_revision != 0:
                    reasons.append("revision не совпадают или Legacy-связь уже изменялась")
                if int(bool(local["is_active"])) != is_active:
                    reasons.append("локальное и серверное состояние активности различаются")
                if not rate_compatible or not transport_compatible:
                    reasons.append("ненулевые локальные и серверные ставки различаются")
                if not reasons:
                    enqueue_object_sync_event(cursor, int(local["id"]), "link_legacy", {
                        "sync_id": str(uuid.uuid4()),
                        "server_object_id": server_id,
                        "expected_server_name": name,
                        "expected_server_company": company,
                        "expected_server_markning": markning,
                        "expected_server_rate": rate,
                        "expected_server_transport_rate": transport_rate,
                        "expected_server_is_active": is_active,
                        "expected_server_revision": server_revision,
                    })
                    stats["linked"] += 1
                    continue
            stats["unresolved_legacy"] += 1
            for reason in set(reasons or ["нет безопасного точного соответствия"]):
                record_reason(stats["unresolved_reasons"], reason)
            continue

        cursor.execute("INSERT OR IGNORE INTO companies (name) VALUES (?)", (company,))
        cursor.execute("""
            INSERT INTO objects (
                name, markning, company, rate, transport_rate, sync_id, server_id,
                is_active, sync_version, service_type, service_builtin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            name, markning, company, rate, transport_rate, sync_id,
            server_id if sync_id else None, is_active, server_revision if sync_id else 0,
            service_type, service_builtin,
        ))
        if sync_id and service_type:
            merge_service_aliases(sync_id, company, service_aliases)
        stats["imported"] += 1
        if not sync_id:
            reasons = []
            if server_revision != 0:
                reasons.append("Legacy-запись имеет ненулевую revision")
            if remote_legacy_counts.get((name, company, markning)) != 1:
                reasons.append("серверный Legacy-кандидат неоднозначен")
            if not reasons:
                enqueue_object_sync_event(cursor, int(cursor.lastrowid), "link_legacy", {
                    "sync_id": str(uuid.uuid4()),
                    "server_object_id": server_id,
                    "expected_server_name": name,
                    "expected_server_company": company,
                    "expected_server_markning": markning,
                    "expected_server_rate": rate,
                    "expected_server_transport_rate": transport_rate,
                    "expected_server_is_active": is_active,
                    "expected_server_revision": server_revision,
                })
                stats["linked"] += 1
            else:
                stats["unresolved_legacy"] += 1
                for reason in set(reasons):
                    record_reason(stats["unresolved_reasons"], reason)
    return stats


def exact_legacy_object_candidates(objects, company, name, markning):
    return [
        item for item in objects
        if not item.get("sync_id")
        and item.get("company") == company
        and item.get("name") == name
        and str(item.get("markning") or "") == str(markning or "")
    ]


def employee_sync_key(name):
    return " ".join(str(name or "").split()).casefold()


def merge_server_employee_catalog(cursor, remote_employees):
    if not isinstance(remote_employees, list) or len(remote_employees) > 1000:
        raise ValueError("Серверный справочник сотрудников имеет неверный формат или размер.")

    remote_counts = {}
    for item in remote_employees:
        if not isinstance(item, dict):
            raise ValueError("Некорректная запись серверного сотрудника.")
        employee_name = " ".join(str(item.get("name") or "").split())
        employee_key = employee_sync_key(employee_name)
        if employee_key:
            remote_counts[employee_key] = remote_counts.get(employee_key, 0) + 1

    local_by_key = {}
    for row in cursor.execute("SELECT name FROM employees").fetchall():
        local_by_key.setdefault(employee_sync_key(row["name"]), []).append(row["name"])

    stats = {"imported": 0, "unresolved": 0}
    for item in remote_employees:
        employee_name = " ".join(str(item.get("name") or "").split())
        employee_key = employee_sync_key(employee_name)
        try:
            salary_rate = round(float(item.get("salary_rate") or 0.0), 2)
            is_active = int(item.get("is_active", 1))
            server_revision = int(item.get("sync_version") or 0)
        except (TypeError, ValueError):
            raise ValueError("Некорректные поля серверного сотрудника.")
        if (not employee_key or len(employee_name) > 150 or not math.isfinite(salary_rate)
                or not 0 <= salary_rate <= 100000 or is_active not in (0, 1) or server_revision < 0):
            raise ValueError("Некорректные поля серверного сотрудника.")
        if remote_counts[employee_key] > 1:
            stats["unresolved"] += 1
            continue
        local_matches = local_by_key.get(employee_key, [])
        if local_matches:
            if len(local_matches) > 1:
                stats["unresolved"] += 1
            continue

        state = cursor.execute(
            "SELECT state FROM employee_sync_state WHERE employee_key = ?", (employee_key,)
        ).fetchone()
        pending = cursor.execute(
            "SELECT 1 FROM employee_sync_outbox WHERE employee_key = ? "
            "UNION ALL SELECT 1 FROM employee_restore_outbox WHERE employee_key = ? LIMIT 1",
            (employee_key, employee_key),
        ).fetchone()
        if (state and state["state"] == "deleted") or pending:
            continue

        cursor.execute(
            "INSERT INTO employees (name, salary_rate, is_active) VALUES (?, ?, ?)",
            (employee_name, salary_rate, is_active),
        )
        state_value = "active" if is_active else "deleted"
        cursor.execute("""
            INSERT INTO employee_sync_state (
                employee_key, employee_name, state, sync_version, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(employee_key) DO UPDATE SET
                employee_name = excluded.employee_name,
                state = excluded.state,
                sync_version = MAX(employee_sync_state.sync_version, excluded.sync_version),
                updated_at = excluded.updated_at
        """, (
            employee_key, employee_name, state_value, server_revision,
            datetime.now(timezone.utc).isoformat(),
        ))
        local_by_key[employee_key] = [employee_name]
        stats["imported"] += 1
    return stats


def enqueue_employee_sync_event(cursor, employee_name, operation):
    employee_key = employee_sync_key(employee_name)
    if not employee_key or operation not in {"deactivate", "activate"}:
        raise ValueError("Некорректная операция синхронизации сотрудника.")
    state = cursor.execute(
        "SELECT state, sync_version FROM employee_sync_state WHERE employee_key = ?",
        (employee_key,),
    ).fetchone()
    pending_delete = cursor.execute(
        "SELECT MAX(revision) FROM employee_sync_outbox WHERE employee_key = ?",
        (employee_key,),
    ).fetchone()[0]
    pending_restore = cursor.execute(
        "SELECT MAX(revision) FROM employee_restore_outbox WHERE employee_key = ?",
        (employee_key,),
    ).fetchone()[0]
    current_revision = max(
        int(state["sync_version"] or 0) if state else 0,
        int(pending_delete or 0),
        int(pending_restore or 0),
    )
    if operation == "activate" and not (state and state["state"] == "deleted") and pending_delete is None:
        return None
    revision = current_revision + 1
    operation_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    if operation == "deactivate":
        cursor.execute("DELETE FROM employee_restore_outbox WHERE employee_key = ?", (employee_key,))
        cursor.execute("DELETE FROM employee_sync_outbox WHERE employee_key = ?", (employee_key,))
        cursor.execute("""
            INSERT INTO employee_sync_outbox (operation_id, employee_name, employee_key, revision, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (operation_id, employee_name, employee_key, revision, created_at))
        state_value = "deleted"
    else:
        matching_employees = [
            row for row in cursor.execute("SELECT name, salary_rate FROM employees").fetchall()
            if employee_sync_key(row["name"]) == employee_key
        ]
        if len(matching_employees) != 1:
            raise ValueError("Для восстановления нужна ровно одна активная локальная запись сотрудника.")
        salary_rate = float(matching_employees[0]["salary_rate"] or 0.0)
        if not 0 <= salary_rate <= 100000 or not math.isfinite(salary_rate):
            raise ValueError("Ставка восстанавливаемого сотрудника вне допустимого диапазона.")
        cursor.execute("DELETE FROM employee_sync_outbox WHERE employee_key = ?", (employee_key,))
        cursor.execute("""
            INSERT INTO employee_restore_outbox (
                operation_id, employee_key, employee_name, salary_rate, revision, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (operation_id, employee_key, employee_name, salary_rate, revision, created_at))
        state_value = "active"
    cursor.execute("""
        INSERT INTO employee_sync_state (employee_key, employee_name, state, sync_version, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(employee_key) DO UPDATE SET
            employee_name = excluded.employee_name,
            state = excluded.state,
            sync_version = excluded.sync_version,
            updated_at = excluded.updated_at
    """, (employee_key, employee_name, state_value, revision, created_at))
    return operation_id


def apply_employee_sync_ack(cursor, event, result):
    state = result.get("employee")
    if not isinstance(state, dict):
        return
    revision = int(result.get("revision", event["revision"]))
    employee_key = event["employee_key"]
    current = cursor.execute(
        "SELECT state, sync_version FROM employee_sync_state WHERE employee_key = ?",
        (employee_key,),
    ).fetchone()
    if current and int(current["sync_version"] or 0) > revision:
        return

    cursor.execute("""
        INSERT INTO employee_sync_state (employee_key, employee_name, state, sync_version, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(employee_key) DO UPDATE SET
            employee_name = excluded.employee_name,
            state = excluded.state,
            sync_version = excluded.sync_version,
            updated_at = excluded.updated_at
    """, (
        employee_key, state["name"], "active" if state["is_active"] else "deleted", revision,
        datetime.now(timezone.utc).isoformat(),
    ))
    local_matches = [
        row["name"] for row in cursor.execute("SELECT name FROM employees").fetchall()
        if employee_sync_key(row["name"]) == employee_key
    ]
    if len(local_matches) > 1:
        raise ValueError(f"Локальная запись сотрудника «{state['name']}» неоднозначна.")
    if state["is_active"]:
        if local_matches:
            cursor.execute(
                "UPDATE employees SET name = ?, salary_rate = ?, is_active = 1 WHERE name = ?",
                (state["name"], float(state["salary_rate"] or 0.0), local_matches[0]),
            )
        else:
            cursor.execute(
                "INSERT INTO employees (name, salary_rate, is_active) VALUES (?, ?, 1)",
                (state["name"], float(state["salary_rate"] or 0.0)),
            )
    elif local_matches:
        cursor.execute("UPDATE employees SET is_active = 0 WHERE name = ?", (local_matches[0],))

def enqueue_shift_operation(cursor, sync_id, operation, base_version, payload, state=None):
    record_type = payload.get('record_type', RECORD_TYPE_WORK)
    if record_type != RECORD_TYPE_WORK and not (operation == "delete" and state == "pending"):
        cursor.execute("DELETE FROM shift_sync_outbox WHERE sync_id = ? AND state IN ('pending', 'blocked')", (sync_id,))
        if operation == 'delete' and int(base_version) == 0:
            return
    state = state or ('pending' if record_type == RECORD_TYPE_WORK else 'blocked')
    cursor.execute('''
        INSERT INTO shift_sync_outbox
            (operation_id, sync_id, operation, base_version, payload_json, state, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (
        str(uuid.uuid4()), sync_id, operation, int(base_version),
        json.dumps(payload, ensure_ascii=False), state, datetime.utcnow().isoformat()
    ))


def ensure_ob_schema(cursor):
    cursor.execute("PRAGMA table_info(shifts)")
    columns = {col[1] for col in cursor.fetchall()}
    if 'entry_type' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN entry_type TEXT NOT NULL DEFAULT 'work'")
    if 'work_rate_cache' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN work_rate_cache REAL NOT NULL DEFAULT 0.0")
    if 'work_transport_cache' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN work_transport_cache REAL NOT NULL DEFAULT 0.0")
    if 'start_time' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN start_time TEXT")
    if 'end_time' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN end_time TEXT")
    if 'ob_base_rate' not in columns:
        cursor.execute("ALTER TABLE shifts ADD COLUMN ob_base_rate REAL")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS ob_segments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shift_id TEXT NOT NULL,
            segment_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            hours REAL NOT NULL,
            category TEXT NOT NULL,
            premium_percent REAL NOT NULL,
            multiplier REAL NOT NULL,
            base_rate REAL NOT NULL,
            calculated_rate REAL NOT NULL,
            amount REAL NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (shift_id, segment_date, start_time, end_time, category)
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ob_segments_shift_id ON ob_segments(shift_id, segment_date)")


def ob_schema_ready(cursor):
    ensure_ob_schema(cursor)
    cursor.execute("PRAGMA table_info(shifts)")
    columns = {row[1] for row in cursor.fetchall()}
    required = {"start_time", "end_time", "ob_base_rate"}
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ob_segments'")
    return required.issubset(columns) and cursor.fetchone() is not None


def invoice_ob_schema_present(cursor):
    cursor.execute("PRAGMA table_info(ob_segments)")
    columns = {row[1] for row in cursor.fetchall()}
    return {
        "shift_id", "segment_date", "start_time", "end_time",
        "hours", "category", "premium_percent", "amount", "base_rate",
        "multiplier", "calculated_rate",
    }.issubset(columns)


def get_local_employee_ob_base_rate(cursor, employee, work_date=None):
    if work_date:
        rates, _, _ = payroll_history.state(payroll_history.events(cursor))
        applied = payroll_history.dated_rate(rates, employee, work_date)
        if applied is not None:
            return applied["rate"]
    cursor.execute("SELECT COALESCE(salary_rate, 0.0) FROM employees WHERE name = ?", (employee,))
    row = cursor.fetchone()
    if not row:
        raise ValueError("Для OB не найден профиль сотрудника с базовой ставкой")
    return float(row[0])


def calculate_payroll_ob(day, start, end, base_rate, employee, company, object_name):
    conn = get_db_connection()
    try:
        return payroll_history.entry_interval(conn.cursor(), employee, company, object_name,
                                               day, start, end, base_rate)
    finally:
        conn.close()


def replace_ob_segments(cursor, sync_id, segments):
    cursor.execute("DELETE FROM ob_segments WHERE shift_id = ?", (sync_id,))
    now = datetime.now(timezone.utc).isoformat()
    cursor.executemany('''
        INSERT INTO ob_segments (
            shift_id, segment_date, start_time, end_time, hours, category,
            premium_percent, multiplier, base_rate, calculated_rate, amount,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', [(
        sync_id, segment["segment_date"], segment["start_time"], segment["end_time"],
        segment["hours"], segment["category"], segment["premium_percent"],
        segment["multiplier"], segment["base_rate"], segment["calculated_rate"],
        segment["amount"], now, now,
    ) for segment in segments])


def get_ob_segments(cursor, sync_id):
    cursor.execute("""
        SELECT segment_date, start_time, end_time, hours, category, premium_percent,
               multiplier, base_rate, calculated_rate, amount
        FROM ob_segments WHERE shift_id = ? ORDER BY segment_date, start_time, id
    """, (sync_id,))
    return [dict(row) for row in cursor.fetchall()]


def collect_invoice_ob_details(cursor, company, object_name, date_from, date_to):
    category_labels = {
        "weekday_day": "dagtid",
        "weekday_early_evening": "OB1",
        "weekday_late_evening_night": "OB2",
        "weekday_early_morning_unpaid_pending_confirmation": "morgon",
        "saturday": "lördag",
        "sunday": "söndag",
    }
    filters = ["date >= ?", "date <= ?", "entry_type = 'ob'"]
    params = [date_from, date_to]
    if company is not None:
        filters.insert(0, "company = ?")
        params.insert(0, company)
    if object_name is not None:
        filters.insert(1 if company is not None else 0, "object_name = ?")
        params.insert(1 if company is not None else 0, object_name)
    cursor.execute(f"""
        SELECT employee, date, sync_id, start_time, end_time, hours
        FROM shifts
        WHERE {' AND '.join(filters)}
        ORDER BY employee, date, start_time, id
    """, params)

    details_by_employee = {}
    for shift in cursor.fetchall():
        segments = get_ob_segments(cursor, shift["sync_id"])
        if segments:
            segment_details = []
            for segment in segments:
                category = category_labels.get(segment["category"], segment["category"])
                segment_details.append(
                    f"{segment['start_time']}–{segment['end_time']}: "
                    f"{float(segment['hours']):.2f} tim {category} "
                    f"(×{float(segment['multiplier']):.2f})"
                )
            detail = (
                f"{shift['date']} {shift['start_time']}–{shift['end_time']}: "
                + " / ".join(segment_details)
            )
        else:
            detail = (
                f"{shift['date']} {shift['start_time']}–{shift['end_time']} "
                f"({float(shift['hours'] or 0.0):.2f} tim)"
            )
        details_by_employee.setdefault(shift["employee"], []).append(detail)

    return {
        employee: {
            "display": "\n".join(details),
            "tooltip": "\n".join(details),
        }
        for employee, details in details_by_employee.items()
    }


INVOICE_OB_CATEGORY_LABELS = {
    "weekday_early_evening": "OB1",
    "weekday_late_evening_night": "OB2",
    "saturday": "Lördag",
    "sunday": "Söndag",
}


def _invoice_segment_interval(segment):
    day = datetime.strptime(segment["segment_date"], "%Y-%m-%d").date()
    start_hour, start_minute = (int(value) for value in segment["start_time"].split(":"))
    end_hour, end_minute = (int(value) for value in segment["end_time"].split(":"))
    start = day.toordinal() * 1440 + start_hour * 60 + start_minute
    end = day.toordinal() * 1440 + end_hour * 60 + end_minute
    if end <= start:
        end += 1440
    return start, end


def _invoice_union_hours(intervals):
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    start, end = ordered[0]
    total_minutes = 0
    for next_start, next_end in ordered[1:]:
        if next_start <= end:
            end = max(end, next_end)
        else:
            total_minutes += end - start
            start, end = next_start, next_end
    total_minutes += end - start
    return round(total_minutes / 60, 6)


def _collect_invoice_ob_hours(cursor, company, object_names, date_from, date_to):
    if not object_names:
        return {}, {}
    placeholders = ",".join("?" for _name in object_names)
    rows = cursor.execute(f"""
        SELECT shifts.employee, ob_segments.segment_date, ob_segments.start_time,
               ob_segments.end_time, ob_segments.category, ob_segments.premium_percent
        FROM shifts
        JOIN ob_segments ON ob_segments.shift_id = shifts.sync_id
        WHERE shifts.company = ? AND shifts.object_name IN ({placeholders})
          AND shifts.date >= ? AND shifts.date <= ? AND shifts.entry_type = 'ob'
        ORDER BY shifts.employee, ob_segments.segment_date, ob_segments.start_time
    """, (company, *object_names, date_from, date_to)).fetchall()

    category_intervals = {}
    employee_intervals = {}
    for row in rows:
        if float(row[5] or 0) <= 0:
            continue
        interval = _invoice_segment_interval(row)
        category_intervals.setdefault((row[0], row[4]), []).append(interval)
        employee_intervals.setdefault(row[0], []).append(interval)

    result = {}
    for (employee, category), intervals in category_intervals.items():
        result.setdefault(employee, {})[category] = _invoice_union_hours(intervals)
    return result, {
        employee: _invoice_union_hours(intervals)
        for employee, intervals in employee_intervals.items()
    }


def collect_invoice_ob_category_hours(cursor, company, object_names, date_from, date_to):
    return _collect_invoice_ob_hours(cursor, company, object_names, date_from, date_to)[0]


def collect_invoice_payroll(cursor, company, object_names, date_from, date_to, has_ob_schema):
    if payroll_ui.enabled(cursor):
        return payroll_history.customer_payroll(cursor, company, object_names, date_from, date_to)
    placeholders = ",".join("?" for _ in object_names)
    shifts = cursor.execute(f"""
        SELECT employee, entry_type, hours, sync_id
        FROM shifts WHERE company=? AND object_name IN ({placeholders})
          AND date>=? AND date<=? AND entry_type IN ('work','ob')
        ORDER BY employee,date,id
    """, (company, *object_names, date_from, date_to)).fetchall()
    result = {}
    for shift in shifts:
        employee = shift["employee"]
        item = result.setdefault(employee, {
            "base_amount": Decimal("0"), "ob_premium": Decimal("0"),
            "rates": set(), "warnings": [],
        })
        hours = Decimal(str(shift["hours"]))
        if shift["entry_type"] == "work":
            profiles = cursor.execute("SELECT salary_rate FROM employees WHERE name=?", (employee,)).fetchall()
            rate = profiles[0][0] if len(profiles) == 1 else None
            if rate is None or not math.isfinite(float(rate)) or float(rate) <= 0:
                item["base_amount"] = None
                item["warnings"].append(f"{employee}: зарплатная ставка не определена.")
            elif item["base_amount"] is not None:
                item["base_amount"] += hours * Decimal(str(rate))
                item["rates"].add(f"{float(rate):.2f} SEK/h (текущая ставка сотрудника)")
        else:
            segments = get_ob_segments(cursor, shift["sync_id"]) if has_ob_schema else []
            if not segments or abs(sum(Decimal(str(s["hours"])) for s in segments) - hours) > Decimal("0.000001"):
                item["base_amount"] = item["ob_premium"] = None
                item["warnings"].append(f"{employee}: начисления OB не подтверждены сохранёнными сегментами.")
                continue
            for segment in segments:
                base = Decimal(str(segment["hours"])) * Decimal(str(segment["base_rate"]))
                total = Decimal(str(segment["amount"]))
                if item["base_amount"] is not None:
                    item["base_amount"] += base
                if item["ob_premium"] is not None:
                    item["ob_premium"] += total - base
                item["rates"].add(
                    f"{float(segment['base_rate']):.2f} SEK/h; "
                    f"+{float(segment['premium_percent']):g}% "
                    f"{segment['start_time']}–{segment['end_time']} (сохранено)"
                )
    for item in result.values():
        for key in ("base_amount", "ob_premium"):
            if item[key] is not None:
                item[key] = float(item[key].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        item["total"] = (
            item["base_amount"] + item["ob_premium"]
            if item["base_amount"] is not None and item["ob_premium"] is not None else None
        )
        item["rates"] = sorted(item["rates"])
    return result


def calculate_payroll_components(
    work_hours, atf_hours, sick_hours, salary_rate, ob_amount,
    vacation_percent, tax_percent, employer_fee_percent,
    atf_percent=0.0, sick_percent=0.0,
):
    work_pay = float(work_hours or 0.0) * float(salary_rate or 0.0)
    ob_pay = float(ob_amount or 0.0)
    base_salary = work_pay + ob_pay
    atf_pay = float(atf_hours or 0.0) * float(salary_rate or 0.0) * float(atf_percent or 0.0) / 100
    sick_pay = float(sick_hours or 0.0) * float(salary_rate or 0.0) * float(sick_percent or 0.0) / 100
    vacation_pay = base_salary * float(vacation_percent or 0.0) / 100
    taxable_gross = base_salary + atf_pay + sick_pay + vacation_pay
    tax = taxable_gross * float(tax_percent or 0.0) / 100
    net_pay = taxable_gross - tax
    employer_fee = taxable_gross * float(employer_fee_percent or 0.0) / 100
    return {
        "work_pay": round(work_pay, 2),
        "ob_pay": round(ob_pay, 2),
        "base_salary": round(base_salary, 2),
        "atf_pay": round(atf_pay, 2),
        "sick_pay": round(sick_pay, 2),
        "vacation_pay": round(vacation_pay, 2),
        "taxable_gross": round(taxable_gross, 2),
        "tax": round(tax, 2),
        "net_pay": round(net_pay, 2),
        "employer_fee": round(employer_fee, 2),
        "employer_total_cost": round(taxable_gross + employer_fee, 2),
    }


def compact_blocked_shift_operations(cursor, allowed_types=None):
    allowed_types = set(allowed_types or (
        RECORD_TYPE_WORK, RECORD_TYPE_ATF, RECORD_TYPE_SICK, RECORD_TYPE_VACATION,
        RECORD_TYPE_HOLIDAY, RECORD_TYPE_UNPAID_LEAVE,
    ))
    cursor.execute("SELECT DISTINCT sync_id FROM shift_sync_outbox WHERE state = 'blocked'")
    sync_ids = [row['sync_id'] for row in cursor.fetchall()]
    released = 0
    for sync_id in sync_ids:
        cursor.execute("SELECT * FROM shifts WHERE sync_id = ?", (sync_id,))
        local = cursor.fetchone()
        if local:
            if local['entry_type'] not in allowed_types:
                continue
            last = cursor.execute(
                "SELECT operation FROM shift_sync_outbox WHERE sync_id=? AND state IN ('pending','blocked') "
                "ORDER BY id DESC LIMIT 1", (sync_id,),
            ).fetchone()
            deleting = last is not None and last["operation"] == "delete"
            payload = shift_payload(local)
            cursor.execute("DELETE FROM shift_sync_outbox WHERE sync_id = ? AND state IN ('pending', 'blocked')", (sync_id,))
            if not deleting or local["sync_version"] == 0:
                enqueue_shift_operation(cursor, sync_id, 'upsert', local['sync_version'], payload, state='pending')
            if deleting:
                enqueue_shift_operation(cursor, sync_id, 'delete', local['sync_version'], payload, state='pending')
            released += 1
            continue

        cursor.execute("SELECT * FROM shift_sync_outbox WHERE sync_id = ? AND state = 'blocked' ORDER BY id DESC", (sync_id,))
        blocked = cursor.fetchall()
        tombstone = next((row for row in blocked if row['operation'] == 'delete'), None)
        if tombstone and int(tombstone['base_version']) > 0:
            payload = json.loads(tombstone['payload_json'])
            if payload.get('record_type') in allowed_types:
                cursor.execute("DELETE FROM shift_sync_outbox WHERE sync_id = ? AND state IN ('pending', 'blocked')", (sync_id,))
                enqueue_shift_operation(cursor, sync_id, 'delete', tombstone['base_version'], payload, state='pending')
                released += 1
        else:
            cursor.execute("DELETE FROM shift_sync_outbox WHERE sync_id = ? AND state IN ('pending', 'blocked')", (sync_id,))
    return released

def shift_payload(row):
    payload = {
        "date": row['date'], "employee": row['employee'], "company": row['company'],
        "object_name": row['object_name'], "hours": row['hours'], "rate": row['rate'],
        "transport": row['transport'] or 0.0, "comment": row['comment'] or "",
        "record_type": row['entry_type'] if 'entry_type' in row.keys() else RECORD_TYPE_WORK,
        "invoiced": row['invoiced'] or 0,
        "hours_confirmed": int(shift_hours_confirmed(row)),
        "customer_pricing": row["customer_pricing"] if "customer_pricing" in row.keys() else None,
        "time_facts": row["time_facts"] if "time_facts" in row.keys() else None,
    }
    if payload["record_type"] == RECORD_TYPE_OB:
        payload.update({
            "start_time": row["start_time"],
            "end_time": row["end_time"],
        })
    return payload


def shift_hours_confirmed(row):
    return bool(row is not None and "hours_confirmed" in row.keys() and row["hours_confirmed"])


def shift_billing_status(row):
    if "invoiced" in row.keys() and row["invoiced"] == 1:
        return "Выставлен в счёт", (desktop_theme.SHIFT_INVOICED_BG, desktop_theme.SHIFT_INVOICED_FG)
    if shift_hours_confirmed(row):
        return "Часы подтверждены", (desktop_theme.SHIFT_CONFIRMED_BG, desktop_theme.SHIFT_CONFIRMED_FG)
    return "В работе", None


def record_type_label(record_type):
    return RECORD_TYPE_LABELS.get(record_type, RECORD_TYPE_LABELS[RECORD_TYPE_REVIEW])


def resolve_special_object(cursor, company, record_type, object_name=None, include_inactive=False):
    if record_type not in SPECIAL_OBJECTS:
        return None, "Неизвестный тип записи."
    active_filter = "" if include_inactive else " AND is_active = 1"
    parameters = [company, record_type]
    name_filter = ""
    if object_name:
        name_filter = (
            " AND (name = ? OR EXISTS (SELECT 1 FROM service_category_aliases alias "
            "WHERE alias.sync_id = objects.sync_id AND alias.company = objects.company "
            "AND alias.name = ?))"
        )
        parameters.extend((object_name, object_name))
    cursor.execute(
        "SELECT id, name, markning, company, service_type, service_builtin FROM objects "
        "WHERE company = ? AND service_type = ?" + active_filter + name_filter,
        parameters,
    )
    matches = cursor.fetchall()
    if not matches:
        legacy_reference = SPECIAL_OBJECTS[record_type]
        if not object_name and not include_inactive:
            cursor.execute(
                "SELECT id, name, markning, company, service_type, service_builtin FROM objects "
                "WHERE company = ? AND is_active = 1 AND service_type IS NULL",
                (company,),
            )
            matches = [
                row for row in cursor.fetchall()
                if legacy_service_type(row["name"], row["markning"] or "") == record_type
            ]
        if not matches:
            return None, f"В справочнике фирмы «{company}» не найдена активная категория типа «{record_type}»."
    if object_name and len(matches) > 1:
        return None, "Название связано с несколькими служебными категориями; сохранение заблокировано."
    return matches[0], None

def enqueue_matching_shifts(cursor, where_clause, params):
    cursor.execute(f"SELECT * FROM shifts WHERE {where_clause}", params)
    for row in cursor.fetchall():
        sync_id = row['sync_id'] or str(uuid.uuid4())
        if not row['sync_id']:
            cursor.execute("UPDATE shifts SET sync_id = ? WHERE id = ?", (sync_id, row['id']))
        enqueue_shift_operation(cursor, sync_id, 'upsert', row['sync_version'], shift_payload(row))

class ExpenseReadSignals(QObject):
    completed = pyqtSignal(object, object, object, str)


class ExpenseReadTask(QRunnable):
    def __init__(self, key):
        super().__init__()
        self.key = key
        self.signals = ExpenseReadSignals()

    def run(self):
        try:
            objects = request_expense_api("GET", "/api/expense-objects").get("objects", [])
            params = {name: value for name, value in zip(("date_from", "date_to"), self.key) if value}
            documents = request_expense_api("GET", "/api/expense-documents", params=params).get("documents", [])
            self.signals.completed.emit(self.key, objects, documents, "")
        except Exception as error:
            self.signals.completed.emit(self.key, [], [], str(error))


class ObjectOverviewSignals(QObject):
    completed = pyqtSignal(int, object, str)


class ObjectOverviewTask(QRunnable):
    def __init__(self, request_id, fetch):
        super().__init__()
        self.request_id = request_id
        self.fetch = fetch
        self.signals = ObjectOverviewSignals()

    def run(self):
        try:
            result = self.fetch()
        except Exception as error:
            logging.exception("Object overview read failed")
            self.signals.completed.emit(self.request_id, None, str(error))
        else:
            self.signals.completed.emit(self.request_id, result, "")


class ObjectPackageSignals(QObject):
    progress = pyqtSignal(int, str)
    completed = pyqtSignal(int, object, str)


class ObjectPackageTask(QRunnable):
    def __init__(self, request_id, build):
        super().__init__()
        self.request_id = request_id
        self.build = build
        self.signals = ObjectPackageSignals()

    def run(self):
        try:
            result = self.build(
                lambda message: self.signals.progress.emit(self.request_id, message)
            )
        except Exception as error:
            logging.exception("Full object report creation failed")
            self.signals.completed.emit(self.request_id, None, str(error))
        else:
            self.signals.completed.emit(self.request_id, result, "")


class EmployeeStatusSignals(QObject):
    completed = pyqtSignal(int, object, str, object, str)


class EmployeeStatusTask(QRunnable):
    def __init__(self, request_id):
        super().__init__()
        self.request_id = request_id
        self.signals = EmployeeStatusSignals()

    def run(self):
        pin_statuses, pin_error = {}, ""
        try:
            response = requests.get(
                f"{CLOUD_URL}/admin/get-users-status", headers=sync_headers(), timeout=5
            )
            if response.status_code != 200:
                raise requests.HTTPError(
                    f"HTTP {response.status_code} при загрузке статусов ПИН."
                )
            data = response.json()
            users = data.get("users") if isinstance(data, dict) else None
            if not isinstance(users, list):
                raise ValueError("Сервер вернул неверный список статусов ПИН.")
            for user in users:
                if not isinstance(user, dict) or not isinstance(user.get("username"), str):
                    raise ValueError("Сервер вернул неверную запись статуса ПИН.")
                pin_statuses[user["username"].strip().lower()] = user.get("has_pin", False)
        except (requests.RequestException, ValueError, TypeError, KeyError, sqlite3.Error, OSError) as error:
            pin_error = str(error) or "Не удалось обновить статусы ПИН."

        card_states, card_error = {}, ""
        try:
            from employee_cards_client import CardClient
            employees = CardClient().employees()
            if not isinstance(employees, list):
                raise ValueError("Сервер вернул неверный список карточек.")
            for item in employees:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("name"), str)
                    or not isinstance(item.get("missing", []), list)
                    or not isinstance(item.get("warnings", []), list)
                ):
                    raise ValueError("Сервер вернул неверную запись карточки.")
            card_states = {employee_sync_key(item["name"]): item for item in employees}
        except (
            employee_cards.CardError, ValueError, KeyError, TypeError, sqlite3.Error, OSError
        ) as error:
            card_error = str(error) or "Не удалось обновить карточки сотрудников."

        self.signals.completed.emit(
            self.request_id, pin_statuses, pin_error, card_states, card_error
        )


class SyncWorker(QThread):
    completed = pyqtSignal(bool, int, int, int, int, int, str, str, str, bool, bool, bool)

    def __init__(self, window):
        super().__init__(window)
        self.window = window

    def run(self):
        try:
            result = self.window.perform_sync_logic()
            self.completed.emit(
                True, result["conflicts"], result["linked_legacy"],
                result["unresolved_legacy"], result["imported_employees"],
                result["unresolved_employees"], result["conflict_details"],
                result["unresolved_legacy_details"], "",
                result["shift_data_changed"], result["catalog_data_changed"],
                result["expense_data_changed"],
            )
        except Exception as error:
            self.completed.emit(False, 0, 0, 0, 0, 0, "", "", str(error), False, False, False)

def parse_float(val_str, default=0.0):
    if not val_str:
        return default
    try:
        cleaned = str(val_str).strip().replace(',', '.')
        return float(cleaned)
    except ValueError:
        return default

class JournalTranslationDialog(QDialog):
    """Per-record review of PDF translations.

    pending: (row, suggestion, status[, flagged]). retry(rows) returns entries of the
    same shape for the given rows; it is offered for failed or doubtful records.
    """

    def __init__(self, pending, parent=None, retry=None, allow_draft=False, preview=False):
        super().__init__(parent)
        self.setWindowTitle("Проверка перевода описаний для PDF")
        self.resize(1150, 600)
        self.translations = {}
        self._editors = []
        self._retry = retry
        self._allow_draft = allow_draft
        self._preview = preview
        self._machine = {}
        self._flagged = {}
        layout = QVBoxLayout(self)
        notice = QLabel(
            "Проверьте предложенные формулировки или введите шведский перевод справа. "
            "Если оставить поле пустым, в черновике PDF появится отметка «Нет перевода на шведский»."
            if allow_draft else
            "Проверьте перевод справа. При повторе ваши правки сохранятся.\n"
            "SmartReport запомнит подтверждённый перевод для этой смены. Исходный текст останется прежним."
        )
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.table = table = desktop_ui.ReviewGrid(len(pending), 3)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setHorizontalHeaderLabels(["Запись и статус", "Исходное описание", "Шведский текст для PDF"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.setWordWrap(True)
        for index, entry in enumerate(pending):
            row = entry[0]
            item = QTableWidgetItem(row["comment"] or "")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            item.setToolTip(row["comment"] or "")
            table.setItem(index, 1, item)
            editor = QTextEdit()
            editor.setObjectName("journal_translation_" + str(row["id"]))
            table.setCellWidget(index, 2, editor)
            table.setRowHeight(index, 142)
            self._editors.append((row, editor))
            self._show_entry(index, entry)
        layout.addWidget(table)
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText(
            "Создать PDF / черновик" if allow_draft else "Использовать перевод и создать PDF"
        )
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        self.retry_button = buttons.addButton("Повторить перевод", QDialogButtonBox.ButtonRole.ActionRole)
        self.retry_button.setObjectName("journal_translation_retry")
        self.retry_button.clicked.connect(self.retry_translation)
        self.next_missing = buttons.addButton("К пропуску", QDialogButtonBox.ButtonRole.ActionRole)
        self.next_missing.clicked.connect(self._show_missing)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for _, editor in self._editors:
            editor.textChanged.connect(self._update_retry)
        self._update_retry()

    def _show_entry(self, index, entry):
        row, suggestion, status = entry[:3]
        flagged = entry[3] if len(entry) > 3 else True
        context = (
            f"№{row['id']} · {row['date']}\n{row['employee']}\n"
            f"{row['object_name']}\n{status}"
        )
        item = QTableWidgetItem(context)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        item.setToolTip(f"ID: {row['sync_id']}\n{status}")
        if flagged:
            item.setBackground(QColor("#fff3cd"))
            item.setForeground(QColor("#5c4400"))
        self.table.setItem(index, 0, item)
        editor = self._editors[index][1]
        with QSignalBlocker(editor):
            editor.setPlainText(suggestion)
        self._machine[row["sync_id"]] = suggestion
        self._flagged[row["sync_id"]] = flagged

    def _retry_rows(self):
        return [
            (index, row) for index, (row, editor) in enumerate(self._editors)
            if not editor.toPlainText().strip() or (
                self._flagged[row["sync_id"]]
                and editor.toPlainText().strip() == (self._machine[row["sync_id"]] or "").strip())
        ]

    def _missing(self):
        import swedish_translation
        return [i for i, (_, editor) in enumerate(self._editors)
                if not editor.toPlainText().strip() or swedish_translation.CYRILLIC.search(editor.toPlainText())]

    def _show_missing(self):
        missing = self._missing()
        if missing:
            index = missing[0]
            self.table.scrollToItem(self.table.item(index, 1), QAbstractItemView.ScrollHint.PositionAtCenter)
            self._editors[index][1].setFocus()

    def _update_retry(self):
        self.retry_button.setVisible(self._retry is not None)
        self.retry_button.setEnabled(bool(self._retry and self._retry_rows()))
        missing = self._missing()
        self.next_missing.setVisible(bool(missing))
        if self._preview:
            self.ok_button.setText("Открыть черновик PDF" if missing else "Открыть PDF")
        message = ""
        if missing:
            row = self._editors[missing[0]][0]
            message = f"Нужен перевод для {len(missing)} из {len(self._editors)}. Первая запись №{row['id']}."
            if self._preview:
                message += " В черновике пропуски будут отмечены. Перед отправкой заполните их."
        self.error_label.setText(message)

    def retry_translation(self):
        targets = self._retry_rows()
        if not self._retry or not targets:
            return
        entries = self._retry([row for _, row in targets])
        for (index, _), entry in zip(targets, entries):
            self._show_entry(index, entry)
        self._update_retry()
        remaining = self._retry_rows()
        if remaining:
            index = remaining[0][0]
            self.table.scrollToItem(self.table.item(index, 1), QAbstractItemView.ScrollHint.PositionAtCenter)
            self.error_label.setText(f"Повтор завершён. Осталось проверить {len(remaining)}. "
                                     + self.table.item(index, 0).text().splitlines()[-1])
        else:
            self.error_label.setText(f"Перевод обновлён для {len(entries)} записей. " + self.error_label.text())

    def accept(self):
        import swedish_translation
        translations = {}
        doubtful = []
        for row, editor in self._editors:
            text = editor.toPlainText().strip()
            if (not text and self._allow_draft) or (self._preview and (not text or swedish_translation.CYRILLIC.search(text))):
                continue
            if not text or swedish_translation.CYRILLIC.search(text):
                self.error_label.setText(
                    f"Запись №{row['id']} · {row['date']} · {row['employee']}: "
                    "введите непустой перевод на шведском; в тексте осталась кириллица или поле пустое."
                )
                self._show_missing()
                return
            problems = swedish_translation.translation_problems(row["comment"] or "", text)
            if problems:
                doubtful.append(f"№{row['id']} · {row['date']}: " + "; ".join(problems))
            translations[row["sync_id"]] = text
        if doubtful and QMessageBox.question(
            self, "Проверка перевода",
            "В переводе не найдены данные из исходного описания:\n\n" + "\n".join(doubtful)
            + "\n\nИспользовать перевод в PDF без исправления?",
        ) != QMessageBox.StandardButton.Yes:
            self.error_label.setText("Исправьте перевод отмеченных записей или подтвердите его.")
            return
        self.translations = translations
        super().accept()


try:
    windows_font_path = os.path.join(os.environ.get('WINDIR', 'C:\\Windows'), 'Fonts', 'arial.ttf')
    if os.path.exists(windows_font_path):
        pdfmetrics.registerFont(TTFont('CustomArial', windows_font_path))
        pdfmetrics.registerFont(TTFont('CustomArialBold', os.path.join(os.environ.get('WINDIR', 'C:\\Windows'), 'Fonts', 'arialbd.ttf')))
        DEFAULT_FONT = 'CustomArial'
        DEFAULT_FONT_BOLD = 'CustomArialBold'
    else:
        DEFAULT_FONT = 'Helvetica'
        DEFAULT_FONT_BOLD = 'Helvetica-Bold'
except Exception:
    DEFAULT_FONT = 'Helvetica'
    DEFAULT_FONT_BOLD = 'Helvetica-Bold'

DARK_THEME_QSS = """
    QMainWindow, QWidget {
        background-color: #1e2229;
        color: #e2e8f0;
        font-family: 'Segoe UI', -apple-system, Arial, sans-serif;
        font-size: 13px;
    }
    QTabWidget::pane {
        border: 1px solid #2d3748;
        background-color: #242933;
        border-radius: 8px;
        top: -1px;
    }
    QLabel, QCheckBox {
        background-color: transparent;
        border: none;
    }
    QTabBar::tab {
        background-color: #2a313d;
        color: #a0aec0;
        padding: 9px 16px;
        margin-right: 4px;
        border-top-left-radius: 6px;
        border-top-right-radius: 6px;
        border: 1px solid #323946;
        border-bottom: none;
        font-weight: 600;
    }
    QTabBar::tab:selected {
        background-color: #242933;
        color: #ffffff;
        border-bottom: 2px solid #4299e1;
    }
    QTabBar::tab:hover {
        background-color: #323a48;
        color: #ffffff;
    }
    QPushButton {
        background-color: #313c4e;
        color: #ffffff;
        border: 1px solid #4a5568;
        padding: 7px 14px;
        border-radius: 7px;
        min-height: 20px;
        font-weight: 600;
    }
    QPushButton:hover {
        background-color: #3c495f;
        border-color: #4299e1;
    }
    QPushButton:pressed {
        background-color: #2b6cb0;
        border-color: #3182ce;
    }
    QPushButton:disabled {
        background-color: #252b35;
        color: #718096;
        border-color: #323946;
    }
    QPushButton:focus {
        border-color: #90cdf4;
    }
    QPushButton#primaryAction {
        background-color: #2b6cb0;
        border-color: #4299e1;
    }
    QPushButton#primaryAction:hover {
        background-color: #3182ce;
        border-color: #63b3ed;
    }
    QPushButton#secondaryAction, QPushButton#editShiftButton {
        background-color: #2a313d;
        border-color: #4a5568;
    }
    QPushButton#secondaryAction:hover, QPushButton#editShiftButton:hover {
        background-color: #3c495f;
        border-color: #90cdf4;
    }
    QPushButton#deleteShiftButton {
        background-color: #632c2c;
        border-color: #9b3c3c;
    }
    QPushButton#deleteShiftButton:hover {
        background-color: #7a3434;
        border-color: #c53030;
    }
    QPushButton#editShiftButton, QPushButton#deleteShiftButton {
        padding: 5px 9px;
        font-size: 12px;
        min-height: 28px;
    }
    QPushButton#danger {
        background-color: #632c2c;
        border-color: #9b3c3c;
    }
    QPushButton#danger:hover {
        background-color: #7a3434;
        border-color: #c53030;
    }
    QLineEdit, QComboBox, QDateEdit, QSpinBox, QDoubleSpinBox, QTextEdit {
        background-color: #28303d;
        color: #f7fafc;
        border: 1px solid #3f4c60;
        padding: 6px 12px;
        border-radius: 6px;
        selection-background-color: #3182ce;
        selection-color: #ffffff;
    }
    QLineEdit:focus, QComboBox:focus, QDateEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTextEdit:focus {
        border: 1px solid #63b3ed;
        background-color: #2d3748;
    }
    QComboBox::drop-down, QDateEdit::drop-down {
        subcontrol-origin: padding;
        subcontrol-position: center right;
        width: 32px;
        border-left: 1px solid #3f4c60;
        border-top-right-radius: 6px;
        border-bottom-right-radius: 6px;
        background-color: #313c4e;
    }
    QComboBox::down-arrow, QDateEdit::down-arrow {
        image: none;
        border-left: 5px solid transparent;
        border-right: 5px solid transparent;
        border-top: 6px solid #e2e8f0;
        width: 0px;
        height: 0px;
        margin-right: 10px;
    }
    QComboBox::down-arrow:hover, QDateEdit::down-arrow:hover {
        border-top: 6px solid #63b3ed;
    }
    QSpinBox, QDoubleSpinBox {
        padding-right: 30px;
        min-height: 22px;
    }
    QCheckBox#edit_shift_transport::indicator {
        width: 18px;
        height: 18px;
        border: 2px solid #cbd5e0;
        border-radius: 3px;
        background-color: #1a1f26;
    }
    QCheckBox#edit_shift_transport::indicator:checked {
        image: url("__TRANSPORT_CHECK_IMAGE__");
        background-color: #2b6cb0;
        border-color: #90cdf4;
    }
    QSpinBox::up-button, QDoubleSpinBox::up-button,
    QSpinBox::down-button, QDoubleSpinBox::down-button {
        subcontrol-origin: border;
        width: 26px;
        background-color: #3f4c60;
        border-left: 1px solid #64748b;
    }
    QSpinBox::up-button, QDoubleSpinBox::up-button {
        subcontrol-position: top right;
        border-bottom: 1px solid #64748b;
    }
    QSpinBox::down-button, QDoubleSpinBox::down-button {
        subcontrol-position: bottom right;
    }
    QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
    QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {
        background-color: #2b6cb0;
    }
    QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {
        image: url("__SPIN_UP_IMAGE__");
        width: 12px;
        height: 8px;
    }
    QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {
        image: url("__SPIN_DOWN_IMAGE__");
        width: 12px;
        height: 8px;
    }
    QTableWidget, QTableView {
        background-color: #1a1f26;
        alternate-background-color: #252d38;
        color: #e2e8f0;
        gridline-color: #2d3748;
        border: 1px solid #323946;
        border-radius: 8px;
        selection-background-color: #2b6cb0;
        selection-color: #ffffff;
    }
    QTableWidget::item, QTableView::item {
        padding: 4px 6px;
    }
    QTableWidget::item:hover:!selected, QTableView::item:hover:!selected {
        background-color: #303c4b;
    }
    QTableWidget::item:selected, QTableView::item:selected {
        background-color: #3182ce;
        color: #ffffff;
    }
    QTableWidget::item:selected:!active, QTableView::item:selected:!active {
        background-color: #2d567c;
    }
    QToolTip {
        background-color: #303c4b;
        color: #f7fafc;
        border: 1px solid #64748b;
        padding: 6px;
        border-radius: 6px;
    }
    QHeaderView::section {
        background-color: #28303d;
        color: #63b3ed;
        padding: 7px;
        border: 1px solid #323946;
        font-weight: bold;
        font-size: 12px;
    }
    QFrame#card {
        background-color: #242933;
        border: 1px solid #323946;
        border-radius: 8px;
        padding: 6px;
    }
"""
DARK_THEME_QSS = DARK_THEME_QSS.replace(
    "__SPIN_UP_IMAGE__", (Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "assets" / "spin-up.svg").as_posix()
).replace(
    "__SPIN_DOWN_IMAGE__", (Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "assets" / "spin-down.svg").as_posix()
).replace(
    "__TRANSPORT_CHECK_IMAGE__", (Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "assets" / "transport-check.svg").as_posix()
)

def create_date_field(default_date_str=""):
    date_edit = CalendarDateEdit()
    date_edit.setDisplayFormat("yyyy-MM-dd")
    if default_date_str:
        qdate = QDate.fromString(default_date_str, "yyyy-MM-dd")
        if qdate.isValid():
            date_edit.setDate(qdate)
    else:
        date_edit.setDate(QDate.currentDate())
    date_edit.text = lambda: date_edit.date().toString("yyyy-MM-dd")
    date_edit.setText = lambda val: date_edit.setDate(QDate.fromString(val, "yyyy-MM-dd"))
    return date_edit


def load_document_preview_pixmap(source_path):
    suffix = Path(source_path).suffix.casefold()
    if suffix == ".pdf":
        import pypdfium2 as pdfium
        image = pdfium.PdfDocument(str(source_path))[0].render(scale=1.5).to_pil().convert("RGB")
        image = QImage(image.tobytes(), image.width, image.height, image.width * 3, QImage.Format.Format_RGB888).copy()
        return QPixmap.fromImage(image)
    return QPixmap(str(source_path))


class ZoomableDocumentView(QGraphicsView):
    def __init__(self, pixmap, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self._image = self._scene.addPixmap(pixmap)
        self.setScene(self._scene)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setMinimumSize(280, 320)
        QTimer.singleShot(0, self.fit_width)

    def zoom(self, factor):
        current = self.transform().m11()
        target = min(8.0, max(0.1, current * factor))
        self.scale(target / current, target / current)

    def fit_width(self):
        pixmap = self._image.pixmap()
        if pixmap.isNull() or pixmap.width() <= 0:
            return
        self.resetTransform()
        factor = max(0.1, (self.viewport().width() - 24) / pixmap.width())
        self.scale(factor, factor)
        self.centerOn(self._image)

    def show_original_size(self):
        self.resetTransform()
        self.centerOn(self._image)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.15 if event.angleDelta().y() > 0 else 1 / 1.15)
            event.accept()
            return
        super().wheelEvent(event)


class ResponsiveExpenseSplitter(QSplitter):
    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._compact_orientation = False
        self._watched_window = None

    def track_window(self, window):
        if self._watched_window is not None:
            self._watched_window.removeEventFilter(self)
        self._watched_window = window
        window.installEventFilter(self)
        self._update_orientation()

    def _update_orientation(self):
        window = self._watched_window or self.window()
        compact = window.width() < 1180
        if compact != self._compact_orientation:
            self._compact_orientation = compact
            self.setOrientation(Qt.Orientation.Vertical if compact else Qt.Orientation.Horizontal)
            self.setSizes([420, 420] if compact else [650, 520])

    def eventFilter(self, watched, event):
        if watched is self._watched_window and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._update_orientation()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        self._update_orientation()
        super().resizeEvent(event)


class DocumentPreviewDialog(QDialog):
    def __init__(self, pixmap, title, parent=None, source_path=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(1180, 900)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.setSizeGripEnabled(True)
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.preview = ZoomableDocumentView(pixmap, self)
        for label, callback in (
            ("−", lambda: self.preview.zoom(1 / 1.2)),
            ("По ширине", self.preview.fit_width),
            ("100%", self.preview.show_original_size),
            ("+", lambda: self.preview.zoom(1.2)),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            controls.addWidget(button)
        if source_path:
            source_button = QPushButton("Открыть файл целиком")
            source_button.clicked.connect(
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(source_path)))
            )
            controls.addWidget(source_button)
        controls.addStretch()
        layout.addLayout(controls)
        desktop_theme.adapt_box_layout(self, controls, compact_width=980)
        layout.addWidget(self.preview, 1)


class DocumentGalleryDialog(QDialog):
    def __init__(self, paths, title, parent=None, initial_page=0, initial_attachment=0, *, compact=False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(1180, 900)
        self._temporary_directory = tempfile.TemporaryDirectory(prefix="smartreport_document_gallery_")
        self._pdf_documents = []
        self._pages = []
        self._attachment_offsets = []
        self._page_index = 0
        self._compact = compact
        starting_page = 0
        for attachment_index, path in enumerate(paths):
            self._attachment_offsets.append(len(self._pages))
            if attachment_index == initial_attachment:
                starting_page = len(self._pages) + initial_page
            source = Path(path)
            if source.suffix.casefold() == ".pdf":
                import pypdfium2 as pdfium
                try:
                    document = pdfium.PdfDocument(str(source))
                except Exception:
                    for opened_document in self._pdf_documents:
                        opened_document.close()
                    self._temporary_directory.cleanup()
                    raise
                self._pdf_documents.append(document)
                self._pages.extend(("pdf", document, page, source.name) for page in range(len(document)))
            else:
                self._pages.append(("image", source, 0, source.name))

        layout = QVBoxLayout(self)
        self.preview = ZoomableDocumentView(QPixmap(), self)
        controls = QHBoxLayout()
        self.previous_button = QPushButton("‹")
        self.previous_button.setToolTip("Предыдущая страница")
        self.previous_button.clicked.connect(lambda: self.show_page(self._page_index - 1))
        self.next_button = QPushButton("›")
        self.next_button.setToolTip("Следующая страница")
        self.next_button.clicked.connect(lambda: self.show_page(self._page_index + 1))
        self.page_label = QLabel("")
        self.page_label.setMinimumWidth(65 if compact else 150)
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        controls.addWidget(self.previous_button)
        controls.addWidget(self.page_label)
        controls.addWidget(self.next_button)
        controls.addStretch()
        layout.addLayout(controls)
        if not compact:
            desktop_theme.adapt_box_layout(self, controls, compact_width=620)
        zoom_controls = QHBoxLayout()
        for label, callback in (
            ("−", lambda: self.preview.zoom(1 / 1.2)),
            ("По ширине", self.preview.fit_width),
            ("100%", self.preview.show_original_size),
            ("+", lambda: self.preview.zoom(1.2)),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            zoom_controls.addWidget(button)
        zoom_controls.addStretch()
        layout.addLayout(zoom_controls)
        if not compact:
            desktop_theme.adapt_box_layout(self, zoom_controls, compact_width=620)
        layout.addWidget(self.preview, 1)
        self.show_page(starting_page)

    def show_page(self, index):
        if hasattr(self, "amount_highlight"):
            self.amount_highlight.clear()
        if not self._pages:
            self.page_label.setText("Страниц нет")
            self.previous_button.setEnabled(False)
            self.next_button.setEnabled(False)
            return
        self._page_index = max(0, min(int(index), len(self._pages) - 1))
        kind, source, page_index, name = self._pages[self._page_index]
        if kind == "pdf":
            image = source[page_index].render(scale=1.5).to_pil().convert("RGB")
            qimage = QImage(
                image.tobytes(), image.width, image.height, image.width * 3,
                QImage.Format.Format_RGB888,
            ).copy()
            pixmap = QPixmap.fromImage(qimage)
        else:
            pixmap = QPixmap(str(source))
        self.preview._image.setPixmap(pixmap)
        self.preview.fit_width()
        count = f"{self._page_index + 1} / {len(self._pages)}"
        self.page_label.setText(count if self._compact else f"{count} · {name}")
        self.page_label.setToolTip(name)
        self.previous_button.setEnabled(self._page_index > 0)
        self.next_button.setEnabled(self._page_index + 1 < len(self._pages))

    def show_source(self, attachment_index, page):
        if 0 <= attachment_index < len(self._attachment_offsets):
            end = self._attachment_offsets[attachment_index + 1] if attachment_index + 1 < len(self._attachment_offsets) else len(self._pages)
            index = self._attachment_offsets[attachment_index] + max(0, page - 1)
            if index < end:
                self.show_page(index)

    def closeEvent(self, event):
        for document in self._pdf_documents:
            document.close()
        self._temporary_directory.cleanup()
        super().closeEvent(event)


def create_half_hour_time_field(default_time):
    field = QComboBox()
    for minutes in range(0, 24 * 60, 30):
        value = f"{minutes // 60:02d}:{minutes % 60:02d}"
        field.addItem(value, value)
    field.setCurrentText(round_time_to_half_hour(default_time))
    return field


def stockholm_today():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Europe/Stockholm")).date()


def stockholm_month_bounds(offset_months=0):
    """Первый и последний день календарного месяца по времени Стокгольма (ISO-даты)."""
    today = stockholm_today()
    month_index = today.month - 1 + offset_months
    start = today.replace(year=today.year + month_index // 12,
                          month=month_index % 12 + 1, day=1)
    end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return start.isoformat(), end.isoformat()


def set_report_month_dates(date_from, date_to, offset_months):
    return set_report_date_range(date_from, date_to, *stockholm_month_bounds(offset_months))


def set_report_date_range(date_from, date_to, start, end):
    if (date_from.text(), date_to.text()) == (start, end):
        return False
    with QSignalBlocker(date_from), QSignalBlocker(date_to):
        date_from.setText(start)
        date_to.setText(end)
    return True


def requeue_expense_document_restore(queued, payload, result):
    """Переводит повторную загрузку удалённого оригинала в восстановление исходной записи."""
    old_client_id = queued["client_id"]
    original_client_id = str(result["existing_client_id"])
    restore_payload = {
        **payload,
        "client_id": original_client_id,
        "restore_deleted": True,
        "restore_operation_id": str(payload.get("restore_operation_id") or old_client_id),
    }
    restore_payload.pop("expected_version", None)
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM expense_document_outbox WHERE client_id = ?",
                        (original_client_id,)).fetchone():
            conn.rollback()
            return None
        changed = conn.execute("""
            UPDATE expense_document_outbox
            SET client_id = ?, server_document_id = ?, server_version = ?, revision = revision + 1,
                payload_json = ?, state = 'pending', last_error = NULL, updated_at = ?
            WHERE client_id = ? AND revision = ?
        """, (
            original_client_id, int(result["existing_document_id"]), int(result["current_version"]),
            json.dumps(restore_payload, ensure_ascii=False),
            datetime.now(timezone.utc).isoformat(), old_client_id, int(queued["revision"]),
        )).rowcount
        conn.commit()
        if not changed:
            return None
        # Повтор в том же проходе: карточка восстанавливается сразу после сохранения черновика.
        return {
            "client_id": original_client_id,
            "operation": "upsert",
            "server_document_id": int(result["existing_document_id"]),
            "server_version": int(result["current_version"]),
            "revision": int(queued["revision"]) + 1,
            "payload_json": json.dumps(restore_payload, ensure_ascii=False),
            "attachment_paths_json": queued["attachment_paths_json"],
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class SmartReportApp(CustomerIntervalsMixin, QMainWindow):
    def __init__(self):
        super().__init__()
        self._expense_temp_directory = tempfile.TemporaryDirectory(prefix="smartreport_expenses_")
        self.setWindowTitle("SmartReport — смены и расходы по объектам")
        if ISOLATED_CANDIDATE:
            version = os.environ.get("SMARTREPORT_CANDIDATE_VERSION") or "1.0.19-rc1"
            self.setWindowTitle(f"SmartReport {version} — изолированная база, без сервера")
            self.statusBar().showMessage("Локальный кандидат: синхронизация и почтовый перенос отключены.")
        elif ASSISTANT_CANDIDATE:
            self.setWindowTitle("SmartReport — кандидат помощника, только чтение")
            self.statusBar().showMessage(
                "Кандидат: рабочие формы и синхронизация отключены; разрешены чтение и подготовка PDF."
            )
        self.resize(1240, 880)
        desktop_theme.ensure_theme(DARK_THEME_QSS)
        self._async_expense_reads = True
        self._expense_read_cache = {}
        self._report_original_cache = ReportOriginalCache()
        self._expense_read_attempts = {}
        self._expense_read_busy = False
        self._expense_read_task = None
        self._expense_online = False
        self._expense_read_force_refresh = False
        self._object_expense_recovery_cache = {}
        self._object_expense_recovery_inflight = set()
        self._object_expense_recovery_requests = {}
        self._object_expense_recovery_tasks = {}
        self._object_expense_recovery_request_id = 0

        init_db_once()
        self.init_ui()

        self.auto_sync_timer = QTimer(self)
        self.auto_sync_timer.timeout.connect(self.background_sync_with_cloud)
        self._sync_worker = None
        self._manual_sync_requested = False
        if not ISOLATED_CANDIDATE and not ASSISTANT_CANDIDATE:
            self.auto_sync_timer.start(2000)

        self._profile_available = False
        self._profile_worker = None
        self._profile_last_run = 0
        self._profile_status = QPushButton("Профиль · подключение")
        self._profile_status.setFlat(True)
        self._profile_status.clicked.connect(lambda: self._start_profile_sync(force=True))
        self.statusBar().addPermanentWidget(self._profile_status)
        self._profile_status.setVisible(desktop_auth.current_user().get("role") == "admin")

    def _main_header(self):
        header = desktop_theme.header(self)
        if not ISOLATED_CANDIDATE:
            server_button = QPushButton("Открыть сервер")
            server_button.setObjectName("openSmartReportServer")
            server_button.setIcon(desktop_theme.line_icon("external-link", "#508cc2", 16))
            server_button.setCursor(Qt.CursorShape.PointingHandCursor)
            server_button.setToolTip("Открыть веб-версию SmartReport в браузере")
            server_button.clicked.connect(self._open_server)
            header.layout().addWidget(server_button)
        assistant_button = QPushButton("ИИ-помощник")
        assistant_button.setObjectName("secondaryAction")
        assistant_button.clicked.connect(self.open_assistant)
        header.layout().addWidget(assistant_button)
        return header

    def _open_server(self):
        url = QUrl(CLOUD_URL.rstrip("/") + "/", QUrl.ParsingMode.StrictMode)
        if (not url.isValid() or url.scheme() not in ("http", "https") or not url.host()
                or url.userInfo() or url.hasQuery() or url.hasFragment()):
            QMessageBox.warning(self, "SmartReport", "Проверьте адрес сервера в настройках подключения.")
            return
        if not QDesktopServices.openUrl(url):
            QMessageBox.warning(self, "SmartReport",
                                "Не удалось открыть браузер. Откройте ссылку вручную.\n" + url.toString())

    def init_ui(self):
        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.addWidget(self._main_header())

        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideNone)
        self.tabs.currentChanged.connect(self.on_tab_changed)
        main_layout.addWidget(self.tabs)
        if ASSISTANT_CANDIDATE:
            self.tabs.setVisible(False)

        self.tab_hours = QWidget()
        self.tab_salary = QWidget()
        self.tab_balance = QWidget()
        self.tab_expenses = QWidget()
        self.tab_object_expenses = QWidget()
        self.tab_invoice = QWidget()
        self.tab_dagbok = QWidget()
        self.tab_objects = QWidget()
        self.tab_sprav = QWidget()
        
        self.tabs.addTab(self.tab_hours, "Ввод часов")
        self.tabs.addTab(self.tab_salary, "Зарплата")
        self.tabs.addTab(self.tab_balance, "Баланс")
        self.tabs.addTab(self.tab_expenses, "Расходы")
        self.tabs.addTab(self.tab_invoice, "Отчёты и фактурирование")
        self.tabs.addTab(self.tab_objects, "Объекты")
        self.tabs.addTab(self.tab_sprav, "Справочники")

        self.setup_hours_tab()
        self.setup_salary_tab()
        self.setup_balance_tab()
        self.setup_expenses_tab()
        self.setup_object_expenses_tab()
        self.setup_invoice_tab()
        self.setup_dagbok_tab()
        self.setup_reporting_pages()
        self.setup_objects_tab()
        self.setup_sprav_tab()
        if self.can_request_shift_reopen():
            from analytics_ui import AnalyticsWidget
            self.analytics_tab = AnalyticsWidget(
                fetch_management_analytics, self,
                object_catalog=lambda: self._expense_server_objects(include_inactive=True)[0],
                request_correction=request_expense_api,
                reveal_expense=self._reveal_analytics_expense,
            )
            self.tabs.addTab(self.analytics_tab, "Аналитика")
            if not ISOLATED_CANDIDATE and not ASSISTANT_CANDIDATE:
                from director_today import DirectorToday
                self.director_today = DirectorToday(self, sys.modules[__name__])
                self.tabs.addTab(self.director_today, "Сегодня")
        
        self.load_dropdowns()

        current_tab = self.tabs.currentIndex()
        blocked = self.tabs.blockSignals(True)
        for index in range(self.tabs.count()):
            title = self.tabs.tabText(index)
            page = self.tabs.widget(index)
            self.tabs.removeTab(index)
            page.setMinimumWidth(0)
            page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            scroll_area = QScrollArea()
            scroll_area.setWidgetResizable(True)
            scroll_area.setFrameShape(QFrame.Shape.NoFrame)
            scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll_area.setWidget(page)
            self.tabs.insertTab(index, scroll_area, title)
        self.tabs.blockSignals(blocked)
        self.tabs.setCurrentIndex(self.tabs.count() - 1 if hasattr(self, "director_today") else current_tab)
        desktop_theme.install_section_tabs(self.tabs, dict(enumerate(
            ("hours", "salary", "balance", "expenses", "reports", "objects", "catalogs", "analytics")
        )))

    def on_tab_changed(self, index):
        self.load_dropdowns(refresh_tables=False)
        if index == 1:
            self.load_salary_table_template()
        elif index == 2:
            self.load_balance_table()
        elif index == 3:
            self.load_expense_document_filters()
            self.load_expense_documents()
            if self.exp_document_tabs.currentIndex() == 1:
                self.load_object_expense_overview()
            elif self.exp_document_tabs.currentIndex() == 2:
                self.company_expenses.reload()
            self._maybe_show_mail_reminder()
        elif index == 5:
            self.load_objects_table()
        elif index == 6:
            self.load_service_categories_table()

    def setup_hours_tab(self):
        layout = QVBoxLayout(self.tab_hours)
        card = QFrame()
        card.setObjectName("card")
        card_layout = QFormLayout(card)
        self.hours_form_layout = card_layout
        card_layout.setSpacing(8)

        self.date_input = create_date_field(QDate.currentDate().toString("yyyy-MM-dd"))
        self.emp_cb = QComboBox()
        self.comp_cb = QComboBox()
        self.load_companies_into_combobox(self.comp_cb)

        self.record_type_cb = QComboBox()
        for record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB, *ABSENCE_TYPES):
            self.record_type_cb.addItem(record_type_label(record_type), record_type)
        
        self.obj_cb = QComboBox()
        self.load_objects_for_company(self.comp_cb.currentText(), self.obj_cb, RECORD_TYPE_WORK)
        self.comp_cb.currentTextChanged.connect(self.reload_input_objects)
        self.record_type_cb.currentIndexChanged.connect(self.reload_input_objects)

        self.hours_input = QLineEdit("8.0")
        self.hours_input.setMaximumWidth(140)
        self.rate_input = QLineEdit()
        self.rate_input.setMaximumWidth(220)
        self.rate_input.setPlaceholderText("Автоматически из договора / справочника")
        self.rate_input.setToolTip("Оставьте пустым для автоматической цены. Введённая цена сохраняется как ручная.")
        self.trans_input = QCheckBox("Учитывать поездку")
        self.comment_input = QLineEdit()
        self.comment_input.setPlaceholderText("Описание выполненных работ...")
        self.ob_start_time = create_half_hour_time_field("16:00")
        self.ob_end_time = create_half_hour_time_field("23:00")
        self.ob_preview_lbl = QLabel("Введите интервал для расчёта сегментов.")
        self.ob_preview_lbl.setWordWrap(True)

        card_layout.addRow("Дата (ГГГГ-ММ-ДД):", self.date_input)
        card_layout.addRow("Сотрудник:", self.emp_cb)
        card_layout.addRow("Фирма:", self.comp_cb)
        card_layout.addRow("Тип записи:", self.record_type_cb)
        card_layout.addRow("Объект:", self.obj_cb)
        self.record_type_status_lbl = QLabel("")
        self.record_type_status_lbl.setWordWrap(True)
        card_layout.addRow(self.record_type_status_lbl)
        card_layout.addRow("Часы:", self.hours_input)
        new_time_row = QHBoxLayout()
        new_time_button = QPushButton("Начало, конец, перерывы и режим…")
        new_time_button.clicked.connect(self.prepare_new_time_facts)
        new_time_row.addWidget(new_time_button)
        clear_time_button = QPushButton("Только часы")
        clear_time_button.clicked.connect(self.clear_new_time_facts)
        new_time_row.addWidget(clear_time_button)
        card_layout.addRow(new_time_row)
        self.new_time_status = QLabel("Только часы; фактические интервалы не заданы.")
        card_layout.addRow(self.new_time_status)
        self._work_time_widgets = (new_time_button, clear_time_button, self.new_time_status)
        card_layout.addRow("Клиентская ставка (SEK/ч):", self.rate_input)
        card_layout.addRow("Транспорт:", self.trans_input)
        card_layout.addRow("Описание работ (Журнал):", self.comment_input)
        card_layout.addRow("Время начала:", self.ob_start_time)
        card_layout.addRow("Время окончания:", self.ob_end_time)
        card_layout.addRow("Рассчитанные сегменты:", self.ob_preview_lbl)

        self._ob_form_widgets = (
            self.ob_start_time, self.ob_end_time, self.ob_preview_lbl,
        )
        self._standard_hour_widgets = (self.hours_input,)
        self.record_type_cb.currentIndexChanged.connect(self.update_ob_form_visibility)
        self.date_input.dateChanged.connect(self.refresh_ob_preview)
        self.ob_start_time.currentTextChanged.connect(self.refresh_ob_preview)
        self.ob_end_time.currentTextChanged.connect(self.refresh_ob_preview)
        self.emp_cb.currentTextChanged.connect(self.refresh_ob_preview)
        self.update_ob_form_visibility()

        save_btn = QPushButton("Сохранить смену")
        save_btn.setObjectName("primaryAction")
        save_btn.clicked.connect(self._save_shift_from_dialog)
        cancel_shift_btn = QPushButton("Отмена")
        cancel_shift_btn.setToolTip("Закрыть без сохранения; введённые значения остаются в форме.")
        form_actions = QHBoxLayout()
        form_actions.addWidget(save_btn, 1)
        form_actions.addWidget(cancel_shift_btn)

        # Форма ручного ввода целиком живёт в отдельном окне «Добавить смену»;
        # отмена ничего не записывает, значения сохраняются до следующего открытия.
        self.shift_form_dialog = QDialog(self)
        self.shift_form_dialog.setWindowTitle("Добавить смену")
        self.shift_form_dialog.setMinimumSize(620, 560)
        dialog_layout = QVBoxLayout(self.shift_form_dialog)
        dialog_layout.addWidget(desktop_theme.SectionHeading("hours", self.shift_form_dialog.windowTitle()))
        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_scroll.setFrameShape(QFrame.Shape.NoFrame)
        form_scroll.setWidget(card)
        dialog_layout.addWidget(form_scroll)
        dialog_layout.addLayout(form_actions)
        cancel_shift_btn.clicked.connect(self.shift_form_dialog.reject)

        control_card = QFrame()
        control_card.setObjectName("card")
        control_card.setProperty("smartreportSection", "hours")
        control_card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        c_layout = QVBoxLayout(control_card)
        c_layout.setSpacing(8)

        btn_row = QHBoxLayout()
        add_shift_btn = QPushButton("Добавить смену")
        add_shift_btn.setObjectName("primaryAction")
        add_shift_btn.setToolTip("Открыть форму ручного ввода смены в отдельном окне")
        add_shift_btn.clicked.connect(self.open_add_shift_dialog)
        refresh_shifts_btn = QPushButton("Обновить данные")
        refresh_shifts_btn.setObjectName("secondaryAction")
        refresh_shifts_btn.clicked.connect(self.load_shifts_history)
        
        sync_cloud_btn = QPushButton("Синхронизация с облаком")
        sync_cloud_btn.setObjectName("secondaryAction")
        sync_cloud_btn.clicked.connect(self.sync_with_cloud)

        del_shift_btn = QPushButton("Удалить")
        del_shift_btn.setObjectName("deleteShiftButton")
        del_shift_btn.setToolTip("Удалить выбранную смену")
        del_shift_btn.clicked.connect(self.delete_shift)
        edit_shift_btn = QPushButton("Изменить")
        edit_shift_btn.setObjectName("editShiftButton")
        edit_shift_btn.setToolTip("Изменить выбранную смену")
        edit_shift_btn.clicked.connect(self.edit_shift)
        self.reopen_shift_btn = QPushButton("Вернуть в работу")
        self.reopen_shift_btn.setToolTip("Вернуть только выбранную выставленную смену после подтверждения сервера")
        self.reopen_shift_btn.setVisible(self.can_request_shift_reopen())
        self.reopen_shift_btn.setEnabled(False)
        self.reopen_shift_btn.clicked.connect(self.reopen_selected_shift)

        btn_row.addWidget(add_shift_btn)
        btn_row.addWidget(refresh_shifts_btn)
        btn_row.addWidget(sync_cloud_btn)
        btn_row.addWidget(edit_shift_btn)
        edit_time_btn = QPushButton("Время и режим…")
        edit_time_btn.clicked.connect(lambda: self.edit_time_facts())
        btn_row.addWidget(edit_time_btn)
        btn_row.addWidget(self.reopen_shift_btn)
        btn_row.addStretch()
        btn_row.addWidget(del_shift_btn)
        c_layout.addLayout(btn_row)
        desktop_theme.adapt_box_layout(control_card, btn_row, compact_width=1080)

        filter_layout = QVBoxLayout()
        filter_date_row = QHBoxLayout()
        filter_select_row = QHBoxLayout()
        
        # При запуске журнал показывает текущий календарный месяц по времени Стокгольма;
        # выбранный пользователем период в течение сессии не сбрасывается.
        month_start, month_end = stockholm_month_bounds()
        self.filter_date_from = create_date_field(month_start)
        self.filter_date_from.dateChanged.connect(self._shift_filter_changed)

        self.filter_date_to = create_date_field(month_end)
        self.filter_date_to.dateChanged.connect(self._shift_filter_changed)

        self.filter_emp = QComboBox()
        self.filter_emp.addItem("-- Все сотрудники --")
        self.filter_emp.currentIndexChanged.connect(self._shift_filter_changed)

        self.filter_comp = QComboBox()
        self.filter_comp.addItem("-- Все фирмы --")
        self.filter_comp.currentIndexChanged.connect(self._shift_company_filter_changed)

        self.filter_obj = QComboBox()
        self.filter_obj.addItem("-- Все объекты --")
        self.filter_obj.currentIndexChanged.connect(self._shift_filter_changed)

        self.filter_status = QComboBox()
        self.filter_status.addItems([
            "-- Все статусы --", "В работе", "Часы подтверждены", "Выставлен в счёт",
        ])
        self.filter_status.currentIndexChanged.connect(self._shift_filter_changed)

        filter_date_row.addWidget(QLabel("<b>Период с:</b>"))
        filter_date_row.addWidget(self.filter_date_from, 1)
        filter_date_row.addWidget(QLabel("<b>по:</b>"))
        filter_date_row.addWidget(self.filter_date_to, 1)
        this_month_btn = QPushButton("Этот месяц")
        this_month_btn.setObjectName("shiftsThisMonth")
        this_month_btn.clicked.connect(lambda: self.set_shift_period_month(0))
        last_month_btn = QPushButton("Прошлый месяц")
        last_month_btn.setObjectName("shiftsLastMonth")
        last_month_btn.clicked.connect(lambda: self.set_shift_period_month(-1))
        filter_date_row.addWidget(this_month_btn)
        filter_date_row.addWidget(last_month_btn)

        for filter_combo in (self.filter_emp, self.filter_comp, self.filter_obj, self.filter_status):
            filter_combo.setMinimumContentsLength(9)
            filter_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            filter_select_row.addWidget(filter_combo, 1)

        filter_layout.addLayout(filter_date_row)
        self.shift_period_warning = QLabel(input_safety.PERIOD_WARNING)
        self.shift_period_warning.setWordWrap(True)
        desktop_theme.apply_style(self.shift_period_warning, "color: #f6ad55; font-weight: bold;")
        self.shift_period_warning.setVisible(False)
        filter_layout.addWidget(self.shift_period_warning)
        filter_layout.addLayout(filter_select_row)
        c_layout.addLayout(filter_layout)
        desktop_theme.adapt_box_layout(control_card, filter_date_row, compact_width=650)
        desktop_theme.adapt_box_layout(control_card, filter_select_row, compact_width=880)

        layout.addWidget(control_card)

        journal_header = QWidget()
        journal_row = QHBoxLayout(journal_header)
        journal_row.setContentsMargins(0, 2, 0, 2)
        journal_row.setSpacing(8)
        journal_row.addWidget(QLabel("<b>История смен</b>"))
        for title, background, foreground, detail in (
            ("Часы подтверждены", desktop_theme.SHIFT_CONFIRMED_BG, desktop_theme.SHIFT_CONFIRMED_FG,
             "Клиентская стоимость пока не рассчитана"),
            ("Выставлено в счёт", desktop_theme.SHIFT_INVOICED_BG, desktop_theme.SHIFT_INVOICED_FG,
             "Смена включена в клиентский счёт"),
        ):
            legend = QLabel(title)
            legend.setToolTip(detail)
            desktop_theme.apply_style(
                legend, f"QLabel {{ background-color: {background}; color: {foreground}; "
                        "border-radius: 6px; padding: 4px 8px; font-weight: 600; }",
            )
            journal_row.addWidget(legend, alignment=Qt.AlignmentFlag.AlignLeft)
        journal_row.addStretch()
        layout.addWidget(journal_header)
        desktop_theme.adapt_box_layout(journal_header, journal_row, compact_width=495)
        
        self.table_shifts = QTableWidget(
            stretch_columns=(4, 10),
            column_widths={4: 190, 7: 175, 8: 128, 10: 210, 11: 180},
        )
        self.table_shifts.setMinimumHeight(220)
        headers = [
            "ID", "Дата", "Сотрудник", "Фирма", "Объект", "Тип", "Часы",
            "Детализация / OB", "Ставка клиента\n(SEK/ч)", "Транспорт",
            "Комментарий", "Статус часов / счёта",
        ]
        self.table_shifts.setColumnCount(len(headers))
        self.table_shifts.setHorizontalHeaderLabels(headers)
        self.table_shifts.setColumnHidden(0, True)
        self.table_shifts.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table_shifts.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table_shifts.setAlternatingRowColors(True)
        self.table_shifts.setItemDelegate(desktop_theme.StatusRowDelegate(self.table_shifts))
        self.table_shifts.cellDoubleClicked.connect(lambda *_: self.edit_shift())
        self.table_shifts.itemSelectionChanged.connect(self.update_reopen_shift_action)
        self.table_shifts.currentCellChanged.connect(self.update_reopen_shift_action)
        layout.addWidget(self.table_shifts, 1)
        self.load_shifts_history()

    def open_add_shift_dialog(self, *_):
        """Открывает форму ручного ввода смены; отмена ничего не записывает."""
        self.load_dropdowns(refresh_tables=False)
        self.shift_form_dialog.exec()

    def _save_shift_from_dialog(self, *_):
        if self.save_shift():
            self.shift_form_dialog.accept()

    def set_shift_period_month(self, offset_months):
        start, end = stockholm_month_bounds(offset_months)
        self.filter_date_from.setDate(QDate.fromString(start, "yyyy-MM-dd"))
        self.filter_date_to.setDate(QDate.fromString(end, "yyyy-MM-dd"))
        self.apply_shifts_filters()

    def update_ob_form_visibility(self, *_):
        is_ob = self.record_type_cb.currentData() == RECORD_TYPE_OB
        is_work = self.record_type_cb.currentData() == RECORD_TYPE_WORK
        for widget in self._work_time_widgets:
            widget.setVisible(is_work)
        for widget in self._ob_form_widgets:
            widget.setVisible(is_ob)
            label = self.hours_form_layout.labelForField(widget)
            if label:
                label.setVisible(is_ob)
        for widget in self._standard_hour_widgets:
            widget.setVisible(not is_ob)
            label = self.hours_form_layout.labelForField(widget)
            if label:
                label.setVisible(not is_ob)
        self.refresh_ob_preview()

    def refresh_ob_preview(self, *_):
        if not hasattr(self, "ob_preview_lbl") or self.record_type_cb.currentData() != RECORD_TYPE_OB:
            return
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            base_rate = get_local_employee_ob_base_rate(cursor, self.emp_cb.currentText().strip(), self.date_input.text())
            if not payroll_history.rate_known(cursor, self.emp_cb.currentText().strip(), self.date_input.text(), base_rate):
                self.ob_preview_lbl.setText("В профиле сотрудника не настроена базовая ставка. Попросите администратора обновить профиль.")
                return
            result = calculate_payroll_ob(
                self.date_input.text(),
                self.ob_start_time.currentText(),
                self.ob_end_time.currentText(),
                base_rate,
                self.emp_cb.currentText().strip(), self.comp_cb.currentText(),
                self.obj_cb.currentData() or self.obj_cb.currentText(),
            )
        except (TypeError, ValueError) as error:
            self.ob_preview_lbl.setText(f"Ошибка интервала: {error}")
            return
        finally:
            conn.close()
        category_labels = {
            "weekday_early_morning_unpaid_pending_confirmation": "00:00–07:00 без оплаты до подтверждения договора",
            "weekday_day": "Дневное время",
            "weekday_early_evening": "Ранний вечер",
            "weekday_late_evening_night": "Поздний вечер/ночь",
            "saturday": "Суббота",
            "sunday": "Воскресенье",
        }
        lines = [
            f"{segment['segment_date']} {segment['start_time']}–{segment['end_time']}: "
            f"{category_labels.get(segment['category'], segment['category'])}, "
            f"{segment['hours']:.2f} ч, +{segment['premium_percent']:.0f}%, "
            f"×{segment['multiplier']:.2f}, сумма {segment['amount']:.2f} kr"
            for segment in result["segments"]
        ]
        self.ob_preview_lbl.setText(
            "<br>".join(lines) +
            f"<br><b>Всего: {result['total_hours']:.2f} ч; OB сумма: {result['total_amount']:.2f} kr</b>"
            "<br><small>Начальные тарифы требуют подтверждения по применяемому kollektivavtal.</small>"
        )

    def _shift_company_filter_changed(self, *_):
        if hasattr(self, "filter_obj"):
            conn = get_db_connection()
            try:
                self._refresh_shift_object_filter(conn.cursor())
            finally:
                conn.close()
        self._shift_filter_changed()

    def _shift_filter_changed(self, *_):
        if hasattr(self, "table_shifts"):
            self.load_shifts_history()

    def apply_shifts_filters(self):
        self._shift_filter_changed()

    def _shift_history_query(self, cursor):
        d_from = self.filter_date_from.text().strip()
        d_to = self.filter_date_to.text().strip()
        warning = getattr(self, "shift_period_warning", None)
        if warning is not None:
            warning.setVisible(input_safety.period_reversed(d_from, d_to))

        clauses = ["date >= ?", "date <= ?"]
        params = [d_from, d_to]
        emp_val = self.filter_emp.currentText()
        comp_val = self.filter_comp.currentText()
        obj_sync_id = self.filter_obj.currentData()
        status_val = self.filter_status.currentText()
        if emp_val and emp_val != "-- Все сотрудники --":
            clauses.append("employee = ?")
            params.append(emp_val)
        if comp_val and comp_val != "-- Все фирмы --":
            clauses.append("company = ?")
            params.append(comp_val)
        if obj_sync_id:
            obj = cursor.execute("SELECT * FROM objects WHERE sync_id = ?", (obj_sync_id,)).fetchone()
            if obj is None:
                clauses.append("0")
            else:
                names = sorted(invoice_object_names(cursor, dict(obj)))
                clauses.extend(["company = ?", "object_name IN (" + ",".join("?" for _ in names) + ")"])
                params.extend([obj["company"], *names])
        if status_val == "В работе":
            clauses.append("COALESCE(invoiced, 0) <> 1 AND COALESCE(hours_confirmed, 0) = 0")
        elif status_val == "Часы подтверждены":
            clauses.append("COALESCE(invoiced, 0) <> 1 AND COALESCE(hours_confirmed, 0) <> 0")
        elif status_val == "Выставлен в счёт":
            clauses.append("invoiced = 1")
        return cursor.execute(
            "SELECT * FROM shifts WHERE " + " AND ".join(clauses) + " ORDER BY id DESC LIMIT 200",
            params,
        ).fetchall()

    def reload_input_objects(self, *_):
        record_type = self.record_type_cb.currentData()
        if record_type in SPECIAL_OBJECTS:
            self.record_type_status_lbl.setText(SERVICE_TYPE_DESCRIPTIONS[record_type])
        else:
            self.record_type_status_lbl.clear()
        company = self.comp_cb.currentText()
        if not company:
            self.load_objects_for_company(company, self.obj_cb, record_type)
            return
        if self.load_objects_for_company(company, self.obj_cb, record_type):
            return
        if record_type in SPECIAL_OBJECTS:
            conn = get_db_connection()
            _, error = resolve_special_object(conn.cursor(), company, record_type)
            conn.close()
            QMessageBox.warning(self, "Справочник объекта", error or "Не удалось выбрать справочную запись.")

    def apply_remote_shift(self, cursor, shift):
        sync_id = str(shift.get('sync_id') or shift.get('request_id') or '').strip()
        if not sync_id:
            return

        record_type = shift.get('record_type', shift.get('submission_type', RECORD_TYPE_WORK))
        if record_type == RECORD_TYPE_OB and not ob_schema_ready(cursor):
            raise sqlite3.OperationalError("Для получения OB необходимо выполнить миграцию desktop SQLite с backup")

        cursor.execute("SELECT * FROM shifts WHERE sync_id = ?", (sync_id,))
        local = cursor.fetchone()
        if shift.get('deleted'):
            if shift.get("last_operation_id"):
                cursor.execute(
                    "DELETE FROM shift_sync_outbox WHERE sync_id=? AND operation_id=? AND operation='delete'",
                    (sync_id, shift["last_operation_id"]),
                )
            cursor.execute("UPDATE shift_sync_outbox SET state = 'conflict' WHERE sync_id = ? AND state IN ('pending', 'blocked')", (sync_id,))
            if ob_schema_ready(cursor):
                cursor.execute("DELETE FROM ob_segments WHERE shift_id = ?", (sync_id,))
            if local:
                cursor.execute("DELETE FROM shifts WHERE sync_id = ?", (sync_id,))
            return
        cursor.execute("SELECT operation, payload_json FROM shift_sync_outbox WHERE sync_id = ? AND state = 'blocked' ORDER BY id DESC LIMIT 1", (sync_id,))
        blocked_change = cursor.fetchone()
        if blocked_change:
            blocked_payload = json.loads(blocked_change['payload_json'])
            if blocked_change['operation'] == 'delete' or blocked_payload.get('record_type') != RECORD_TYPE_WORK:
                return
        if not local and shift.get('source') == 'legacy':
            cursor.execute('''
                SELECT * FROM shifts
                WHERE date = ? AND employee = ? AND company = ? AND object_name = ? AND hours = ?
            ''', (shift['date'], shift['employee'], shift['company'], shift['object_name'], shift['hours']))
            candidates = cursor.fetchall()
            if len(candidates) == 1:
                local = candidates[0]
                previous_sync_id = local['sync_id']
                cursor.execute("UPDATE shifts SET sync_id = ?, sync_version = ? WHERE id = ?", (sync_id, shift['version'], local['id']))
                cursor.execute("DELETE FROM shift_sync_outbox WHERE sync_id = ? AND state = 'pending'", (previous_sync_id,))
                cursor.execute("SELECT * FROM shifts WHERE id = ?", (local['id'],))
                local = cursor.fetchone()

        if local and local['entry_type'] != RECORD_TYPE_WORK:
            cursor.execute("SELECT 1 FROM shift_sync_outbox WHERE sync_id = ? AND state = 'blocked' LIMIT 1", (sync_id,))
            if cursor.fetchone():
                return

        remote_version = int(shift.get('version', 1))
        if (local and (local["invoiced"] or shift_hours_confirmed(local))
                and not shift.get("invoiced") and not shift.get("hours_confirmed")
                and remote_version > local["sync_version"]):
            cursor.execute(
                "DELETE FROM shift_sync_outbox WHERE sync_id=? AND operation='delete' AND state='conflict'",
                (sync_id,),
            )
        if local and remote_version > local["sync_version"] and shift.get("last_operation_id"):
            cursor.execute("""DELETE FROM shift_sync_outbox
                WHERE sync_id=? AND operation_id=? AND state='pending'""",
                (sync_id, shift["last_operation_id"]))
            if cursor.rowcount:
                cursor.execute("""UPDATE shift_sync_outbox SET base_version=?
                    WHERE id=(SELECT MIN(id) FROM shift_sync_outbox WHERE sync_id=? AND state='pending')""",
                    (remote_version, sync_id))
                cursor.execute("UPDATE shifts SET sync_version=? WHERE sync_id=?", (remote_version, sync_id))
                cursor.execute("SELECT * FROM shifts WHERE sync_id=?", (sync_id,))
                local = cursor.fetchone()
        cursor.execute("SELECT 1 FROM shift_sync_outbox WHERE sync_id = ? AND state = 'pending' LIMIT 1", (sync_id,))
        has_pending = cursor.fetchone() is not None
        if local and has_pending:
            if remote_version > local['sync_version']:
                cursor.execute("UPDATE shift_sync_outbox SET state = 'conflict' WHERE sync_id = ? AND state = 'pending'", (sync_id,))
            else:
                return

        record_type = shift.get('record_type') or shift.get('submission_type') or RECORD_TYPE_WORK
        if record_type not in (RECORD_TYPE_WORK, RECORD_TYPE_OB, *ABSENCE_TYPES):
            record_type = RECORD_TYPE_REVIEW
        if record_type == RECORD_TYPE_WORK:
            work_rate_cache = float(shift.get('rate', 0.0) or 0.0)
            work_transport_cache = float(shift.get('transport', 0.0) or 0.0)
        elif local:
            if local['entry_type'] == RECORD_TYPE_WORK:
                work_rate_cache = float(local['rate'] or 0.0)
                work_transport_cache = float(local['transport'] or 0.0)
            else:
                work_rate_cache = float(local['work_rate_cache'] or 0.0)
                work_transport_cache = float(local['work_transport_cache'] or 0.0)
        else:
            work_rate_cache = float(shift.get('rate', 0.0) or 0.0)
            work_transport_cache = float(shift.get('transport', 0.0) or 0.0)
        stored_rate = float(shift.get('rate', 0.0) or 0.0) if record_type == RECORD_TYPE_WORK else 0.0
        stored_transport = float(shift.get('transport', 0.0) or 0.0) if record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB) else 0.0
        values = (
            shift['date'], shift['employee'], shift['company'], shift['object_name'], shift['hours'],
            stored_rate, stored_transport, shift.get('comment', ''),
            int(bool(shift.get('invoiced', 0))) if record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB) else 0,
            int(bool(shift.get(
                'hours_confirmed', shift_hours_confirmed(local)
            ))) if record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB) else 0,
            remote_version, record_type, work_rate_cache, work_transport_cache
        )
        needs_type_repair = local and (
            local['entry_type'] != record_type or
            (record_type == RECORD_TYPE_OB and (not local['start_time'] or not local['end_time']))
        )
        if local and remote_version <= local['sync_version'] and not needs_type_repair:
            # Push ACK may arrive before the canonical server price is pulled.
            local_quote = json.loads(local["customer_pricing"]) if local["customer_pricing"] else {}
            if (remote_version == local["sync_version"] and not has_pending
                    and not local["invoiced"] and not shift.get("invoiced")
                    and shift.get("customer_pricing") and (
                        local_quote.get("source") == NEW_SHIFT_PRICE_SOURCE
                        or (not local_quote and not local["rate"]))
                    and all(local[key] == shift.get(key) for key in ("date", "company", "object_name"))):
                store_pricing(cursor, "shifts", sync_id, shift["customer_pricing"], from_sync=True)
            return
        if ob_schema_ready(cursor):
            start_t = shift.get("start_time") if record_type == RECORD_TYPE_OB else None
            end_t = shift.get("end_time") if record_type == RECORD_TYPE_OB else None
            base_r = shift.get("ob_base_rate") if record_type == RECORD_TYPE_OB else None
            ob_values = (start_t, end_t, base_r)
            if local:
                cursor.execute('''
                    UPDATE shifts SET date = ?, employee = ?, company = ?, object_name = ?, hours = ?,
                        rate = ?, transport = ?, comment = ?, invoiced = ?, hours_confirmed = ?,
                        sync_version = ?, entry_type = ?,
                        work_rate_cache = ?, work_transport_cache = ?, start_time = ?, end_time = ?, ob_base_rate = ?
                    WHERE sync_id = ?
                ''', values + ob_values + (sync_id,))
            else:
                cursor.execute('''
                    INSERT INTO shifts
                        (date, employee, company, object_name, hours, rate, transport, comment, invoiced, hours_confirmed,
                         sync_id, sync_version, entry_type, work_rate_cache, work_transport_cache,
                         start_time, end_time, ob_base_rate)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', values[:-4] + (sync_id, remote_version, record_type, work_rate_cache, work_transport_cache) + ob_values)
        elif local:
            cursor.execute('''
                UPDATE shifts SET date = ?, employee = ?, company = ?, object_name = ?, hours = ?,
                    rate = ?, transport = ?, comment = ?, invoiced = ?, hours_confirmed = ?,
                    sync_version = ?, entry_type = ?,
                    work_rate_cache = ?, work_transport_cache = ?
                WHERE sync_id = ?
            ''', values + (sync_id,))
        else:
            cursor.execute('''
                INSERT INTO shifts
                    (date, employee, company, object_name, hours, rate, transport, comment, invoiced, hours_confirmed,
                     sync_id, sync_version, entry_type, work_rate_cache, work_transport_cache)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', values[:-4] + (sync_id, remote_version, record_type, work_rate_cache, work_transport_cache))
        if "time_facts" in shift:
            ensure_pricing_schema(cursor, "shifts")
            customer_intervals.store_time(cursor, "shifts", sync_id, shift["time_facts"], from_sync=True, previous_row=local)
        if "customer_pricing" in shift:
            ensure_pricing_schema(cursor, "shifts")
            store_pricing(cursor, "shifts", sync_id, shift["customer_pricing"], from_sync=True)
        if record_type == RECORD_TYPE_OB:
            segments = shift.get("ob_segments")
            if segments and segments != get_ob_segments(cursor, sync_id):
                replace_ob_segments(cursor, sync_id, segments)
            elif not segments and shift.get("start_time") and shift.get("end_time"):
                base_rate = float(shift.get("ob_base_rate") or 0.0)
                if base_rate <= 0:
                    try:
                        base_rate = get_local_employee_ob_base_rate(cursor, shift["employee"])
                    except Exception:
                        base_rate = 0.0
                try:
                    ob_result = calculate_work_interval(
                        shift["date"], shift["start_time"], shift["end_time"], base_rate
                    )
                    replace_ob_segments(cursor, sync_id, ob_result["segments"])
                except Exception as ex:
                    logger.warning(f"Не удалось рассчитать OB сегменты для смены {sync_id}: {ex}")
        elif ob_schema_ready(cursor):
            cursor.execute("DELETE FROM ob_segments WHERE shift_id = ?", (sync_id,))

    def queue_expense_document_operation(
        self, client_id, operation, payload, server_document_id=None,
        server_version=None, attachment_paths=None, *, conflict_revision=None,
    ):
        if operation not in {"upsert", "delete"}:
            raise ValueError("Недопустимая операция расходного документа.")
        timestamp = datetime.now(timezone.utc).isoformat()
        conn = get_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT server_document_id, server_version, revision, attachment_paths_json, state, operation "
                "FROM expense_document_outbox WHERE client_id = ?",
                (client_id,),
            ).fetchone()
            if conflict_revision is not None and (
                not existing or existing["state"] != "conflict" or existing["operation"] != "upsert"
                or existing["revision"] != conflict_revision
                or existing["server_document_id"] != server_document_id
            ):
                raise ValueError("Очередь передачи изменилась. Откройте актуальное распределение.")
            revision = int(existing["revision"] or 0) + 1 if existing else 1
            if server_document_id is None and existing:
                server_document_id = existing["server_document_id"]
            if server_version is None and existing:
                server_version = existing["server_version"]
            if attachment_paths is None and existing:
                attachment_paths_json = existing["attachment_paths_json"]
            else:
                attachment_paths_json = json.dumps(
                    [str(Path(path).resolve()) for path in (attachment_paths or [])],
                    ensure_ascii=False,
                )
            conn.execute("""
                INSERT INTO expense_document_outbox (
                    client_id, operation, server_document_id, server_version, revision, payload_json,
                    attachment_paths_json, state, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET
                    operation = excluded.operation,
                    server_document_id = excluded.server_document_id,
                    server_version = excluded.server_version,
                    revision = excluded.revision,
                    payload_json = excluded.payload_json,
                    attachment_paths_json = excluded.attachment_paths_json,
                    state = 'pending', last_error = NULL, updated_at = excluded.updated_at
            """, (
                client_id, operation, server_document_id, server_version, revision,
                json.dumps(payload, ensure_ascii=False), attachment_paths_json,
                timestamp, timestamp,
            ))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return revision

    def _sync_expense_document_outbox(self, session=None):
        http_request = session.request if session is not None else requests.request
        conn = get_db_connection()
        # Прежние версии пометили дубль с удалённой записью как конфликт; сервер теперь отвечает deleted_original.
        conn.execute("""
            UPDATE expense_document_outbox SET state = 'pending', last_error = NULL
            WHERE state = 'conflict' AND operation = 'upsert' AND server_document_id IS NULL
              AND last_error LIKE 'Такая фактура уже есть в архиве%'
        """)
        conn.commit()
        rows = conn.execute("""
            SELECT client_id, operation, server_document_id, server_version, revision,
                   payload_json, attachment_paths_json
            FROM expense_document_outbox
            WHERE state = 'pending'
            ORDER BY updated_at, client_id
        """).fetchall()
        conn.close()
        if rows:
            required_features = {
                "client_id", "soft_delete", "attachments",
                "nullable_company_allocations", "versioned_updates",
            }
            if any(json.loads(row["payload_json"]).get("order_proposals") for row in rows):
                required_features.update({"order_proposals", "supplier_project_code_links"})
            if any(json.loads(row["payload_json"]).get("allocation_basis") == "net" for row in rows):
                required_features.add("net_allocations_v1")
            if any("due_date" in json.loads(row["payload_json"]) for row in rows):
                required_features.add("due_date_v1")
            if any("payment_reference" in json.loads(row["payload_json"]) for row in rows):
                required_features.add("payment_reference_v1")
            if any(json.loads(row["payload_json"]).get("usage") == "object_cost" for row in rows):
                required_features.add("object_costs_v1")
            if any(json.loads(row["payload_json"]).get("requires_incoming_preservation_v1") for row in rows):
                required_features.add("incoming_review_preservation_v1")
            if any(json.loads(row["payload_json"]).get("usage") == "object_cost"
                   and len(json.loads(row["payload_json"]).get("allocations") or []) > 1 for row in rows):
                required_features.add("object_cost_allocations_v1")
            if any(
                any("expense_category_source" in allocation
                    for allocation in json.loads(row["payload_json"]).get("allocations") or [])
                for row in rows
            ):
                required_features.add("allocation_categories_v1")
            if any(
                "supporting_document_ids" in json.loads(row["payload_json"])
                for row in rows
            ):
                required_features.add("expense_support_links_v1")
            try:
                capability_response = http_request(
                    "GET",
                    f"{CLOUD_URL.rstrip('/')}/api/expense-documents/capabilities",
                    headers=sync_headers(), timeout=5,
                )
                from sync_dataset import file_dataset, require_response_dataset
                require_response_dataset(capability_response, file_dataset(DB_FILE))
                capability_payload = capability_response.json()
                supported = (
                    capability_response.status_code == 200
                    and capability_payload.get("ok") is True
                    and int(capability_payload.get("api_version", 0)) >= 2
                    and required_features.issubset(set(capability_payload.get("features", [])))
                )
                missing_features = sorted(
                    required_features - set(capability_payload.get("features", []))
                )
                capability_error = (
                    "Сервер расходов старый или не поддерживает необходимые возможности "
                    f"(API {capability_payload.get('api_version', 0)}; "
                    f"не хватает: {', '.join(missing_features) or 'API v2'}); "
                    "локальная очередь сохранена."
                )
            except Exception as error:
                supported = False
                capability_error = (
                    "Сервер расходов недоступен; локальная очередь сохранена: "
                    f"{type(error).__name__}: {error}"
                )
            if not supported:
                error_conn = get_db_connection()
                try:
                    error_conn.execute("""
                        UPDATE expense_document_outbox
                        SET last_error = ?, updated_at = ?
                        WHERE state = 'pending'
                    """, (capability_error[:1000], datetime.now(timezone.utc).isoformat()))
                    error_conn.commit()
                finally:
                    error_conn.close()
                return {"synced": 0, "conflicts": 0, "blocked": len(rows)}
        synced = conflicts = cleanup_warnings = 0
        for queued in rows:
            client_id = queued["client_id"]
            revision = int(queued["revision"])
            payload = json.loads(queued["payload_json"])
            payload["client_id"] = client_id
            if queued["server_version"] is not None:
                payload["expected_version"] = int(queued["server_version"])
            request_files = []
            opened_files = []
            required_attachment_hashes = set(payload.get("required_attachment_sha256") or [])
            try:
                if queued["operation"] == "delete":
                    method = "DELETE"
                    endpoint = (
                        f"/api/expense-documents/{int(queued['server_document_id'])}"
                        if queued["server_document_id"] is not None
                        else f"/api/expense-documents/by-client/{client_id}"
                    )
                    data = None
                    files = None
                else:
                    method = "PUT" if queued["server_document_id"] is not None else "POST"
                    endpoint = (
                        f"/api/expense-documents/{int(queued['server_document_id'])}"
                        if queued["server_document_id"] is not None
                        else "/api/expense-documents"
                    )
                    attachment_paths = json.loads(queued["attachment_paths_json"] or "[]")
                    for attachment_path in attachment_paths:
                        path = Path(attachment_path)
                        if not path.is_file():
                            raise FileNotFoundError(f"Вложение расхода не найдено: {path.name}")
                        required_attachment_hashes.add(sha256_file(path))
                        stream = path.open("rb")
                        opened_files.append(stream)
                        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                        request_files.append(("originals", (path.name, stream, mime_type)))
                    files = request_files or None
                    data = {"payload": json.dumps(payload, ensure_ascii=False)} if files else None

                try:
                    response = http_request(
                        method,
                        f"{CLOUD_URL.rstrip('/')}{endpoint}",
                        headers=sync_headers(),
                        json=payload if data is None else None,
                        data=data,
                        files=files,
                        timeout=30,
                    )
                finally:
                    for stream in opened_files:
                        stream.close()
                try:
                    result = response.json()
                except ValueError:
                    result = {}
                if not isinstance(result, dict):
                    raise ValueError("Некорректный ACK сервера; очередь и оригиналы сохранены для повтора.")
                status_code = int(response.status_code)
                if not 200 <= status_code < 300 or result.get("ok") is not True:
                    if (status_code == 409 and result.get("code") == "deleted_original"
                            and queued["operation"] == "upsert"
                            and payload.get("verification_status") != "confirmed"
                            and result.get("existing_client_id") and type(result.get("existing_document_id")) is int
                            and type(result.get("current_version")) is int):
                        restored_row = requeue_expense_document_restore(queued, payload, result)
                        if restored_row is not None:
                            if getattr(self, "_selected_expense_identity", None) == (
                                    "expense-client", queued["client_id"]):
                                self._selected_expense_identity = self._expense_document_identity(
                                    restored_row
                                )
                                self._selected_expense_document_snapshot = dict(restored_row)
                            rows.append(restored_row)
                            continue
                    error = str(result.get("error") or f"Сервер вернул HTTP {status_code}.")
                    conflict = status_code in (400, 404, 409, 410, 422)
                    error_conn = get_db_connection()
                    try:
                        error_conn.execute("""
                            UPDATE expense_document_outbox
                            SET state = ?, server_version = COALESCE(?, server_version),
                                last_error = ?, updated_at = ?
                            WHERE client_id = ? AND revision = ?
                        """, (
                            "conflict" if conflict else "pending",
                            result.get("current_version"), error,
                            datetime.now(timezone.utc).isoformat(), client_id, revision,
                        ))
                        error_conn.commit()
                    finally:
                        error_conn.close()
                    conflicts += int(conflict)
                    continue

                remote_document = result.get("document") or {}
                if not isinstance(remote_document, dict):
                    raise ValueError("Сервер не подтвердил документ; очередь и оригиналы сохранены.")
                remote_id = remote_document.get("id")
                if queued["operation"] != "delete" and (
                    type(remote_id) is not int or remote_id <= 0
                    or remote_document.get("client_id") != client_id
                    or type(remote_document.get("sync_version")) is not int
                    or remote_document["sync_version"] <= 0
                    or queued["server_document_id"] is not None and remote_id != int(queued["server_document_id"])
                    or queued["server_version"] is not None and remote_document["sync_version"] <= int(queued["server_version"])
                ):
                    raise ValueError("Сервер не подтвердил идентификатор документа; оригинал и очередь сохранены для повтора.")
                if queued["operation"] != "delete" and required_attachment_hashes:
                    attachments = remote_document.get("attachments")
                    if not isinstance(attachments, list):
                        raise ValueError("В ACK отсутствует список обязательных вложений; очередь и оригиналы сохранены.")
                    confirmed_hashes = {item.get("sha256") for item in attachments
                                        if isinstance(item, dict) and item.get("has_original") is True
                                        and isinstance(item.get("sha256"), str)}
                    if (remote_document.get("has_original") is not True
                            or not required_attachment_hashes.issubset(confirmed_hashes)):
                        raise ValueError("ACK не подтверждает сохранение всех обязательных вложений по SHA-256; очередь и оригиналы сохранены.")
                if queued["operation"] != "delete" and "due_date" in payload:
                    expected_due = (datetime.strptime(str(payload["due_date"]), "%Y-%m-%d").strftime("%Y-%m-%d")
                                    if payload.get("due_date") else None)
                    if remote_document.get("due_date") != expected_due or remote_document.get("due_date_kind") != payload.get("due_date_kind", "manual" if expected_due else "absent"):
                        raise ValueError("ACK не подтвердил сохранение срока оплаты и его источника; очередь сохранена.")
                if queued["operation"] != "delete" and "payment_reference" in payload:
                    expected_reference = str(payload.get("payment_reference") or "").strip() or None
                    if remote_document.get("payment_reference") != expected_reference:
                        raise ValueError("ACK не подтвердил сохранение OCR/reference; очередь и оригинал сохранены.")
                if queued["operation"] != "delete" and payload.get("allocation_basis") == "net":
                    for key in ("amount_due", "rounding_amount"):
                        if decimal_text(parse_invoice_money(remote_document.get(key))) != decimal_text(parse_invoice_money(payload.get(key))):
                            raise ValueError(f"ACK не подтвердил {key}; очередь и оригинал сохранены.")
                ack_conn = get_db_connection()
                try:
                    ack_conn.execute("BEGIN IMMEDIATE")
                    current = ack_conn.execute(
                        "SELECT revision FROM expense_document_outbox WHERE client_id = ?",
                        (client_id,),
                    ).fetchone()
                    if current and int(current["revision"]) == revision:
                        ack_conn.execute(
                            "DELETE FROM expense_document_outbox WHERE client_id = ? AND revision = ?",
                            (client_id, revision),
                        )
                        paths_to_remove = json.loads(queued["attachment_paths_json"] or "[]")
                    else:
                        ack_conn.execute("""
                            UPDATE expense_document_outbox
                            SET server_document_id = COALESCE(?, server_document_id),
                                server_version = COALESCE(?, server_version),
                                updated_at = ?
                            WHERE client_id = ?
                        """, (
                            remote_id, remote_document.get("sync_version"),
                            datetime.now(timezone.utc).isoformat(), client_id,
                        ))
                        paths_to_remove = []
                    ack_conn.commit()
                except Exception:
                    ack_conn.rollback()
                    raise
                finally:
                    ack_conn.close()
                synced += 1
                for path in paths_to_remove:
                    try:
                        Path(path).unlink(missing_ok=True)
                    except OSError as error:
                        cleanup_warnings += 1
                        logging.warning("Документ %s подтверждён сервером; временный оригинал не удалён: %s", client_id, error)
            except (requests.RequestException, OSError, ValueError) as error:
                error_conn = get_db_connection()
                try:
                    error_conn.execute("""
                        UPDATE expense_document_outbox SET last_error = ?, updated_at = ?
                        WHERE client_id = ? AND revision = ? AND state = 'pending'
                    """, (
                        str(error)[:1000], datetime.now(timezone.utc).isoformat(),
                        client_id, revision,
                    ))
                    error_conn.commit()
                finally:
                    error_conn.close()
            finally:
                for stream in opened_files:
                    stream.close()
        result = {"synced": synced, "conflicts": conflicts}
        if cleanup_warnings:
            result["cleanup_warnings"] = cleanup_warnings
        return result

    def perform_sync_logic(self):
        if ISOLATED_CANDIDATE or ASSISTANT_CANDIDATE:
            raise RuntimeError("Синхронизация отключена в изолированном кандидате.")
        session = getattr(self, "_sync_http_session", None)
        if session is None:
            session = requests.Session()
            self._sync_http_session = session
        shift_data_changed = False
        catalog_data_changed = False
        expense_data_changed = False
        capabilities = ensure_sync_dataset(session=session)
        headers = sync_headers()
        downloaded_ids = []
        typed_sync_supported = False
        vacation_sync_supported = False
        holiday_sync_supported = False
        unpaid_leave_sync_supported = False
        ob_sync_supported = False
        capability_data = {}
        schema_conn = get_db_connection()
        local_ob_enabled = ob_schema_ready(schema_conn.cursor())
        schema_conn.close()
        try:
            if capabilities is None:
                capabilities = session.get(
                    f"{CLOUD_URL}/sync/capabilities", headers=headers, timeout=4
                )
            if getattr(capabilities, 'status_code', None) == 200:
                capability_data = capabilities.json()
                self._profile_available = capability_data.get("desktop_profile") == 1
                submission_types = set(capability_data.get('submission_types', []))
                typed_sync_supported = (
                    {RECORD_TYPE_WORK, RECORD_TYPE_ATF, RECORD_TYPE_SICK}.issubset(submission_types)
                    and capability_data.get('typed_tombstones') is True
                )
                vacation_sync_supported = (
                    RECORD_TYPE_VACATION in submission_types
                    and capability_data.get('typed_tombstones') is True
                )
                holiday_sync_supported = (
                    RECORD_TYPE_HOLIDAY in submission_types
                    and capability_data.get('typed_tombstones') is True
                )
                unpaid_leave_sync_supported = (
                    RECORD_TYPE_UNPAID_LEAVE in submission_types
                    and capability_data.get('typed_tombstones') is True
                )
                ob_sync_supported = (
                    "ob" in set(capability_data.get('submission_types', []))
                    and capability_data.get('typed_tombstones') is True
                )
        except Exception:
            typed_sync_supported = False
            vacation_sync_supported = False
            holiday_sync_supported = False
            unpaid_leave_sync_supported = False
            ob_sync_supported = False

        response = session.get(f"{CLOUD_URL}/get-unsynced", headers=headers, timeout=4)
        response.raise_for_status()
        downloaded = response.json().get('shifts', [])
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            changes_before = conn.total_changes
            for shift in downloaded:
                remote_type = shift.get('record_type', shift.get('submission_type', RECORD_TYPE_WORK))
                if remote_type == RECORD_TYPE_OB and not local_ob_enabled:
                    continue
                self.apply_remote_shift(cursor, shift)
                downloaded_ids.append(shift['id'])
            shift_data_changed = conn.total_changes > changes_before
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        if downloaded_ids:
            acknowledged = session.post(
                f"{CLOUD_URL}/mark-synced", headers=headers, json={"ids": downloaded_ids}, timeout=4
            )
            acknowledged.raise_for_status()

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM shift_sync_state WHERE name = 'cursor'")
        current_cursor = cursor.fetchone()[0]
        conn.close()

        manual_requested = bool(getattr(self, '__dict__', {}).get('_manual_sync_requested', False))
        # Older clients safely stored unknown types as "review". Replay those records
        # once after the upgrade so confirmed server types are restored.
        conn = get_db_connection()
        try:
            legacy_leave = unpaid_leave_sync_supported and conn.execute(
                "SELECT 1 FROM shifts WHERE entry_type=? AND object_name=? LIMIT 1",
                (RECORD_TYPE_REVIEW, UNPAID_LEAVE_NAME),
            ).fetchone()
        finally:
            conn.close()
        pull_since = 0 if manual_requested or legacy_leave else current_cursor
        response = session.get(
            f"{CLOUD_URL}/sync/pull", headers=headers, params={"since": pull_since}, timeout=4
        )
        response.raise_for_status()
        pulled = response.json()
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            changes_before = conn.total_changes
            cache_terms(cursor, pulled.get("customer_terms", []))
            blocked_ob_sequences = []
            for shift in pulled.get('changes', []):
                remote_type = shift.get('record_type', shift.get('submission_type', RECORD_TYPE_WORK))
                if remote_type == RECORD_TYPE_OB and not local_ob_enabled:
                    blocked_ob_sequences.append(int(shift.get('change_seq', current_cursor + 1)))
                    continue
                self.apply_remote_shift(cursor, shift)
            shift_data_changed = (
                shift_data_changed or conn.total_changes > changes_before
            )
            next_cursor = pulled.get('cursor', current_cursor)
            if blocked_ob_sequences:
                next_cursor = max(current_cursor, min(blocked_ob_sequences) - 1)
            cursor.execute("UPDATE shift_sync_state SET value = ? WHERE name = 'cursor'", (next_cursor,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        optional_types = {
            RECORD_TYPE_OB: ob_sync_supported,
            RECORD_TYPE_VACATION: vacation_sync_supported,
            RECORD_TYPE_HOLIDAY: holiday_sync_supported,
            RECORD_TYPE_UNPAID_LEAVE: unpaid_leave_sync_supported,
        }
        unsupported = {kind for kind, supported in optional_types.items() if not supported}
        for outbox_row in cursor.execute(
            "SELECT id, payload_json FROM shift_sync_outbox WHERE state = 'pending'"
        ).fetchall():
            if json.loads(outbox_row['payload_json']).get('record_type') in unsupported:
                cursor.execute("UPDATE shift_sync_outbox SET state='blocked' WHERE id=?", (outbox_row['id'],))
        allowed_types = {kind for kind, supported in optional_types.items() if supported}
        if typed_sync_supported:
            allowed_types.update((RECORD_TYPE_WORK, RECORD_TYPE_ATF, RECORD_TYPE_SICK))
        if allowed_types:
            compact_blocked_shift_operations(cursor, allowed_types)
        cursor.execute('''
            SELECT o.operation_id, o.sync_id, o.operation, o.base_version, o.payload_json
            FROM shift_sync_outbox o
            WHERE o.state = 'pending'
            ORDER BY o.id
        ''')
        pending_rows = cursor.fetchall()
        conn.commit()
        conn.close()
        changes = []
        seen_sync_ids = set()
        for row in pending_rows:
            if row['sync_id'] in seen_sync_ids:
                continue
            seen_sync_ids.add(row['sync_id'])
            changes.append({
                "operation_id": row['operation_id'], "sync_id": row['sync_id'],
                "operation": row['operation'], "base_version": row['base_version'],
                "shift": json.loads(row['payload_json'])
            })

        conflicts = 0
        sync_conflict_reasons = {}
        if changes:
            if any(
                (json.loads(change["shift"]["customer_pricing"]) if isinstance(change["shift"].get("customer_pricing"), str)
                 else change["shift"].get("customer_pricing") or {}).get("fixed")
                for change in changes
            ) and not capability_data.get("fixed_pricing"):
                raise ValueError("Сервер не поддерживает Fast pris. Обновите сервер; локальные подтверждения сохранены.")
            pushed = session.post(
                f"{CLOUD_URL}/sync/push", headers=headers, json={"changes": changes}, timeout=4
            )
            raise_for_sync_response(pushed)
            results = {result['operation_id']: result for result in pushed.json().get('results', [])}
            conn = get_db_connection()
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                changes_before = conn.total_changes
                for change in changes:
                    result = results.get(change['operation_id'], {})
                    if result.get('ok'):
                        version = int(result.get('version', change['base_version'] + 1))
                        if change["operation"] == "delete":
                            if ob_schema_ready(cursor):
                                cursor.execute("DELETE FROM ob_segments WHERE shift_id=?", (change["sync_id"],))
                            cursor.execute("DELETE FROM shifts WHERE sync_id=?", (change["sync_id"],))
                        else:
                            cursor.execute("UPDATE shifts SET sync_version = ? WHERE sync_id = ?", (version, change['sync_id']))
                        cursor.execute("DELETE FROM shift_sync_outbox WHERE operation_id = ?", (change['operation_id'],))
                        cursor.execute('''
                            UPDATE shift_sync_outbox SET base_version = ?
                            WHERE sync_id = ? AND state = 'pending'
                            AND id = (SELECT MIN(id) FROM shift_sync_outbox WHERE sync_id = ? AND state = 'pending')
                        ''', (version, change['sync_id'], change['sync_id']))
                    elif result.get('conflict'):
                        conflicts += 1
                        reason_labels = {
                            "operation_id_reused": "operation_id смены повторно использован с другими данными",
                            "deleted": "смена уже удалена на сервере",
                            "stale_version": "на сервере есть более новая версия смены",
                            "missing_record": "серверная смена отсутствует для указанной версии",
                            "invoiced": "выставленная запись защищена; сначала верните её в работу",
                        }
                        reason = reason_labels.get(
                            result.get("reason"), "сервер отклонил изменение смены"
                        )
                        sync_conflict_reasons[reason] = sync_conflict_reasons.get(reason, 0) + 1
                        cursor.execute("UPDATE shift_sync_outbox SET state = 'conflict' WHERE operation_id = ?", (change['operation_id'],))
                        if change["operation"] == "delete" and result.get("current"):
                            self.apply_remote_shift(cursor, result["current"])
                shift_data_changed = (
                    shift_data_changed or conn.total_changes > changes_before
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        catalog_response = session.get(
            f"{CLOUD_URL}/api/expense-objects?include_inactive=1&include_service_categories=1&include_unpaid_leave=1",
            headers=headers,
            timeout=4,
        )
        catalog_response.raise_for_status()
        catalog_result = catalog_response.json()
        if not isinstance(catalog_result, dict) or catalog_result.get("ok") is not True:
            raise RuntimeError("Сервер не вернул справочник объектов для синхронизации.")
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            changes_before = conn.total_changes
            catalog_stats = merge_server_object_catalog(cursor, catalog_result.get("objects"))
            catalog_data_changed = conn.total_changes > changes_before
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        conflicts += catalog_stats["conflicts"]
        for reason, count in catalog_stats["conflict_reasons"].items():
            sync_conflict_reasons[reason] = sync_conflict_reasons.get(reason, 0) + count

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT name, COALESCE(salary_rate, 0.0) AS salary_rate, is_active FROM employees ORDER BY name")
        employees = [
            {
                "name": row["name"],
                "salary_rate": float(row["salary_rate"]),
                "is_active": int(row["is_active"]),
            }
            for row in cursor.fetchall()
        ]
        cursor.execute("SELECT operation_id, employee_name, employee_key, revision FROM employee_sync_outbox ORDER BY created_at, operation_id")
        deleted_employees = [
            {
                "operation_id": row["operation_id"], "name": row["employee_name"],
                "employee_key": row["employee_key"] or employee_sync_key(row["employee_name"]),
                "revision": int(row["revision"] or 0),
            }
            for row in cursor.fetchall()
        ]
        cursor.execute("SELECT operation_id, employee_name, employee_key, salary_rate, revision FROM employee_restore_outbox ORDER BY created_at, operation_id")
        restored_employees = [
            {
                "operation_id": row["operation_id"], "name": row["employee_name"],
                "employee_key": row["employee_key"],
                "salary_rate": float(row["salary_rate"]) if row["salary_rate"] is not None else None,
                "revision": int(row["revision"] or 0),
            }
            for row in cursor.fetchall()
        ]
        cursor.execute("SELECT name FROM companies ORDER BY name")
        companies = [row[0] for row in cursor.fetchall()]
        cursor.execute("SELECT operation_id, payload_json FROM object_sync_outbox ORDER BY id")
        object_events = [json.loads(row["payload_json"]) for row in cursor.fetchall()]
        profile_admin_sync = (capability_data.get("desktop_profile") == 1 and headers.get("Authorization")
                              and desktop_auth.current_user().get("role") == "admin")
        if profile_admin_sync:
            import profile_employee_sync
            employees = profile_employee_sync.pending(cursor, employees)
        conn.close()
        metadata_payload = {
            "employees": employees, "deleted_employees": deleted_employees,
            "restored_employees": restored_employees,
            "companies": companies, "objects": [], "object_events": object_events, "shifts": [],
        }
        if self.__dict__.get("_manual_sync_requested", False):
            print(
                f"[SYNC] POST {CLOUD_URL}/sync-desktop-data employees="
                f"{json.dumps(employees, ensure_ascii=False)}",
                flush=True,
            )
        metadata_response = session.post(
            f"{CLOUD_URL}/sync-desktop-data", headers=headers,
            json=metadata_payload, timeout=4
        )
        try:
            metadata_response.raise_for_status()
        except requests.HTTPError as error:
            try:
                reason = metadata_response.json().get("error")
            except (ValueError, AttributeError):
                reason = None
            raise RuntimeError(f"Сервер отклонил изменение справочника: {reason or error}") from error
        metadata_result = metadata_response.json()
        if not isinstance(metadata_result, dict) or metadata_result.get("ok") is not True:
            raise RuntimeError("Сервер не подтвердил синхронизацию справочников.")
        if profile_admin_sync and employees:
            from contextlib import closing
            with closing(get_db_connection()) as ack_db, ack_db:
                ack_db.executemany("UPDATE desktop_employee_baseline SET snapshot=? WHERE name=?",
                                   [(json.dumps(profile_employee_sync.values(e)), e["name"]) for e in employees])
        expected_delete_ids = {item["operation_id"] for item in deleted_employees}
        acknowledged_delete_ids = set(metadata_result.get("deleted_employee_operations", []))
        if not expected_delete_ids.issubset(acknowledged_delete_ids):
            raise RuntimeError("Сервер не подтвердил удаление сотрудника; удаление оставлено в очереди.")
        expected_restore_ids = {item["operation_id"] for item in restored_employees}
        acknowledged_restore_ids = set(metadata_result.get("restored_employee_operations", []))
        if not expected_restore_ids.issubset(acknowledged_restore_ids):
            raise RuntimeError("Сервер не подтвердил восстановление сотрудника; операция оставлена в очереди.")
        employee_events = [*restored_employees, *deleted_employees]
        employee_event_results = metadata_result.get("employee_event_results", [])
        if not isinstance(employee_event_results, list):
            raise RuntimeError("Ответ сервера по событиям сотрудников имеет неверный формат.")
        employee_results_by_id = {
            item.get("operation_id"): item
            for item in employee_event_results if isinstance(item, dict)
        }
        expected_employee_ids = {item["operation_id"] for item in employee_events}
        if not expected_employee_ids.issubset(employee_results_by_id):
            raise RuntimeError("Сервер не подтвердил состояние сотрудника; события оставлены в очереди.")
        if employee_events:
            conn = get_db_connection()
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                changes_before = conn.total_changes
                for event in employee_events:
                    result = employee_results_by_id[event["operation_id"]]
                    if result.get("stale") and not result.get("equivalent"):
                        conflicts += 1
                        reason = "revision сотрудника на сервере опережает локальную"
                        sync_conflict_reasons[reason] = sync_conflict_reasons.get(reason, 0) + 1
                    apply_employee_sync_ack(cursor, event, result)
                    if event in restored_employees:
                        cursor.execute(
                            "DELETE FROM employee_restore_outbox WHERE operation_id = ? AND employee_key = ?",
                            (event["operation_id"], event["employee_key"]),
                        )
                    else:
                        cursor.execute(
                            "DELETE FROM employee_sync_outbox WHERE operation_id = ? AND employee_name = ?",
                            (event["operation_id"], event["name"]),
                        )
                catalog_data_changed = (
                    catalog_data_changed or conn.total_changes > changes_before
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        expected_object_operation_ids = {event["operation_id"] for event in object_events}
        object_results = metadata_result.get("object_sync_operations", [])
        if not isinstance(object_results, list):
            raise RuntimeError("Ответ сервера по событиям объектов имеет неверный формат.")
        object_results_by_id = {
            item.get("operation_id"): item for item in object_results if isinstance(item, dict)
        }
        if not expected_object_operation_ids.issubset(object_results_by_id):
            raise RuntimeError("Сервер не подтвердил все изменения объектов; события оставлены в очереди.")
        if object_events:
            conn = get_db_connection()
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                changes_before = conn.total_changes
                for event in object_events:
                    result = object_results_by_id[event["operation_id"]]
                    if result.get("stale"):
                        if not result.get("equivalent"):
                            conflicts += 1
                            reason = "revision или состояние объекта изменились на сервере"
                            sync_conflict_reasons[reason] = sync_conflict_reasons.get(reason, 0) + 1
                        state = result.get("object")
                        if isinstance(state, dict):
                            cursor.execute("""
                                UPDATE objects
                                SET server_id = ?, name = ?, markning = ?, rate = ?, transport_rate = ?,
                                    is_active = ?, sync_version = ?, service_type = ?, service_builtin = ?
                                WHERE id = ? AND sync_id = ? AND sync_version = ?
                            """, (
                                result.get("server_object_id"), state.get("name"), state.get("markning") or "",
                                float(state.get("rate") or 0.0), float(state.get("transport_rate") or 0.0),
                                int(bool(state.get("is_active"))), int(result.get("revision", event["revision"])),
                                state.get("service_type"), int(bool(state.get("service_builtin"))),
                                int(event["object_id"]), event["sync_id"], int(event["revision"]),
                            ))
                            for alias in state.get("service_aliases", []):
                                cursor.execute(
                                    "INSERT OR IGNORE INTO service_category_aliases (sync_id, company, name) "
                                    "VALUES (?, ?, ?)",
                                    (event["sync_id"], state.get("company") or "", alias),
                                )
                        else:
                            cursor.execute("""
                                UPDATE objects SET server_id = NULL, is_active = 0, sync_version = ?
                                WHERE id = ? AND sync_id = ? AND sync_version = ?
                            """, (
                                int(result.get("revision", event["revision"])),
                                int(event["object_id"]), event["sync_id"], int(event["revision"]),
                            ))
                    elif event["operation"] == "link_legacy" and isinstance(result.get("object"), dict):
                        state = result["object"]
                        cursor.execute("""
                            UPDATE objects
                            SET server_id = ?, rate = ?, transport_rate = ?, is_active = ?,
                                service_type = ?, service_builtin = ?
                            WHERE id = ? AND sync_id = ? AND sync_version = ?
                        """, (
                            result.get("server_object_id"), float(state.get("rate") or 0.0),
                            float(state.get("transport_rate") or 0.0), int(bool(state.get("is_active"))),
                            state.get("service_type"), int(bool(state.get("service_builtin"))),
                            int(event["object_id"]), event["sync_id"], int(event["revision"]),
                        ))
                    else:
                        cursor.execute(
                            "UPDATE objects SET server_id = ? WHERE id = ? AND sync_id = ?",
                            (result.get("server_object_id"), int(event["object_id"]), event["sync_id"]),
                        )
                    cursor.execute("DELETE FROM object_sync_outbox WHERE operation_id = ?", (event["operation_id"],))
                catalog_data_changed = (
                    catalog_data_changed or conn.total_changes > changes_before
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        employee_catalog_response = session.get(
            f"{CLOUD_URL}/api/sync/employee-catalog",
            headers=headers,
            timeout=4,
        )
        employee_catalog_response.raise_for_status()
        employee_catalog_result = employee_catalog_response.json()
        if not isinstance(employee_catalog_result, dict) or employee_catalog_result.get("ok") is not True:
            raise RuntimeError("Сервер не вернул справочник сотрудников для синхронизации.")
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            changes_before = conn.total_changes
            employee_catalog_stats = merge_server_employee_catalog(
                cursor, employee_catalog_result.get("employees")
            )
            if profile_admin_sync:
                employee_catalog_stats["unresolved"] += profile_employee_sync.reconciled(
                    cursor, employee_catalog_result["employees"], employee_sync_key)
            catalog_data_changed = (
                catalog_data_changed or conn.total_changes > changes_before
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        expense_sync_result = self._sync_expense_document_outbox(session=session)
        if capability_data.get("payroll_history"):
            payroll_response = session.get(f"{CLOUD_URL}/sync/payroll", headers=headers, timeout=20)
            raise_for_sync_response(payroll_response)
            payroll_ui.cache(sys.modules[__name__], payroll_response.json()["events"])
        expense_data_changed = bool(
            expense_sync_result.get("synced") or expense_sync_result.get("conflicts")
        )
        self._expense_read_dirty = (
            getattr(self, "_expense_read_dirty", False) or expense_data_changed
        )
        conflicts += expense_sync_result["conflicts"]
        if expense_sync_result["conflicts"]:
            sync_conflict_reasons["конфликт расходных документов"] = expense_sync_result["conflicts"]
        conflict_details = "; ".join(
            f"{reason}: {count}" for reason, count in sync_conflict_reasons.items()
        )
        unresolved_legacy_details = "; ".join(
            f"{reason}: {count}"
            for reason, count in catalog_stats["unresolved_reasons"].items()
        )
        return {
            "conflicts": conflicts,
            "linked_legacy": catalog_stats["linked"],
            "unresolved_legacy": catalog_stats["unresolved_legacy"],
            "imported_employees": employee_catalog_stats["imported"],
            "unresolved_employees": employee_catalog_stats["unresolved"],
            "conflict_details": conflict_details,
            "unresolved_legacy_details": unresolved_legacy_details,
            "shift_data_changed": shift_data_changed,
            "catalog_data_changed": catalog_data_changed,
            "expense_data_changed": expense_data_changed,
        }

    def _on_sync_completed(
        self, success, conflicts, linked_legacy, unresolved_legacy,
        imported_employees, unresolved_employees, conflict_details,
        unresolved_legacy_details, error, shift_data_changed=False,
        catalog_data_changed=False, expense_data_changed=False,
    ):
        self._sync_worker = None
        manual_requested = self._manual_sync_requested
        if not getattr(self, "_closing_after_sync", False) and hasattr(self, "_profile_status"):
            self._start_profile_sync(force=manual_requested)
        if success:
            if (shift_data_changed or catalog_data_changed or expense_data_changed or manual_requested) and hasattr(self, "director_today"):
                self.director_today.invalidate()
            if shift_data_changed or catalog_data_changed or manual_requested:
                self.load_shifts_history()
            if ((shift_data_changed or manual_requested) and getattr(self, "_invoice_report", None)
                    and hasattr(self, "table_dagbok") and self.table_dagbok.isColumnHidden(5)):
                self.generate_activity_report(notify=False)
            if (
                (catalog_data_changed or manual_requested)
                and getattr(self, "tabs", None)
                and self.tabs.currentIndex() == 6
            ):
                self.load_service_categories_table()
        if getattr(self, "tabs", None) and self.tabs.currentIndex() == 3 and hasattr(self, "table_supplier_documents"):
            if self.exp_document_tabs.currentIndex() == 2 and (expense_data_changed or manual_requested):
                self.company_expenses.reload()
            if getattr(self, "_async_expense_reads", False) and (
                getattr(self, "_expense_read_dirty", False)
                or self._manual_sync_requested
                or expense_data_changed
            ):
                self._expense_read_dirty = False
                self._expense_read_force_refresh = True
                self._invalidate_expense_reads()
                self._schedule_expense_read((self.exp_date_from.text().strip(), self.exp_date_to.text().strip()))
                self.exp_api_status_lbl.setText("Изменения синхронизированы; обновление реестра в фоне.")
            elif getattr(self, "_async_expense_reads", False):
                self._schedule_expense_read((self.exp_date_from.text().strip(), self.exp_date_to.text().strip()))
            elif expense_data_changed or manual_requested or getattr(self, "_expense_read_dirty", False):
                self.load_expense_documents()
                if self.exp_document_tabs.currentIndex() == 1:
                    self.load_object_expense_overview()
        if getattr(self, "_incoming_viewer", None) is not None:
            self._schedule_expense_read((None, None))
        if getattr(self, "_object_edit_sync_pending", False):
            if not success or conflicts:
                self._object_edit_sync_pending = False
                if not self._manual_sync_requested:
                    reason = conflict_details if conflicts else error
                    message = (
                        "Сервер вернул конфликт; проверьте актуальное состояние объекта."
                        if success else "Изменение сохранено локально и остаётся в очереди синхронизации."
                    )
                    QMessageBox.warning(self, "Изменение объекта", f"{message}\nПричина: {reason}")
            else:
                conn = get_db_connection()
                pending = conn.execute("SELECT 1 FROM object_sync_outbox LIMIT 1").fetchone()
                conn.close()
                self._object_edit_sync_pending = pending is not None
        if self._manual_sync_requested:
            self._manual_sync_requested = False
            if success and conflicts:
                QMessageBox.warning(
                    self, "Конфликт синхронизации",
                    f"Есть конфликтующих изменений: {conflicts}. "
                    f"Причины: {conflict_details or 'сервер отклонил часть изменений; проверьте версии и состояние записей'}. "
                    f"Связано legacy-объектов: {linked_legacy}; "
                    f"не сопоставлено: {unresolved_legacy}; "
                    f"импортировано сотрудников: {imported_employees}; "
                    f"не сопоставлено сотрудников: {unresolved_employees}.",
                )
            elif success and (unresolved_legacy or unresolved_employees):
                QMessageBox.warning(
                    self, "Legacy-объекты",
                    f"Автоматически не сопоставлено legacy-объектов: {unresolved_legacy}. "
                    f"Причины: {unresolved_legacy_details or 'нет безопасного точного соответствия'}. "
                    f"Не сопоставлено сотрудников: {unresolved_employees}.",
                )
            elif success and (linked_legacy or imported_employees):
                QMessageBox.information(
                    self, "Синхронизация",
                    f"Синхронизация завершена. Связано legacy-объектов: {linked_legacy}; "
                    f"импортировано сотрудников: {imported_employees}.",
                )
            elif success:
                QMessageBox.information(self, "Синхронизация", "Синхронизация завершена.")
            else:
                server_rejection = str(error).startswith("Сервер отклонил синхронизацию (HTTP ")
                title = "Ошибка синхронизации" if server_rejection else "Нет связи"
                message = (
                    f"Изменения сохранены локально; сервер отклонил их:\n{error}"
                    if server_rejection
                    else f"Изменения сохранены локально и будут отправлены после восстановления связи.\n{error}"
                )
                QMessageBox.warning(self, title, message)

    def sync_with_cloud(self):
        self._manual_sync_requested = True
        self.background_sync_with_cloud()

    def _profile_client(self):
        from profile_sync import ProfileSync
        return ProfileSync(desktop_auth.app_data_dir(), Path(REPORTS_DIR).resolve(), CLOUD_URL, sync_headers())

    def open_shared_reports(self):
        from profile_sync_ui import show_reports
        try:
            show_reports(self, self._profile_client())
        except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Сохранённые отчёты", str(error))

    def manage_report_archive(self):
        from report_archive_ui import manage
        manage(self, self._profile_client())

    def _start_profile_sync(self, force=False):
        import time
        from profile_sync_ui import ProfileWorker
        if (not self._profile_available or desktop_auth.current_user().get("role") != "admin"
                or not desktop_auth.current_token() or ISOLATED_CANDIDATE or ASSISTANT_CANDIDATE):
            return
        if self._profile_worker is not None or (not force and time.monotonic()-self._profile_last_run < 30):
            return
        self._profile_last_run = time.monotonic()
        self._profile_status.setText("Профиль · синхронизация…")
        worker = ProfileWorker(self, self._profile_client().sync)
        self._profile_worker = worker
        worker.completed.connect(self._profile_completed)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _profile_completed(self, result, error):
        changed, errors = result or (set(), [error])
        self._profile_worker = None
        self._profile_status.setText("Профиль · требуется проверка" if errors else "Профиль · синхронизирован")
        self._profile_status.setToolTip("\n".join(errors) if errors else "Повторить синхронизацию")
        if errors:
            self.statusBar().showMessage(errors[0], 20000)
        if "balance" in changed:
            self.profile_debts.load_cases()
            self.profile_accountant.refresh()
        if "decisions" in changed and self.tab_balance.isVisible():
            self.load_balance_table()
        if "objects" in changed and self.table_objects.isVisible():
            self.load_object_overview()

    def background_sync_with_cloud(self):
        if getattr(self, "_closing_after_sync", False):
            return
        if ISOLATED_CANDIDATE or ASSISTANT_CANDIDATE:
            self.statusBar().showMessage("Синхронизация отключена в кандидате.")
            self._manual_sync_requested = False
            return
        if self._sync_worker and self._sync_worker.isRunning():
            return
        self._sync_worker = SyncWorker(self)
        self._sync_worker.completed.connect(self._on_sync_completed)
        self._sync_worker.start()

    def setup_salary_tab(self):
        layout = QVBoxLayout(self.tab_salary)
        total_card = QFrame()
        total_card.setObjectName("card")
        total_card.setProperty("smartreportSection", "salary")
        t_layout = QHBoxLayout(total_card)
        t_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        
        self.sal_summary_hours_lbl = QLabel("<b>Рабочие часы: 0.0</b>")
        self.sal_summary_vacation_lbl = QLabel("<b>Отпуск: 0.0 tim</b>")
        self.sal_summary_ob_lbl = QLabel("<b>OB: 0 tim / 0.00 SEK</b>")
        self.sal_summary_net_lbl = QLabel("<b>Nettolön: 0.00 SEK</b>")
        self.sal_summary_employer_lbl = QLabel("<b>Arbetskostnad: 0.00 SEK</b>")

        t_layout.addWidget(self.sal_summary_hours_lbl)
        t_layout.addWidget(self.sal_summary_vacation_lbl)
        t_layout.addWidget(self.sal_summary_ob_lbl)
        t_layout.addWidget(self.sal_summary_net_lbl)
        t_layout.addWidget(self.sal_summary_employer_lbl)
        layout.addWidget(total_card)
        desktop_theme.adapt_box_layout(total_card, t_layout, compact_width=980)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        period_layout = QHBoxLayout()

        self.sal_report_mode = QComboBox()
        self.sal_report_mode.setMaximumWidth(440)
        self.sal_report_mode.addItem("Часы бухгалтеру / ориентировочный расчёт", "management")
        self.sal_report_mode.addItem("Сохранённые расчёты / зарплатная история", "history")
        card_layout.addWidget(self.sal_report_mode)
        employee_layout = QHBoxLayout()
        employee_layout.addWidget(QLabel("Сотрудник:"))
        self.sal_employee_filter = QComboBox()
        self.sal_employee_filter.setMaximumWidth(360)
        self.sal_employee_filter.addItem("Все сотрудники", None)
        employee_layout.addWidget(self.sal_employee_filter, 1)
        card_layout.addLayout(employee_layout)
        desktop_theme.adapt_box_layout(card, employee_layout, compact_width=700)
        period_layout.addWidget(QLabel("<b>Период:</b>"))
        month_start, month_end = stockholm_month_bounds(-1)
        self.sal_date_from = create_date_field(month_start)
        self.sal_date_to = create_date_field(month_end)
        calc_btn = QPushButton("Обновить расчёт")
        calc_btn.clicked.connect(self.calculate_salary)

        period_layout.addWidget(self.sal_date_from)
        period_layout.addWidget(QLabel("по"))
        period_layout.addWidget(self.sal_date_to)
        for offset, label, name in ((0, "Этот месяц", "salaryThisMonth"),
                                    (-1, "Прошлый месяц", "salaryLastMonth")):
            button = QPushButton(label)
            button.setObjectName(name)
            button.clicked.connect(lambda _checked=False, month=offset: self.set_salary_period_month(month))
            period_layout.addWidget(button)
        period_layout.addWidget(calc_btn)
        self.sal_daily_sheet_btn = QPushButton("Табель по дням…")
        self.sal_daily_sheet_btn.clicked.connect(lambda: payroll_ui.daily_timesheet(self, sys.modules[__name__]))
        period_layout.addWidget(self.sal_daily_sheet_btn)

        preview_salary_pdf_btn = QPushButton("Предпросмотр PDF")
        preview_salary_pdf_btn.setObjectName("secondaryAction")
        preview_salary_pdf_btn.clicked.connect(self.preview_salary_pdf)
        period_layout.addWidget(preview_salary_pdf_btn)
        export_salary_pdf_btn = QPushButton("Экспорт зарплат в PDF")
        export_salary_pdf_btn.setObjectName("secondaryAction")
        export_salary_pdf_btn.clicked.connect(self.export_salary_to_pdf)
        period_layout.addWidget(export_salary_pdf_btn)
        period_layout.addStretch()
        card_layout.addLayout(period_layout)
        calc_btn.setObjectName("primaryAction")
        desktop_theme.adapt_box_layout(card, period_layout, compact_width=1080)
        receipt_actions = QHBoxLayout()
        receipt_review = QPushButton("Чеки сотрудников…")
        receipt_review.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(CLOUD_URL.rstrip("/") + "/employee-receipts")))
        receipt_actions.addWidget(receipt_review)
        self.sal_include_receipts = QCheckBox("Приложить подтверждённые чеки к зарплатному PDF")
        self.sal_include_receipts.setChecked(not ISOLATED_CANDIDATE and bool(desktop_auth.current_token()))
        receipt_actions.addWidget(self.sal_include_receipts)
        receipt_actions.addStretch()
        card_layout.addLayout(receipt_actions)
        self.sal_period_warning = QLabel(input_safety.PERIOD_WARNING)
        self.sal_period_warning.setWordWrap(True)
        desktop_theme.apply_style(self.sal_period_warning, "color: #f6ad55; font-weight: bold;")
        self.sal_period_warning.setVisible(False)
        card_layout.addWidget(self.sal_period_warning)
        self.sal_unknown_ob_button =  QPushButton("OB не определён — показать записи…")
        self.sal_unknown_ob_button.clicked.connect(lambda: payroll_ui.show_unknown_ob(self, sys.modules[__name__]))
        self.sal_unknown_ob_button.setObjectName("secondaryAction")
        self.sal_norm_label = QLabel()
        self.sal_norm_label.setWordWrap(True)
        card_layout.addWidget(self.sal_norm_label)
        self.sal_norm_button = QPushButton("Изменить норму сотрудника за выбранный период…")
        self.sal_norm_button.clicked.connect(lambda: payroll_ui.edit_norm(self, sys.modules[__name__]))
        self.sal_norm_button.setObjectName("secondaryAction")

        history_btn = QPushButton("История ставок и расчётов…")
        history_btn.setObjectName("secondaryAction")
        history_btn.setToolTip("История ставок, сохранённые расчёты и корректировки")
        history_btn.clicked.connect(lambda: payroll_ui.open_history(self, sys.modules[__name__]))
        payroll_actions = QHBoxLayout()
        payroll_actions.addWidget(self.sal_unknown_ob_button)
        payroll_actions.addWidget(self.sal_norm_button)
        self.sal_excess_button = QPushButton("Распределить часы сверх нормы…")
        self.sal_excess_button.clicked.connect(lambda: payroll_ui.edit_excess(self, sys.modules[__name__]))
        payroll_actions.addWidget(self.sal_excess_button)
        payroll_actions.addWidget(history_btn)
        card_layout.addLayout(payroll_actions)
        desktop_theme.adapt_box_layout(card, payroll_actions, compact_width=1080)
        reference_actions = QHBoxLayout()
        self.sal_auto_schedule_btn = QPushButton("График и авторазбор…")
        self.sal_auto_schedule_btn.clicked.connect(lambda: payroll_ui.edit_auto_schedule(self, sys.modules[__name__]))
        self.sal_auto_details_btn = QPushButton("Как распределились часы…")
        self.sal_auto_details_btn.clicked.connect(lambda: payroll_ui.show_auto_details(self, sys.modules[__name__]))
        reference_actions.addWidget(self.sal_auto_schedule_btn)
        reference_actions.addWidget(self.sal_auto_details_btn)
        self.sal_ob_reference_btn = QPushButton("Сверхурочные · Övertid")
        self.sal_ob_reference_btn.setObjectName("secondaryAction")
        self.sal_ob_reference_btn.setToolTip(
            "Справочная памятка по предоставленному изображению; актуальность соглашения не проверена."
        )
        self.sal_ob_reference_btn.clicked.connect(
            lambda: self.open_salary_reference_window("overtime")
        )
        self.sal_ob_supplement_btn = QPushButton("Вечер, ночь, выходные · OB")
        self.sal_ob_supplement_btn.setObjectName("secondaryAction")
        self.sal_ob_supplement_btn.setToolTip(
            "Справочная памятка по предоставленному изображению; актуальность соглашения не проверена."
        )
        self.sal_ob_supplement_btn.clicked.connect(
            lambda: self.open_salary_reference_window("ob")
        )
        reference_actions.addWidget(self.sal_ob_reference_btn)
        reference_actions.addWidget(self.sal_ob_supplement_btn)
        reference_actions.addStretch(1)
        card_layout.addLayout(reference_actions)
        desktop_theme.adapt_box_layout(card, reference_actions, compact_width=850)
        self.payroll_history_note = QLabel("Закрытие зарплаты не означает выплату. «Баланс» не меняется.")
        self.payroll_history_note.setWordWrap(True)
        card_layout.addWidget(self.payroll_history_note)

        self.sal_history_parameters = QWidget()
        settings_layout = QHBoxLayout(self.sal_history_parameters)
        settings_layout.addWidget(QLabel("Semesterersättning %"))
        self.sal_vacation_percent = QDoubleSpinBox()
        self.sal_vacation_percent.setRange(0, 100)
        self.sal_vacation_percent.setDecimals(2)
        self.sal_vacation_percent.setValue(13.0)
        self.sal_vacation_percent.setSuffix(" %")
        settings_layout.addWidget(self.sal_vacation_percent)

        settings_layout.addWidget(QLabel("Preliminär skatt %"))
        self.sal_tax_percent = QDoubleSpinBox()
        self.sal_tax_percent.setRange(0, 100)
        self.sal_tax_percent.setDecimals(2)
        self.sal_tax_percent.setValue(30.06)
        self.sal_tax_percent.setSuffix(" %")
        settings_layout.addWidget(self.sal_tax_percent)

        settings_layout.addWidget(QLabel("Arbetsgivaravgifter %"))
        self.sal_employer_fee_percent = QDoubleSpinBox()
        self.sal_employer_fee_percent.setRange(0, 100)
        self.sal_employer_fee_percent.setDecimals(2)
        self.sal_employer_fee_percent.setValue(31.42)
        self.sal_employer_fee_percent.setSuffix(" %")
        settings_layout.addWidget(self.sal_employer_fee_percent)

        settings_layout.addWidget(QLabel("ATF/KLS %"))
        self.sal_atf_percent = QDoubleSpinBox()
        self.sal_atf_percent.setRange(0, 100)
        self.sal_atf_percent.setDecimals(2)
        self.sal_atf_percent.setValue(0.0)
        self.sal_atf_percent.setSuffix(" %")
        self.sal_atf_percent.setToolTip("Задайте внутреннюю долю оплаты ATF/KLS; 0% означает, что автоматическая доплата не задана.")
        settings_layout.addWidget(self.sal_atf_percent)

        settings_layout.addWidget(QLabel("Sjuklön %"))
        self.sal_sick_percent = QDoubleSpinBox()
        self.sal_sick_percent.setRange(0, 100)
        self.sal_sick_percent.setDecimals(2)
        self.sal_sick_percent.setValue(0.0)
        self.sal_sick_percent.setSuffix(" %")
        self.sal_sick_percent.setToolTip("Задайте внутреннюю долю оплаты больничных; 0% означает, что автоматическая доплата не задана.")
        settings_layout.addWidget(self.sal_sick_percent)
        settings_layout.addStretch()
        card_layout.addWidget(self.sal_history_parameters)
        desktop_theme.adapt_box_layout(self.sal_history_parameters, settings_layout, compact_width=1080)
        self.sal_history_parameters.setVisible(False)
        for rate_control in (
            self.sal_vacation_percent, self.sal_tax_percent,
            self.sal_employer_fee_percent, self.sal_atf_percent,
            self.sal_sick_percent,
        ):
            rate_control.valueChanged.connect(lambda _value: self.calculate_salary())

        layout.addWidget(card)
        
        self.table_salary = QTableWidget(stretch_columns=payroll_ui.MANAGEMENT_STRETCH_COLUMNS)
        self.table_salary.setColumnCount(17)
        self.table_salary.setHorizontalHeaderLabels([
            "Anställd", "Arbete\ntim", "ATF\ntim", "Sjukfrånvaro\ntim", "Timlön\n(SEK)",
            "OB timmar /\nspecifikation", "Сверх нормы, ч", "Grundlön + OB\n(SEK)", "Semesterersättning\n(SEK)",
            "ATF/KLS\n(SEK)", "Sjuklön\n(SEK)", "Skatt\n(SEK)", "Nettolön\n(SEK)",
            "Arbetsgivaravgifter\n(SEK)", "Total kostnad\n(SEK)", "Semestertimmar\ntim",
            "Röda dagar\ntim",
        ])
        self.table_salary.horizontalHeaderItem(6).setToolTip(
            "Информационно: работа + OB минус месячная норма "
            "(8 часов за будний день без официальных шведских праздников). "
            "АТФ, больничные, отпуск и праздничные нерабочие часы не учитываются. "
            "Для всех сотрудников применяется 100% ставки на полный месяц."
        )
        salary_header = self.table_salary.horizontalHeader()
        salary_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        salary_header.setMinimumHeight(46)
        for column, width in {
            0: 140, 1: 75, 2: 75, 3: 75, 4: 85, 5: 200, 6: 95,
            7: 110, 8: 120, 9: 90, 10: 90, 11: 95, 12: 100,
            13: 120, 14: 110, 15: 105, 16: 95,
        }.items():
            self.table_salary.setColumnWidth(column, width)
        self.table_salary.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table_salary.setWordWrap(True)
        self.table_salary.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table_salary.setAlternatingRowColors(True)
        self.table_salary.cellChanged.connect(self.on_salary_cell_changed)
        self.table_salary.installEventFilter(self)
        layout.addWidget(self.table_salary)
        QTimer.singleShot(0, self.resize_salary_table_columns)
        self.sal_report_mode.currentIndexChanged.connect(self.on_salary_report_mode_changed)
        self.sal_employee_filter.currentIndexChanged.connect(lambda: self.load_salary_table_template())

    def open_salary_reference_window(self, reference_kind):
        windows = getattr(self, "_salary_reference_windows", {})
        existing = windows.get(reference_kind)
        if existing is not None and not sip.isdeleted(existing):
            existing.showNormal()
            existing.raise_()
            existing.activateWindow()
            return

        references = {
            "ob": {
                "title": "OB — работа в неудобное время",
                "asset": "ob_source.png",
                "explanation": (
                    "Доплата за работу в указанные часы. В источнике указано: "
                    "OB не выплачивается при сверхурочной работе."
                ),
                "rows": [
                    ("Пн–Пт", "05:00–06:00", "OB 1", "+20%", "morning"),
                    ("Пн–Пт", "06:00–18:00", "Обычная оплата", "без OB", "ordinary"),
                    ("Пн–Пт", "18:00–22:00", "OB 2", "+40%", "evening"),
                    ("Пн–Пт", "22:00–05:00", "OB 3", "+70%", "night"),
                    ("Сб, Вс и праздничные", "00:00–24:00", "OB 3", "+70%", "weekend"),
                ],
                "notes": [
                    "Проценты указаны к базе utgående lön. Источник ссылается на определение в §3, пункте 6.2; самого определения на фрагменте нет.",
                    "Для месячной зарплаты часовая база: (месячная зарплата × 12) / (52 × средняя недельная продолжительность работы).",
                ],
            },
            "overtime": {
                "title": "Övertid — сверхурочная работа",
                "asset": "overtime_source.png",
                "explanation": (
                    "Сверхурочная работа — работа сверх установленного обычного рабочего времени. "
                    "Само по себе наступление вечера не делает смену сверхурочной."
                ),
                "rows": [
                    ("Пн–Пт", "05:00–06:00", "Övertid B", "+50%", "morning"),
                    ("Пн–Пт", "06:00–17:00", "Övertid A", "+30%", "ordinary"),
                    ("Пн–Пт", "17:00–19:00", "Övertid B", "+50%", "evening"),
                    ("Пн–Пт", "19:00–22:00", "Övertid C", "+70%", "late"),
                    ("Пн–Пт", "22:00–05:00", "Övertid D", "+100%", "night"),
                    ("Сб, Вс и праздничные", "00:00–24:00", "Övertid D", "+100%", "weekend"),
                ],
                "notes": [
                    "Проценты обозначают доплату к базе utgående lön, а не полную оплату часа.",
                    "OB и сверхурочную доплату не складывать: в предоставленном источнике OB исключён при сверхурочной работе.",
                    "В источнике указаны особые причины и предварительное соглашение руководства с сотрудником. Кратковременная работа от случая к случаю может выполняться без соглашения по требованию работодателя.",
                ],
            },
        }
        reference = references.get(reference_kind)
        if reference is None:
            raise ValueError(f"Неизвестный вид памятки по зарплате: {reference_kind}")

        asset_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        image_path = asset_root / "assets" / "payroll_reference" / reference["asset"]
        if not image_path.is_file():
            image_path = Path(__file__).resolve().parent / "assets" / "payroll_reference" / reference["asset"]
        source_pixmap = QPixmap(str(image_path))

        dialog = QDialog(self)
        dialog.setWindowTitle(reference["title"])
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        dialog.setWindowFlags(
            dialog.windowFlags()
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        dialog.setMinimumSize(720, 500)
        dialog.resize(920, 660)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(desktop_theme.SectionHeading("salary", reference["title"]))

        explanation = QLabel(reference["explanation"])
        explanation.setWordWrap(True)
        desktop_theme.apply_style(
            explanation, "QLabel { color: #e2e8f0; font-size: 15px; font-weight: 600; }"
        )
        layout.addWidget(explanation)

        table = QTableWidget(len(reference["rows"]), 4, dialog)
        table.setHorizontalHeaderLabels(["Дни", "Время", "Вид оплаты", "Доплата"])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setWordWrap(True)
        table.setTextElideMode(Qt.TextElideMode.ElideNone)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setMinimumHeight(40)
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(54)
        table.setObjectName("salaryReferenceTable")
        for row_index, row in enumerate(reference["rows"]):
            for column, value in enumerate(row[:4]):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                font = QFont()
                font.setPointSize(15 if column in (1, 3) else 12)
                font.setBold(column in (1, 3))
                item.setFont(font)
                table.setItem(row_index, column, item)
        layout.addWidget(table, 1)

        note_labels = []
        for text in reference["notes"]:
            note = QLabel(text)
            note.setWordWrap(True)
            note_labels.append(note)
            layout.addWidget(note)
        source_note = QLabel(
            "По предоставленной памятке. Название и срок действия соглашения на фрагменте не видны; "
            "актуальность не проверена."
        )
        source_note.setWordWrap(True)
        layout.addWidget(source_note)

        controls = QHBoxLayout()
        original_button = QPushButton("Посмотреть оригинал")
        original_button.setEnabled(not source_pixmap.isNull())
        original_button.setObjectName("secondaryAction")
        close_button = QPushButton("Закрыть")
        close_button.setObjectName("secondaryAction")
        controls.addWidget(original_button)
        controls.addStretch(1)
        controls.addWidget(close_button)
        layout.addLayout(controls)
        desktop_theme.adapt_box_layout(dialog, controls, compact_width=850)

        def apply_reference_theme(theme_name=None):
            palettes = {
                "dark": {
                    "morning": ("#59452e", "#fff1d6"),
                    "ordinary": ("#38424f", "#edf2f6"),
                    "evening": ("#5a4938", "#fff1d6"),
                    "late": ("#55443a", "#fff1d6"),
                    "night": ("#344657", "#e7f2ff"),
                    "weekend": ("#345144", "#e5f5e8"),
                },
                "light": {
                    "morning": ("#f4e3cd", "#3b2c1b"),
                    "ordinary": ("#e6eaed", "#263238"),
                    "evening": ("#efe1d2", "#3b2c1b"),
                    "late": ("#eee0d5", "#3b2c1b"),
                    "night": ("#dce8f1", "#1f3447"),
                    "weekend": ("#deece2", "#21402c"),
                },
            }
            palette = palettes[theme_name or desktop_theme.current_theme()]
            for row_index, row in enumerate(reference["rows"]):
                background, foreground = palette[row[4]]
                for column in range(table.columnCount()):
                    item = table.item(row_index, column)
                    item.setBackground(QColor(background))
                    item.setForeground(QColor(foreground))
            for label in (source_note, *note_labels):
                desktop_theme.apply_style(
                    label, "QLabel { color: #a0aec0; font-size: 13px; }"
                )
            desktop_theme.apply_style(
                dialog,
                "QDialog { background-color: #1e2229; color: #e2e8f0; } "
                "QHeaderView::section { background-color: #323a48; color: #e2e8f0; "
                "padding: 8px; border: 0; font-size: 13px; font-weight: 700; } "
                "QTableWidget { gridline-color: #4a5568; border: 1px solid #4a5568; }",
            )

        apply_reference_theme()
        manager = getattr(QApplication.instance(), "_smartreport_theme", None)
        if manager is not None:
            manager.changed.connect(apply_reference_theme)
            dialog.destroyed.connect(
                lambda *_: manager.changed.disconnect(apply_reference_theme)
            )

        def open_original():
            if source_pixmap.isNull():
                QMessageBox.warning(dialog, "Оригинал", f"Не удалось открыть фрагмент: {image_path}")
                return
            preview = getattr(dialog, "_source_preview_window", None)
            if preview is None or sip.isdeleted(preview):
                preview = DocumentPreviewDialog(
                    source_pixmap, f"Оригинал · {reference['title']}", dialog,
                )
                dialog._source_preview_window = preview
            preview.showNormal()
            preview.raise_()
            preview.activateWindow()

        original_button.clicked.connect(open_original)
        close_button.clicked.connect(dialog.close)
        windows[reference_kind] = dialog
        self._salary_reference_windows = windows
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def on_salary_report_mode_changed(self):
        management = payroll_ui.management_mode(self)
        self.table_salary.set_stretch_columns(payroll_ui.MANAGEMENT_STRETCH_COLUMNS if management else None)
        self.sal_history_parameters.setVisible(not management)
        self.load_salary_table_template()

    def set_salary_period_month(self, offset_months):
        set_report_month_dates(self.sal_date_from, self.sal_date_to, offset_months)
        self.calculate_salary()

    def eventFilter(self, watched, event):
        if getattr(self, "table_salary", None) is watched and event.type() == QEvent.Type.Resize:
            QTimer.singleShot(0, self.resize_salary_table_columns)
        return False

    def resize_salary_table_columns(self):
        if not hasattr(self, "table_salary"):
            return
        self.table_salary.schedule_layout()

    def salary_period_reversed(self, notify=False):
        reversed_period = input_safety.period_reversed(self.sal_date_from.text(), self.sal_date_to.text())
        warning = getattr(self, "sal_period_warning", None)
        if warning is not None:
            warning.setVisible(reversed_period)
        if reversed_period and notify:
            QMessageBox.warning(self, "Период зарплаты", input_safety.PERIOD_WARNING)
        return reversed_period

    def preview_salary_pdf(self):
        if SmartReportApp.salary_period_reversed(self, notify=True):
            return
        return payroll_ui.preview(self, sys.modules[__name__], enable_mail=True)

    def load_salary_table_template(self):
        if SmartReportApp.salary_period_reversed(self):
            self.table_salary.setRowCount(0)
            return
        if payroll_ui.management_mode(self):
            return payroll_ui.render(self, sys.modules[__name__])
        conn = get_db_connection()
        try:
            historical = payroll_ui.enabled(conn.cursor())
        finally:
            conn.close()
        if historical:
            return payroll_ui.render(self, sys.modules[__name__])
        try:
            self.table_salary.cellChanged.disconnect(self.on_salary_cell_changed)
        except TypeError:
            pass

        d_from = self.sal_date_from.text().strip()
        d_to = self.sal_date_to.text().strip()

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT name, COALESCE(salary_rate, 0.0) FROM employees ORDER BY name")
        emp_rows = cursor.fetchall()
        
        rates_map = {str(row[0]).strip().lower(): row[1] for row in emp_rows}
        orig_names = {str(row[0]).strip().lower(): row[0] for row in emp_rows}

        has_ob_schema = ob_schema_ready(cursor)
        ob_details_by_employee = collect_invoice_ob_details(
            cursor, None, None, d_from, d_to
        ) if has_ob_schema else {}
        if has_ob_schema:
            cursor.execute("""
                SELECT employee,
                    SUM(CASE WHEN entry_type = 'work' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'atf' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'sick' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'vacation' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'holiday' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'ob' THEN hours ELSE 0 END),
                    COALESCE((
                        SELECT SUM(segment.amount)
                        FROM ob_segments segment
                        JOIN shifts ob_shift ON ob_shift.sync_id = segment.shift_id
                        WHERE ob_shift.employee = shifts.employee
                          AND ob_shift.date >= ? AND ob_shift.date <= ?
                          AND ob_shift.entry_type = 'ob'
                    ), 0)
                FROM shifts
                WHERE date >= ? AND date <= ?
                GROUP BY employee
            """, (d_from, d_to, d_from, d_to))
        else:
            cursor.execute("""
                SELECT employee,
                    SUM(CASE WHEN entry_type = 'work' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'atf' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'sick' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'vacation' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'holiday' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'ob' THEN hours ELSE 0 END), 0
                FROM shifts
                WHERE date >= ? AND date <= ?
                GROUP BY employee
            """, (d_from, d_to))
        shift_rows = cursor.fetchall()
        conn.close()

        sorted_keys = sorted(list(rates_map.keys()))
        hours_map = {
            str(row[0]).strip().lower(): (
                row[1], row[2], row[3], row[4], row[5], row[6], row[7]
            )
            for row in shift_rows
        }

        self.table_salary.setRowCount(0)
        visible_row_idx = 0
        sum_hrs_all = 0.0
        sum_atf_all = 0.0
        sum_sick_all = 0.0
        sum_vacation_all = 0.0
        sum_ob_hours_all = 0.0
        sum_ob_amount_all = 0.0
        sum_net_all = 0.0
        sum_employer_cost_all = 0.0
        monthly_norm = swedish_workday_norm(d_from, d_to)

        for row_idx, key in enumerate(sorted_keys):
            emp_display_name = orig_names.get(key, key.title())
            hrs, atf_hours, sick_hours, vacation_hours, holiday_hours, ob_hours, ob_amount = hours_map.get(
                key, (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            )
            salary_rate = rates_map.get(key, 0.0)
            sum_hrs_all += hrs
            sum_atf_all += atf_hours
            sum_sick_all += sick_hours
            sum_vacation_all += vacation_hours
            sum_ob_hours_all += ob_hours
            sum_ob_amount_all += ob_amount

            payroll = calculate_payroll_components(
                hrs, atf_hours, sick_hours, salary_rate, ob_amount,
                self.sal_vacation_percent.value(), self.sal_tax_percent.value(),
                self.sal_employer_fee_percent.value(), self.sal_atf_percent.value(),
                self.sal_sick_percent.value(),
            )
            sum_net_all += payroll["net_pay"]
            sum_employer_cost_all += payroll["employer_total_cost"]
            overtime_hours = max(
                0.0, hrs + ob_hours - monthly_norm
            )

            has_activity = any((
                hrs, atf_hours, sick_hours, vacation_hours, holiday_hours, ob_hours, ob_amount,
                *payroll.values(),
            ))
            if not has_activity:
                continue

            row_idx = visible_row_idx
            visible_row_idx += 1
            self.table_salary.setRowCount(visible_row_idx)
            item_emp = QTableWidgetItem(str(emp_display_name))
            item_emp.setFlags(item_emp.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table_salary.setItem(row_idx, 0, item_emp)

            item_hrs = QTableWidgetItem(str(hrs))
            item_hrs.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            item_hrs.setFlags(item_hrs.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table_salary.setItem(row_idx, 1, item_hrs)

            for column, hours_value in ((2, atf_hours), (3, sick_hours)):
                item = QTableWidgetItem(f"{hours_value:.1f}")
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table_salary.setItem(row_idx, column, item)
            item_rate = QTableWidgetItem(f"{salary_rate:.2f}")
            item_rate.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table_salary.setItem(row_idx, 4, item_rate)

            ob_details = ob_details_by_employee.get(emp_display_name, {})
            ob_spec = QTableWidgetItem(
                f"{ob_hours:g} tim" + (f"\n{ob_details['display']}" if ob_details else "")
            )
            ob_spec.setData(Qt.ItemDataRole.UserRole, ob_hours)
            ob_spec.setData(Qt.ItemDataRole.UserRole + 1, ob_amount)
            if ob_details:
                ob_spec.setToolTip(ob_details["tooltip"])
            ob_spec.setFlags(ob_spec.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table_salary.setItem(row_idx, 5, ob_spec)

            overtime_item = QTableWidgetItem(f"{overtime_hours:.1f}")
            overtime_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            overtime_item.setFlags(overtime_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table_salary.setItem(row_idx, 6, overtime_item)

            payroll_values = (
                payroll["base_salary"], payroll["vacation_pay"], payroll["atf_pay"],
                payroll["sick_pay"], payroll["tax"], payroll["net_pay"],
                payroll["employer_fee"], payroll["employer_total_cost"],
            )
            for col_i, val in enumerate(payroll_values, start=7):
                item_res = QTableWidgetItem(f"{val:.2f}")
                item_res.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                item_res.setFlags(item_res.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table_salary.setItem(row_idx, col_i, item_res)
            for col_i, hours_value in ((15, vacation_hours), (16, holiday_hours)):
                item = QTableWidgetItem(f"{hours_value:.1f}")
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table_salary.setItem(row_idx, col_i, item)

        self.sal_summary_hours_lbl.setText(f"<b>Рабочие часы: {sum_hrs_all:.1f}</b>")
        self.sal_summary_vacation_lbl.setText(f"<b>Отпуск: {sum_vacation_all:.1f} tim</b>")
        self.sal_summary_ob_lbl.setText(f"<b>OB: {sum_ob_hours_all:g} tim / {sum_ob_amount_all:,.2f} SEK</b>")
        self.sal_summary_net_lbl.setText(f"<b>Nettolön: {sum_net_all:,.2f} SEK</b>")
        self.sal_summary_employer_lbl.setText(f"<b>Arbetskostnad: {sum_employer_cost_all:,.2f} SEK</b>")
        self.table_salary.cellChanged.connect(self.on_salary_cell_changed)

    def on_salary_cell_changed(self, row, col):
        if col == 4:
            emp_item = self.table_salary.item(row, 0)
            rate_item = self.table_salary.item(row, 4)
            if not emp_item or not rate_item:
                return
            emp_name = emp_item.text().strip()
            new_rate = parse_float(rate_item.text(), 0.0)

            conn = get_db_connection()
            cursor = conn.cursor()
            if payroll_ui.enabled(cursor):
                conn.close()
                self.load_salary_table_template()
                QMessageBox.warning(self, "История зарплаты", "Ставку изменяют действием «Ставка с даты», не в расчётной таблице.")
                return
            cursor.execute('''
                INSERT INTO employees (name, salary_rate) VALUES (?, ?)
                ON CONFLICT(name) DO UPDATE SET salary_rate = ?
            ''', (emp_name, new_rate, new_rate))
            conn.commit()
            conn.close()
            
            self.calculate_salary_row(row)
            self.background_sync_with_cloud()

    def calculate_salary_row(self, row_idx):
        conn = get_db_connection()
        try:
            historical = payroll_ui.enabled(conn.cursor())
        finally:
            conn.close()
        if historical:
            return self.load_salary_table_template()
        hrs_item = self.table_salary.item(row_idx, 1)
        atf_item = self.table_salary.item(row_idx, 2)
        sick_item = self.table_salary.item(row_idx, 3)
        rate_item = self.table_salary.item(row_idx, 4)
        ob_item = self.table_salary.item(row_idx, 5)
        if not hrs_item or not atf_item or not sick_item or not rate_item or not ob_item:
            return
        hrs = parse_float(hrs_item.text(), 0.0)
        atf_hours = parse_float(atf_item.text(), 0.0)
        sick_hours = parse_float(sick_item.text(), 0.0)
        salary_rate = parse_float(rate_item.text(), 0.0)
        ob_hours = float(ob_item.data(Qt.ItemDataRole.UserRole) or 0.0)
        ob_amount = float(ob_item.data(Qt.ItemDataRole.UserRole + 1) or 0.0)
        payroll = calculate_payroll_components(
            hrs, atf_hours, sick_hours, salary_rate, ob_amount,
            self.sal_vacation_percent.value(), self.sal_tax_percent.value(),
            self.sal_employer_fee_percent.value(), self.sal_atf_percent.value(),
            self.sal_sick_percent.value(),
        )

        try:
            self.table_salary.cellChanged.disconnect(self.on_salary_cell_changed)
        except TypeError:
            pass

        row_values = (
            payroll["base_salary"], payroll["vacation_pay"], payroll["atf_pay"],
            payroll["sick_pay"], payroll["tax"], payroll["net_pay"],
            payroll["employer_fee"], payroll["employer_total_cost"],
        )
        for c_idx, val in enumerate(row_values, start=7):
            it = QTableWidgetItem(f"{val:.2f}")
            it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table_salary.setItem(row_idx, c_idx, it)

        self.table_salary.cellChanged.connect(self.on_salary_cell_changed)
        
        sum_hrs = sum_atf = sum_sick = sum_vacation = sum_ob_hrs = sum_ob_amount = 0.0
        sum_net = sum_employer_total = 0.0
        for r in range(self.table_salary.rowCount()):
            h_it = self.table_salary.item(r, 1)
            atf_it = self.table_salary.item(r, 2)
            sick_it = self.table_salary.item(r, 3)
            vacation_it = self.table_salary.item(r, 15)
            ob_it = self.table_salary.item(r, 5)
            n_it = self.table_salary.item(r, 12)
            employer_it = self.table_salary.item(r, 14)
            if h_it: sum_hrs += parse_float(h_it.text(), 0.0)
            if atf_it: sum_atf += parse_float(atf_it.text(), 0.0)
            if sick_it: sum_sick += parse_float(sick_it.text(), 0.0)
            if vacation_it: sum_vacation += parse_float(vacation_it.text(), 0.0)
            if n_it: sum_net += parse_float(n_it.text(), 0.0)
            if employer_it: sum_employer_total += parse_float(employer_it.text(), 0.0)
            if ob_it:
                sum_ob_hrs += float(ob_it.data(Qt.ItemDataRole.UserRole) or 0.0)
                sum_ob_amount += float(ob_it.data(Qt.ItemDataRole.UserRole + 1) or 0.0)
            
        self.sal_summary_hours_lbl.setText(f"<b>Рабочие часы: {sum_hrs:.1f}</b>")
        self.sal_summary_vacation_lbl.setText(f"<b>Отпуск: {sum_vacation:.1f} tim</b>")
        self.sal_summary_ob_lbl.setText(f"<b>OB: {sum_ob_hrs:g} tim / {sum_ob_amount:,.2f} SEK</b>")
        self.sal_summary_net_lbl.setText(f"<b>Nettolön: {sum_net:,.2f} SEK</b>")
        self.sal_summary_employer_lbl.setText(f"<b>Arbetskostnad: {sum_employer_total:,.2f} SEK</b>")

    def calculate_salary(self):
        self.load_salary_table_template()

    def export_salary_to_pdf(self):
        if SmartReportApp.salary_period_reversed(self, notify=True):
            return
        if payroll_ui.management_mode(self):
            return payroll_ui.export(self, sys.modules[__name__])
        try:
            conn = get_db_connection()
            try:
                historical = payroll_ui.enabled(conn.cursor())
            finally:
                conn.close()
        except sqlite3.Error as error:
            logger.exception("Salary PDF schema lookup failed")
            QMessageBox.critical(self, "Ошибка экспорта зарплаты", f"Не удалось прочитать зарплатные данные:\n{error}")
            return
        if historical:
            return payroll_ui.export(self, sys.modules[__name__])
        self.load_salary_table_template()
        d_from = self.sal_date_from.text().strip()
        d_to = self.sal_date_to.text().strip()
        if self.table_salary.rowCount() == 0:
            QMessageBox.warning(self, "Löneunderlag", "Нет сотрудников или данных для выбранного периода.")
            return

        os.makedirs(REPORTS_DIR, exist_ok=True)
        base_filename = f"Loneunderlag_{d_from}_till_{d_to}.pdf"
        filepath = os.path.join(REPORTS_DIR, base_filename)
        try:
            receipts = payroll_ui.receipt_attachment(self, sys.modules[__name__])
            styles = getSampleStyleSheet()
            title_style = ParagraphStyle(
                "SalaryReportTitle", parent=styles["Heading1"],
                fontName=DEFAULT_FONT_BOLD, fontSize=16, spaceAfter=6,
            )
            meta_style = ParagraphStyle(
                "SalaryReportMeta", parent=styles["Normal"],
                fontName=DEFAULT_FONT, fontSize=8, leading=11, spaceAfter=3,
            )
            header_style = ParagraphStyle(
                "SalaryReportHeader", parent=styles["Normal"],
                fontName=DEFAULT_FONT_BOLD, fontSize=7, leading=8, wordWrap="CJK",
            )
            cell_style = ParagraphStyle(
                "SalaryReportCell", parent=styles["Normal"],
                fontName=DEFAULT_FONT, fontSize=7, leading=9, wordWrap="CJK",
            )
            labels = [
                "Anställd", "Arbete tim", "ATF tim", "Sjukfrånvaro tim", "Timlön (SEK)",
                "OB timmar / specifikation", "Сверх нормы, ч", "Grundlön + OB (SEK)",
                "Semesterersättning (SEK)", "ATF/KLS (SEK)", "Sjuklön (SEK)",
                "Skatt (SEK)", "Nettolön (SEK)", "Arbetsgivaravgifter (SEK)",
                "Total kostnad (SEK)", "Semestertimmar", "Röda dagar",
            ]
            table_data = [[Paragraph(escape(label), header_style) for label in labels]]
            totals = [0.0] * 17
            for row_idx in range(self.table_salary.rowCount()):
                row_values = []
                for column in range(self.table_salary.columnCount()):
                    item = self.table_salary.item(row_idx, column)
                    text = item.text() if item else ""
                    if column in (0, 5):
                        if column == 0:
                            row_values.append(Paragraph(escape(text), cell_style))
                        else:
                            row_values.append(Paragraph(escape(text).replace("\n", "<br/>"), cell_style))
                    else:
                        numeric_value = parse_float(text, 0.0)
                        row_values.append(f"{numeric_value:.2f}" if column >= 4 else f"{numeric_value:g}")
                        if column in (1, 2, 3, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16):
                            totals[column] += numeric_value
                table_data.append(row_values)

            total_ob_hours = sum(
                float(self.table_salary.item(row, 5).data(Qt.ItemDataRole.UserRole) or 0.0)
                for row in range(self.table_salary.rowCount())
                if self.table_salary.item(row, 5)
            )
            total_ob_amount = sum(
                float(self.table_salary.item(row, 5).data(Qt.ItemDataRole.UserRole + 1) or 0.0)
                for row in range(self.table_salary.rowCount())
                if self.table_salary.item(row, 5)
            )
            totals_row = ["Totalt:"] + [f"{totals[column]:.2f}" for column in range(1, 17)]
            totals_row[4] = ""
            totals_row[5] = f"OB totalt: {total_ob_hours:g} tim / {total_ob_amount:,.2f} SEK"
            table_data.append([
                Paragraph(escape(str(value)), cell_style) if index in (0, 5) else value
                for index, value in enumerate(totals_row)
            ])

            table = LongTable(
                table_data,
                colWidths=[
                    75, 30, 24, 30, 36, 150, 34, 45, 45, 38, 38, 38,
                    40, 45, 45, 34, 34,
                ],
                repeatRows=1,
            )
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2b6cb0")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("FONTNAME", (0, 0), (-1, -1), DEFAULT_FONT),
                ("FONTSIZE", (0, 0), (-1, -1), 7),
                ("GRID", (0, 0), (-1, -2), 0.35, colors.HexColor("#b8c2cc")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.HexColor("#f7f9fb"), colors.white]),
                ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#e8edf2")),
                ("FONTNAME", (0, -1), (-1, -1), DEFAULT_FONT_BOLD),
                ("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor("#2b6cb0")),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ]))
            from io import BytesIO
            payroll_buffer = BytesIO()
            document = SimpleDocTemplate(
                payroll_buffer, pagesize=landscape(A4),
                rightMargin=25, leftMargin=25, topMargin=25, bottomMargin=25,
                title=f"Löneunderlag {d_from}–{d_to}",
            )
            story = [
                report_heading(Paragraph("Löneunderlag", title_style)),
                Paragraph(f"Period: {escape(d_from)} – {escape(d_to)}", meta_style),
                Paragraph(
                    "Semesterersättning: " + f"{self.sal_vacation_percent.value():.2f}%" +
                    " · Preliminär skatt: " + f"{self.sal_tax_percent.value():.2f}%" +
                    " · Arbetsgivaravgifter: " + f"{self.sal_employer_fee_percent.value():.2f}%" +
                    " · ATF/KLS: " + f"{self.sal_atf_percent.value():.2f}%" +
                    " · Sjuklön: " + f"{self.sal_sick_percent.value():.2f}%",
                    meta_style,
                ),
                Spacer(1, 6), table,
            ]
            document.build(story)
            payroll_ui.save_payroll_pdf(Path(filepath), payroll_buffer.getvalue(), receipts)
            QMessageBox.information(self, "Löneunderlag", f"PDF sparad:\n{base_filename}")
        except Exception as error:
            QMessageBox.critical(self, "Löneunderlag", f"Kunde inte skapa PDF: {error}")
            return
        open_saved_pdf(filepath, self, title="Зарплатный отчёт")

    def setup_balance_tab(self):
        from accountant_payments_ui import AccountantPaymentsPage
        from company_debts_ui import DebtsPage
        sections = QTabWidget()
        QVBoxLayout(self.tab_balance).addWidget(sections)
        employees = QWidget()
        sections.addTab(employees, "Сотрудники")
        ledger_path = desktop_auth.app_data_dir() / "company-receivables.sqlite3"
        self.profile_debts = DebtsPage(ledger_path)
        self.profile_accountant = AccountantPaymentsPage(ledger_path)
        sections.addTab(self.profile_debts, "Нам должны")
        sections.addTab(self.profile_accountant, "Бухгалтер")
        layout = QVBoxLayout(employees)
        layout.setSpacing(10)

        total_card = desktop_theme.SectionHeading("balance", "Баланс по всем сотрудникам")
        total_layout = total_card.layout()
        self.balance_total = 0.0
        self.total_sum_label = QLabel("0.00 kr")
        self.total_sum_label.setObjectName("balanceTotal")
        total_layout.addWidget(self.total_sum_label)
        copy_total = QPushButton("Скопировать сумму")
        copy_total.setToolTip("Скопировать число для вставки в калькулятор")
        copy_total.clicked.connect(self.copy_balance_total)
        total_layout.addWidget(copy_total)
        layout.addWidget(total_card)

        summary_card = QFrame()
        summary_card.setObjectName("card")
        summary_layout = QVBoxLayout(summary_card)
        summary_layout.addWidget(QLabel("<b>Текущий баланс (долг) по сотрудникам:</b>"))
        
        self.table_bal_summary = QTableWidget()
        self.table_bal_summary.setColumnCount(3)
        self.table_bal_summary.setHorizontalHeaderLabels(["Сотрудник", "Баланс / Долг (SEK)", "В том числе остаток бонусов (SEK)"])
        self.table_bal_summary.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table_bal_summary.setAlternatingRowColors(True)
        self.table_bal_summary.setMinimumHeight(180)
        self.table_bal_summary.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        summary_layout.addWidget(self.table_bal_summary)
        layout.addWidget(summary_card)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QFormLayout(card)
        card_layout.setSpacing(8)

        self.bal_date = create_date_field(QDate.currentDate().toString("yyyy-MM-dd"))
        self.bal_emp_cb = QComboBox()
        self.bal_emp_cb.setEditable(True)
        self.bal_emp_cb.setMaximumWidth(360)
        self.bal_desc = QLineEdit()
        self.bal_desc.setMaximumWidth(420)
        self.bal_desc.setPlaceholderText("Например: Выдан аванс / Зарплата")
        self.bal_amount = QLineEdit()
        self.bal_amount.setMaximumWidth(220)
        self.bal_amount.setPlaceholderText("Сумма (+ долг, - выплата)")
        amount_row = QHBoxLayout()
        amount_row.addWidget(self.bal_amount)
        calculator = QPushButton("Калькулятор")
        calculator.setToolTip("Открыть калькулятор Windows")
        calculator.clicked.connect(self.open_balance_calculator)
        amount_row.addWidget(calculator)
        amount_row.addStretch()

        card_layout.addRow("Дата:", self.bal_date)
        card_layout.addRow("Сотрудник:", self.bal_emp_cb)
        card_layout.addRow("Описание:", self.bal_desc)
        card_layout.addRow("Изменение (SEK):", amount_row)

        self.add_balance_button = QPushButton("Добавить операцию")
        self.add_balance_button.setObjectName("primaryAction")
        self.add_balance_button.clicked.connect(self.add_balance_entry)
        card_layout.addRow(self.add_balance_button)
        layout.addWidget(card)

        layout.addWidget(QLabel("<b>История операций баланса:</b>"))
        self.table_balance = QTableWidget()
        self.table_balance.setColumnCount(5)
        self.table_balance.setHorizontalHeaderLabels(["Дата", "Сотрудник", "Описание", "Изменение (SEK)", "Действие"])
        self.table_balance.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table_balance.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_balance.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table_balance.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_balance.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_balance.setAlternatingRowColors(True)
        self.table_balance.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_balance.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        layout.addWidget(self.table_balance)
        delete_button = QPushButton("Удалить выбранную операцию")
        delete_button.setObjectName("danger")
        delete_button.clicked.connect(self.delete_balance_entry)
        layout.addWidget(delete_button)

    def open_balance_calculator(self):
        if not QDesktopServices.openUrl(QUrl("calculator:")):
            QMessageBox.warning(self, "Калькулятор", "Не удалось открыть калькулятор Windows.")

    def copy_balance_total(self):
        if self.balance_total is None:
            return
        locale = QLocale.system()
        locale.setNumberOptions(locale.numberOptions() | QLocale.NumberOption.OmitGroupSeparator)
        QApplication.clipboard().setText(locale.toString(self.balance_total, "f", 2))
        self.statusBar().showMessage("Сумма скопирована", 2000)

    def add_balance_entry(self):
        date = self.bal_date.text().strip()
        emp = self.bal_emp_cb.currentText()
        desc = self.bal_desc.text().strip()
        amt = parse_float(self.bal_amount.text(), None)
        if amt is None or not math.isfinite(amt):
            QMessageBox.warning(self, "Баланс", "Введите конечную числовую сумму; NaN и бесконечность недопустимы.")
            return
        if self.__dict__.get("_editing_balance_id") is not None:
            return self.update_balance_entry()
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('INSERT INTO balance (date, employee, description, change_amount) VALUES (?, ?, ?, ?)', (date, emp, desc, amt))
        conn.commit()
        conn.close()
        self.bal_desc.clear()
        self.bal_amount.clear()
        self.load_balance_table()
        return True
    def load_balance_table(self):
        try:
            bonus_entries = list(payroll_carry.bonus_entries(payroll_carry.load(
                payroll_ui.decision_path(sys.modules[__name__]))))
        except (OSError, sqlite3.Error, ValueError, KeyError) as error:
            self.table_balance.setRowCount(0)
            self.table_bal_summary.setRowCount(0)
            self.balance_total = None
            self.total_sum_label.setText("Баланс недоступен")
            QMessageBox.warning(self, "Баланс", f"Не удалось прочитать бонусы сотрудников:\n{error}")
            return
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT employee, SUM(change_amount) as total_bal
            FROM balance
            GROUP BY employee
            HAVING SUM(change_amount) != 0
            ORDER BY SUM(change_amount) DESC
        ''')
        totals = dict(cursor.fetchall())
        bonus_cents = {}
        for _, name, _, cents, _, _ in bonus_entries:
            bonus_cents[name] = bonus_cents.get(name, 0) + cents
        for name, cents in bonus_cents.items():
            totals[name] = totals.get(name, 0) + cents/100
        summary_rows = sorted(((name, total) for name, total in totals.items() if total or bonus_cents.get(name)),
                              key=lambda row: -row[1])
        self.table_bal_summary.setColumnHidden(2, not bonus_entries)
        self.table_bal_summary.setRowCount(len(summary_rows))
        grand_total = 0.0
        for r_idx, row in enumerate(summary_rows):
            emp, total = row[0], row[1]
            grand_total += total
            self.table_bal_summary.setItem(r_idx, 0, QTableWidgetItem(str(emp)))
            self.table_bal_summary.setItem(r_idx, 1, QTableWidgetItem(f"{total:,.2f} kr"))
            self.table_bal_summary.setItem(r_idx, 2, QTableWidgetItem(f"{bonus_cents.get(emp, 0)/100:,.2f} kr"))

        self.balance_total = grand_total
        self.total_sum_label.setText(f"{grand_total:,.2f} kr")
        cursor.execute("SELECT id, date, employee, description, change_amount FROM balance ORDER BY id DESC")
        rows = cursor.fetchall()
        conn.close()
        history = [(*row, None, None) for row in rows]
        if bonus_entries:
            history.extend((None, day, emp, desc, cents/100, record, payment)
                           for day, emp, desc, cents, record, payment in reversed(bonus_entries))
            history.sort(key=lambda entry: entry[1], reverse=True)
        self.table_balance.setRowCount(0)
        self.table_balance.setRowCount(len(history))
        for row_idx, (balance_id, date, employee, description, amount, record, payment) in enumerate(history):
            date_item = QTableWidgetItem(str(date))
            if balance_id is not None:
                date_item.setData(Qt.ItemDataRole.UserRole, int(balance_id))
            self.table_balance.setItem(row_idx, 0, date_item)
            self.table_balance.setItem(row_idx, 1, QTableWidgetItem(str(employee)))
            self.table_balance.setItem(row_idx, 2, QTableWidgetItem(str(description)))
            self.table_balance.setItem(row_idx, 3, QTableWidgetItem(f"{float(amount):,.2f} SEK"))
            if record:
                remaining = payroll_carry.bonus_remaining(record)
                action = "Отменить отметку" if payment else "Отметить выплату…" if remaining else "Выплачено"
                edit_button = QPushButton(action)
                edit_button.setEnabled(bool(payment or remaining))
                edit_button.setToolTip(f"Остаток этого бонуса: {remaining/100:,.2f} SEK")
                edit_button.clicked.connect(lambda _checked=False, r=record, p=payment:
                                            payroll_ui.bonus_payment(self, sys.modules[__name__], r, p))
            else:
                edit_button = QPushButton("Изменить")
                edit_button.clicked.connect(lambda _checked=False, row_id=int(balance_id): self.edit_balance_entry(row_id))
            self.table_balance.setCellWidget(row_idx, 4, edit_button)
    def _api_load_expense_document_filters(self, *_):
        object_selected = self.exp_filter_object.currentData() if hasattr(self, "exp_filter_object") else None
        supplier_selected = self.exp_filter_supplier.currentData() if hasattr(self, "exp_filter_supplier") else None
        try:
            object_result = request_expense_api("GET", "/api/expense-objects")
            document_result = request_expense_api("GET", "/api/expense-documents")
            objects = object_result["objects"]
            suppliers = document_result["suppliers"]
            self._expense_objects = objects
            self._expense_suppliers = suppliers
            self.exp_api_status_lbl.setText("Общий реестр доступен. Локальные документы не переносились.")
        except Exception as error:
            self.exp_api_status_lbl.setText(f"Общий реестр недоступен: {error}")
            return

        self.exp_filter_object.blockSignals(True)
        self.exp_filter_object.clear()
        self.exp_filter_object.addItem("Все объекты", None)
        for row in objects:
            label = str(row["name"])
            if row.get("markning"):
                label += f" ({row['markning']})"
            if row.get("company"):
                label += f" · {row['company']}"
            self.exp_filter_object.addItem(label, int(row["id"]))
        object_index = self.exp_filter_object.findData(object_selected)
        self.exp_filter_object.setCurrentIndex(max(0, object_index))
        self.exp_filter_object.blockSignals(False)

        self.exp_filter_supplier.blockSignals(True)
        self.exp_filter_supplier.clear()
        self.exp_filter_supplier.addItem("Все поставщики", None)
        for supplier_name in suppliers:
            self.exp_filter_supplier.addItem(str(supplier_name), str(supplier_name))
        supplier_index = self.exp_filter_supplier.findData(supplier_selected)
        self.exp_filter_supplier.setCurrentIndex(max(0, supplier_index))
        self.exp_filter_supplier.blockSignals(False)

    def _api_load_expense_documents(self, *_):
        if not hasattr(self, "table_supplier_documents"):
            return
        date_from = self.exp_date_from.text().strip()
        date_to = self.exp_date_to.text().strip()
        self.exp_period_label.setText(f"Архив за {date_from} — {date_to}; фильтр по дате документа")
        if date_from > date_to:
            for label in (self.exp_docs_net_lbl, self.exp_docs_vat_lbl, self.exp_docs_gross_lbl, self.exp_docs_unallocated_lbl):
                label.setText("0.00")
            self.exp_docs_review_lbl.setText("0")
            self.table_supplier_documents.setRowCount(0)
            return

        params = {"date_from": date_from, "date_to": date_to}
        object_id = self.exp_filter_object.currentData()
        if object_id is not None:
            params["object_id"] = int(object_id)
        supplier_name = self.exp_filter_supplier.currentData()
        try:
            result = request_expense_api("GET", "/api/expense-documents", params=params)
            rows = result["documents"]
        except Exception as error:
            self.exp_api_status_lbl.setText(f"Не удалось загрузить общий архив: {error}")
            self.table_supplier_documents.setRowCount(0)
            return
        if supplier_name:
            rows = [row for row in rows if row["supplier_name"] == supplier_name]

        net_totals: dict[str, Decimal] = {}
        vat_totals: dict[str, Decimal] = {}
        gross_totals: dict[str, Decimal] = {}
        unallocated_totals: dict[str, Decimal] = {}
        review_count = 0
        for row in rows:
            currency = str(row["currency_code"] or "UNKNOWN")
            if row["verification_status"] != "confirmed":
                review_count += 1
            else:
                for field, totals in (("net_amount", net_totals), ("vat_amount", vat_totals), ("gross_amount", gross_totals)):
                    amount = parse_decimal(row[field])
                    if amount is not None:
                        totals[currency] = totals.get(currency, Decimal(0)) + amount
            for field, totals in (("unallocated_gross", unallocated_totals),):
                amount = parse_decimal(row[field])
                if amount is not None:
                    totals[currency] = totals.get(currency, Decimal(0)) + amount

        self.exp_docs_net_lbl.setText(self._format_currency_totals(net_totals))
        self.exp_docs_vat_lbl.setText(self._format_currency_totals(vat_totals))
        self.exp_docs_gross_lbl.setText(self._format_currency_totals(gross_totals))
        self.exp_docs_unallocated_lbl.setText(self._format_currency_totals(unallocated_totals))
        self.exp_docs_review_lbl.setText(str(review_count))

        self.table_supplier_documents.setRowCount(len(rows))
        verification_labels = {
            "draft": "Черновик", "requires_review": "Требует проверки", "confirmed": "Подтверждён",
        }
        for row_index, row in enumerate(rows):
            object_names = sorted({str(item["object_name"]) for item in row["allocations"]})
            object_label = ", ".join(object_names) if object_names else "Без объекта"
            values = (
                row["id"], row["document_date"] or "—", row["supplier_name"] or "Не указан",
                row["invoice_number"] or "—", object_label,
                f"{row['net_amount']} {row['currency_code']}" if row["net_amount"] else "—",
                f"{row['vat_amount']} {row['currency_code']}" if row["vat_amount"] else "—",
                f"{row['gross_amount']} {row['currency_code']}" if row["gross_amount"] else "—",
                f"{row['unallocated_gross']} {row['currency_code']}" if row["unallocated_gross"] else "0.00",
                verification_labels.get(str(row["verification_status"]), str(row["verification_status"])),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column in (2, 3, 4, 9):
                    item.setToolTip(str(value))
                self.table_supplier_documents.setItem(row_index, column, item)
            self.table_supplier_documents.item(row_index, 0).setData(Qt.ItemDataRole.UserRole, row)
        self.exp_docs_warning_lbl.clear()
        self.exp_docs_warning_lbl.hide()

    def _api_upload_expense_document(self, *_):
        path, _ = QFileDialog.getOpenFileName(
            self, "Загрузить счёт или чек", "",
            "Документы (*.pdf *.png *.jpg *.jpeg *.tif *.tiff *.bmp)",
        )
        if not path:
            return
        try:
            extraction = extract_local_document(path)
            fields = parse_document_text(extraction.text)
            page_texts = extraction.pages or (extraction.text,)
            allocation_proposal = parse_project_order_allocations([
                {"source": Path(path).name, "page": page + 1, "text": page_text}
                for page, page_text in enumerate(page_texts)
            ])
        except Exception as error:
            QMessageBox.warning(self, "Документ не прочитан", str(error))
            return
        fields["raw_text"] = extraction.text
        fields["expense_category"] = fields.get("expense_category") or "Прочие накладные расходы"
        fields["ocr_method"] = extraction.method
        fields["ocr_confidence"] = extraction.confidence
        fields["order_proposals"] = allocation_proposal["orders"]
        fields["order_proposal_warnings"] = allocation_proposal["warnings"]
        fields["order_proposal_requires_review"] = allocation_proposal["requires_review"]
        fields["client_id"] = str(uuid.uuid4())
        if extraction.confidence is not None and extraction.confidence < 0.65:
            fields["review_reasons"].append("низкая уверенность OCR; проверьте все поля")
        suggestion_source = extraction.pages
        marker_evidence = object_marker_evidence(suggestion_source)
        incomplete_pages = pages_with_insufficient_text(suggestion_source)
        marker_warning = None
        if not suggestion_source:
            marker_warning = "Страницы оригинала не получены; сверьте документ вручную."
        elif incomplete_pages:
            pages = ", ".join(map(str, incomplete_pages))
            marker_warning = (
                f"На страницах {pages} не удалось проверить полный текст; "
                "сверьте документ вручную."
            )
        suggestions = (
            match_objects(suggestion_source, self._expense_object_candidates())
            if marker_warning is None else []
        )
        self._api_expense_document_review_dialog(
            None, path, fields, suggestions, None, marker_evidence=marker_evidence,
            marker_warning=marker_warning,
        )

    def _download_expense_original(self, document):
        if not has_sync_credentials():
            raise RuntimeError("Не задан ключ доступа к общему реестру документов: выполните вход.")
        document_id = int(document["id"])
        suffix = Path(document.get("original_name") or "document.pdf").suffix.casefold()
        if suffix not in {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}:
            suffix = ".pdf"
        response = requests.get(
            f"{CLOUD_URL.rstrip('/')}/api/expense-documents/{document_id}/original",
            headers=sync_headers(), timeout=30, stream=True,
        )
        response.raise_for_status()
        path = Path(self._expense_temp_directory.name) / f"{document_id}{suffix}"
        with path.open("wb") as destination:
            shutil.copyfileobj(response.raw, destination)
        return str(path)

    def _api_expense_document_review_dialog(
        self, document_id, source_path, fields, suggestions, existing_allocations,
        source_paths=None, preview_paths=None, marker_evidence=None, marker_warning=None,
    ):
        non_invoice_type = fields.get("non_invoice_document_type") or non_invoice_document_type(
            str(fields.get("raw_text") or fields.get("recognized_text") or "")
        )
        new_paths = list(source_paths if source_paths is not None else ([source_path] if source_path else []))
        paths = list(preview_paths or new_paths)
        dialog = QDialog(self)
        dialog.setWindowTitle("Фактура и распределение" if document_id is None else f"Фактура #{document_id}")
        dialog.resize(1120, 760)
        dialog.setWindowFlags(
            dialog.windowFlags()
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        dialog.setSizeGripEnabled(True)
        layout = QVBoxLayout(dialog)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)
        is_transfer_receipt = (
            fields.get("document_type") == "transfer_receipt"
            or str(fields.get("expense_category") or "").strip().casefold() == "квитанция перевода"
        )
        preview_panel = QWidget()
        preview_layout = QVBoxLayout(preview_panel)
        preview_layout.setContentsMargins(0, 0, 4, 0)
        preview_controls = QHBoxLayout()
        preview_view = None
        preview_pixmap = QPixmap()
        if source_path:
            try:
                preview_pixmap = load_document_preview_pixmap(source_path)
            except Exception as error:
                preview_error = str(error)
            else:
                preview_error = "Предпросмотр оригинала недоступен."
        else:
            preview_error = "Оригинал не загружен."

        if not preview_pixmap.isNull():
            preview_view = ZoomableDocumentView(preview_pixmap, preview_panel)
            preview_view.setMinimumWidth(280)
            preview_layout.addWidget(preview_view, 1)
            for label, callback in (
                ("−", lambda: preview_view.zoom(1 / 1.2)),
                ("По ширине", preview_view.fit_width),
                ("100%", preview_view.show_original_size),
                ("+", lambda: preview_view.zoom(1.2)),
            ):
                button = QPushButton(label)
                button.clicked.connect(callback)
                preview_controls.addWidget(button)

            def open_large_preview():
                DocumentGalleryDialog(paths, Path(source_path).name, dialog).exec()

            open_large_button = QPushButton("Открыть отдельно")
            open_large_button.setToolTip("Открыть оригинал в отдельном изменяемом окне")
            open_large_button.clicked.connect(open_large_preview)
            preview_controls.addWidget(open_large_button)
            preview_controls.addStretch()
            preview_layout.insertLayout(0, preview_controls)
        else:
            preview_message = QLabel(preview_error)
            preview_message.setAlignment(Qt.AlignmentFlag.AlignCenter)
            preview_message.setWordWrap(True)
            preview_layout.addWidget(preview_message, 1)
        splitter.addWidget(preview_panel)

        form_widget = QWidget()
        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_scroll.setWidget(form_widget)
        form = QFormLayout(form_widget)
        supplier = QComboBox()
        supplier.setEditable(True)
        supplier.addItems(getattr(self, "_expense_suppliers", []))
        supplier.setCurrentText(str(fields.get("supplier_name") or ""))
        invoice_number = QLineEdit(str(fields.get("invoice_number") or ""))
        document_date = QLineEdit(str(fields.get("document_date") or ""))
        document_date.setPlaceholderText("YYYY-MM-DD")
        currency = QComboBox()
        currency.setEditable(True)
        currency.addItems(["SEK", "EUR", "NOK", "DKK", "USD", "GBP", "CHF", "PLN", "UNKNOWN"])
        currency.setCurrentText(str(fields.get("currency_code") or "SEK"))
        net_amount = QLineEdit(str(fields.get("net_amount") or ""))
        vat_amount = QLineEdit(str(fields.get("vat_amount") or ""))
        gross_amount = QLineEdit(str(fields.get("gross_amount") or ""))
        document_comment = QTextEdit(str(fields.get("document_comment") or ""))
        document_comment.setMaximumHeight(80)
        form.addRow("Поставщик:", supplier)
        form.addRow("Номер документа:", invoice_number)
        form.addRow("Дата документа:", document_date)
        form.addRow("Валюта:", currency)
        form.addRow("Сумма без НДС:", net_amount)
        form.addRow("НДС:", vat_amount)
        form.addRow("Сумма с НДС:", gross_amount)
        form.addRow("Комментарий:", document_comment)
        if is_transfer_receipt:
            transfer_note = QLabel(
                "Распознана квитанция перевода. Дата и сумма взяты из текста; "
                "Lunar не подставлен как поставщик, НДС не рассчитывался. Запись требует проверки."
            )
            transfer_note.setWordWrap(True)
            form.addRow("Проверка документа:", transfer_note)
        if non_invoice_type:
            note = QLabel(
                "Подтверждение заказа нельзя подтвердить как расход. Загрузите фактуру или чек."
                if non_invoice_type == "order_confirmation"
                else "Решение о транспортном налоге не является фактурой; получатель не считается поставщиком."
            )
            note.setWordWrap(True)
            form.addRow("Тип документа:", note)

        marker_evidence = marker_evidence or []
        evidence_groups = {}
        evidence_labels = []
        for evidence in marker_evidence:
            evidence_groups.setdefault(evidence["normalized"], []).append(evidence)
            page = f", стр. {evidence['page']}" if evidence.get("page") else ""
            evidence_labels.append(f"{evidence['value']} — {evidence['label']}{page}")
        evidence_text = "; ".join(dict.fromkeys(evidence_labels))
        suggestion_details = "; ".join(
            f"{item['name']} ({item.get('markning') or 'без маркировки'}): {item['reason']}"
            for item in suggestions
        )
        if marker_warning:
            conflict = " Найдены разные маркировки:" if len(evidence_groups) > 1 else " Маркировки:"
            details = f"{conflict} {evidence_text}." if evidence_text else ""
            suggestion_text = (
                marker_warning + details
                + " Объект не выбран, распределение не выполнено автоматически."
            )
        elif len(evidence_groups) > 1:
            suggestion_text = (
                f"В оригинале найдены разные маркировки: {evidence_text}. "
                "Сверьте их по страницам; объект и сумма автоматически не распределены."
            )
        elif evidence_text:
            suggestion_text = (
                f"Маркировка в оригинале: {evidence_text}. "
                "Объект не выбран, распределение не выполнено автоматически."
            )
        elif suggestions:
            suggestion_text = (
                "Есть текстовое совпадение. Объект не выбран, распределение не выполнено автоматически."
            )
        else:
            suggestion_text = "Совпадение не найдено; объект выберите вручную."
        if suggestion_details:
            suggestion_text += "\nКандидаты: " + suggestion_details
        suggestion_label = QLabel(suggestion_text)
        suggestion_label.setTextFormat(Qt.TextFormat.PlainText)
        suggestion_label.setWordWrap(True)
        form.addRow("Предложение объекта:", suggestion_label)

        recognized_text = QTextEdit(str(fields.get("raw_text") or fields.get("recognized_text") or ""))
        recognized_text.setReadOnly(True)
        recognized_text.setMaximumHeight(120)
        form.addRow("Текст распознавания:", recognized_text)
        reasons = "; ".join(fields.get("review_reasons") or [])
        if reasons:
            reason_label = QLabel(reasons)
            reason_label.setWordWrap(True)
            form.addRow("Проверьте:", reason_label)

        objects = list(self.incoming_allocation_objects())
        object_combos = []
        archive_toggle = QCheckBox("Показать архивные")
        archive_toggle.setObjectName("expenseShowArchivedObjects")

        def refresh_object_combos():
            for combo in object_combos:
                if sip.isdeleted(combo):
                    continue
                combo.set_object_choices(
                    objects, selected=combo.currentData(),
                    show_archived=archive_toggle.isChecked(),
                    placeholder="Выберите объект",
                )

        archive_toggle.toggled.connect(refresh_object_combos)
        order_proposals = [dict(item) for item in fields.get("order_proposals") or []]
        order_table = QTableWidget()
        order_table.setObjectName("expenseOrderProposals")
        order_table.setColumnCount(9)
        order_table.setHorizontalHeaderLabels([
            "Proj.nr.", "Order ID", "Объект", "Net", "VAT заказа", "Gross",
            "Категория", "Пояснение", "Источник",
        ])
        order_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        order_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        order_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for column in (3, 4, 5, 6, 8):
            order_table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        try:
            supplier_links = request_expense_api(
                "GET", "/api/expense-project-code-links",
                params={"supplier_name": supplier.currentText().strip()},
            ).get("links", [])
        except Exception:
            supplier_links = []
        mapped_objects = {
            normalize_object_marking(str(link.get("project_code") or "")): int(link["object_id"])
            for link in supplier_links if link.get("object_id") is not None
        }

        def add_order_proposal(proposal):
            signals_blocked = order_table.blockSignals(True)
            row = order_table.rowCount()
            order_table.insertRow(row)
            order_table.setItem(row, 0, QTableWidgetItem(str(proposal.get("project_code") or "")))
            order_table.setItem(row, 1, QTableWidgetItem(str(proposal.get("order_id") or "")))
            object_combo = ObjectPickerComboBox()
            object_combo.set_object_choices(
                objects, selected=None, show_archived=archive_toggle.isChecked(),
                placeholder="Выберите объект",
            )
            object_combos.append(object_combo)
            code = normalize_object_marking(str(proposal.get("project_code") or ""))
            suggested_ids = {
                int(item["id"]) for item in objects
                if not is_service_category(item)
                and object_marking_matches(str(proposal.get("project_code") or ""), item.get("markning"))
            }
            mapped_id = mapped_objects.get(code)
            if mapped_id is not None and any(
                int(item["id"]) == mapped_id and not is_service_category(item) for item in objects
            ):
                suggested_ids.add(mapped_id)
            if suggested_ids:
                labels = [
                    f"{item['name']} ({item.get('markning') or 'без маркировки'})"
                    + (f" · {item.get('company')}" if item.get("company") else "")
                    for item in objects if int(item["id"]) in suggested_ids
                ]
                object_combo.setToolTip(
                    "Предложение по маркировке; объект не выбран. Варианты: " + "; ".join(labels)
                )
            order_table.setCellWidget(row, 2, object_combo)
            order_table.setItem(row, 3, QTableWidgetItem(str(proposal.get("net_amount") or "")))
            order_table.setItem(row, 4, QTableWidgetItem(str(proposal.get("vat_amount") or "")))
            gross_item = QTableWidgetItem("")
            gross_item.setFlags(gross_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            order_table.setItem(row, 5, gross_item)
            category_value = proposal.get("expense_category")
            if (proposal.get("expense_category_source") != "user"
                    or category_value not in EXPENSE_CATEGORIES[:-1]):
                category_value = CATEGORY_UNCLASSIFIED
            category_combo = QComboBox()
            category_combo.addItems(EXPENSE_CATEGORIES)
            category_combo.setCurrentText(category_value)
            order_table.setCellWidget(row, 6, category_combo)
            category_note = QLineEdit(str(proposal.get("note") or ""))
            category_note.setPlaceholderText("Содержание или ссылка на спецификацию")
            order_table.setCellWidget(row, 7, category_note)
            sources = proposal.get("sources") or []
            page = int(sources[0].get("page") or 1) if sources else 1
            source_pages = ", ".join(dict.fromkeys(str(source.get("page")) for source in sources))
            attachment_index = int(sources[0].get("attachment_index") or 0) if sources else 0
            source_button = QPushButton(f"Стр. {source_pages}" if sources else "Нет страницы")
            source_button.setEnabled(bool(paths and sources and 0 <= attachment_index < len(paths)))
            if sources:
                source_button.setToolTip("\n".join(
                    f"{source.get('source')}, стр. {source.get('page')}, строка {source.get('line')}: {source.get('text') or ''}"
                    for source in sources
                ))
            if paths and sources and 0 <= attachment_index < len(paths):
                source_button.clicked.connect(
                    lambda _checked=False, page_number=page, file_index=attachment_index: DocumentGalleryDialog(
                        paths, f"Источник · страница {page_number}", dialog,
                        initial_page=page_number - 1, initial_attachment=file_index,
                    ).exec()
                )
            order_table.setCellWidget(row, 8, source_button)
            order_table.blockSignals(signals_blocked)

        for proposal in order_proposals:
            add_order_proposal(proposal)
        proposal_status = QLabel()
        proposal_status.setWordWrap(True)
        proposal_warnings = list(fields.get("order_proposal_warnings") or [])

        def update_order_proposal_totals(*args):
            if len(args) == 2 and args[1] == 5:
                return
            net_total = Decimal(0)
            vat_total = Decimal(0)
            gross_total = Decimal(0)
            missing_vat = []
            for row in range(order_table.rowCount()):
                net_item = order_table.item(row, 3)
                vat_item = order_table.item(row, 4)
                net_value = parse_decimal(net_item.text() if net_item else None)
                vat_value = parse_decimal(vat_item.text() if vat_item else None)
                gross_item = order_table.item(row, 5)
                gross_value = net_value + vat_value if net_value is not None and vat_value is not None else None
                gross_item.setText(decimal_text(gross_value) or "")
                if net_value is not None:
                    net_total += net_value
                if vat_value is not None:
                    vat_total += vat_value
                else:
                    missing_vat.append(str(order_table.item(row, 1).text() or row + 1))
                if gross_value is not None:
                    gross_total += gross_value
            messages = list(proposal_warnings)
            if missing_vat:
                messages.append("VAT не указан для заказов: " + ", ".join(missing_vat))
            if order_table.rowCount():
                messages.append(
                    f"Итого предложения: net {decimal_text(net_total)}, VAT {decimal_text(vat_total)}, "
                    f"gross {decimal_text(gross_total)}"
                )
            proposal_status.setText("\n".join(messages))

        order_table.cellChanged.connect(update_order_proposal_totals)
        update_order_proposal_totals()
        if order_proposals:
            form.addRow("Объекты распределения:", archive_toggle)
            form.addRow("Распределение по заказам:", order_table)
            form.addRow("Проверка заказов:", proposal_status)
        orders_reviewed = QCheckBox("Строки заказов и VAT сверены с оригиналом")
        orders_reviewed.setObjectName("expenseOrdersReviewed")
        order_buttons = QHBoxLayout()
        add_order_button = QPushButton("Добавить заказ")
        add_order_button.setObjectName("expenseAddOrder")
        remove_order_button = QPushButton("Удалить заказ")
        remove_order_button.setObjectName("expenseRemoveOrder")
        order_buttons.addWidget(add_order_button)
        order_buttons.addWidget(remove_order_button)
        order_controls = QWidget()
        order_controls.setLayout(order_buttons)
        if order_proposals:
            form.addRow(order_controls)
            form.addRow(orders_reviewed)

        def add_empty_order():
            proposal = {
                "project_code": "", "order_id": "", "sources": [], "ambiguous": False,
                "expense_category": CATEGORY_UNCLASSIFIED,
                "expense_category_source": "unclassified",
            }
            order_proposals.append(proposal)
            add_order_proposal(proposal)
            update_order_proposal_totals()

        def remove_order():
            row = order_table.currentRow()
            if row >= 0:
                order_table.removeRow(row)
                order_proposals.pop(row)
                update_order_proposal_totals()

        add_order_button.clicked.connect(add_empty_order)
        remove_order_button.clicked.connect(remove_order)

        allocation_table = QTableWidget()
        allocation_table.setColumnCount(4)
        allocation_table.setHorizontalHeaderLabels([
            "Объект", "Сумма с НДС", "Категория", "Пояснение / источник",
        ])
        allocation_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        allocation_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)

        def add_allocation(allocation=None):
            allocation = allocation or {}
            row = allocation_table.rowCount()
            allocation_table.insertRow(row)
            object_combo = ObjectPickerComboBox()
            selected_object = allocation.get("object_id")
            object_combo.set_object_choices(
                objects, selected=selected_object,
                show_archived=archive_toggle.isChecked(),
                placeholder="Выберите объект",
            )
            object_combos.append(object_combo)
            allocation_table.setCellWidget(row, 0, object_combo)
            allocation_table.setItem(row, 1, QTableWidgetItem(str(allocation.get("gross_amount") or "")))
            category_value = allocation.get("expense_category")
            if (allocation.get("expense_category_source") != "user"
                    or category_value not in EXPENSE_CATEGORIES[:-1]):
                category_value = CATEGORY_UNCLASSIFIED
            category_combo = QComboBox()
            category_combo.addItems(EXPENSE_CATEGORIES)
            category_combo.setCurrentText(category_value)
            allocation_table.setCellWidget(row, 2, category_combo)
            allocation_note = QLineEdit(str(allocation.get("note") or ""))
            allocation_note.setPlaceholderText("Строка, страница или спецификация")
            allocation_table.setCellWidget(row, 3, allocation_note)

        for allocation in existing_allocations or []:
            add_allocation(allocation)
        allocation_buttons = QHBoxLayout()
        add_button = QPushButton("Добавить объект")
        remove_button = QPushButton("Удалить строку")
        allocation_buttons.addWidget(add_button)
        allocation_buttons.addWidget(remove_button)
        allocation_box = QVBoxLayout()
        allocation_box.addWidget(allocation_table)
        allocation_box.addLayout(allocation_buttons)
        allocation_container = QWidget()
        allocation_container.setLayout(allocation_box)
        if not order_proposals:
            form.addRow("Объекты распределения:", archive_toggle)
        form.addRow("Распределение:", allocation_container)

        total_label = QLabel()
        allocated_label = QLabel()
        unallocated_label = QLabel()
        form.addRow("Итого по документу:", total_label)
        form.addRow("Распределено:", allocated_label)
        form.addRow("Не распределено:", unallocated_label)

        def update_allocation_totals(*_):
            total = parse_decimal(gross_amount.text()) or Decimal(0)
            allocated = Decimal(0)
            for row in range(allocation_table.rowCount()):
                amount_item = allocation_table.item(row, 1)
                allocated += parse_decimal(amount_item.text() if amount_item else None) or Decimal(0)
            total_label.setText(decimal_text(total) or "—")
            allocated_label.setText(decimal_text(allocated) or "0.00")
            unallocated_label.setText(decimal_text(total - allocated) or "—")

        add_button.clicked.connect(lambda: add_allocation())
        remove_button.clicked.connect(
            lambda: allocation_table.removeRow(allocation_table.currentRow())
            if allocation_table.currentRow() >= 0 else None
        )
        allocation_table.cellChanged.connect(update_allocation_totals)
        gross_amount.textChanged.connect(update_allocation_totals)
        update_allocation_totals()
        splitter.addWidget(form_scroll)
        splitter.setSizes([450, 650])
        layout.addWidget(splitter, 1)

        actions = QHBoxLayout()
        save_draft = QPushButton("Сохранить черновик")
        save_review = QPushButton("Сохранить: требует проверки")
        confirm = QPushButton("Подтвердить")
        confirm.setObjectName("expenseOrdersConfirm")
        cancel = QPushButton("Отмена")
        if is_transfer_receipt:
            save_draft.setEnabled(False)
            save_draft.setToolTip("Квитанцию перевода следует сохранить со статусом «Требует проверки».")
            save_review.setText("Сохранить квитанцию: требует проверки")
            confirm.setEnabled(False)
            confirm.setToolTip("Квитанцию перевода нельзя подтверждать как фактуру.")
        if non_invoice_type:
            confirm.setEnabled(False)
            confirm.setToolTip(
                "Подтверждение заказа нельзя подтвердить как расход."
                if non_invoice_type == "order_confirmation"
                else "Решение о транспортном налоге нельзя подтвердить как фактуру."
            )
        maximize_button = QPushButton("На весь экран")
        maximize_button.clicked.connect(
            lambda: dialog.showNormal() if dialog.isMaximized() else dialog.showMaximized()
        )
        actions.insertWidget(0, maximize_button)
        for button in (save_draft, save_review, confirm, cancel):
            actions.addWidget(button)
        layout.addLayout(actions)
        desktop_theme.adapt_box_layout(self.tab_object_expenses, actions, compact_width=980)

        def save_document(status):
            if is_transfer_receipt and status != "requires_review":
                QMessageBox.warning(
                    dialog, "Требуется проверка",
                    "Квитанция перевода не является фактурой и сохраняется только со статусом «Требует проверки».",
                )
                return
            if status == "confirmed" and non_invoice_type:
                QMessageBox.warning(
                    dialog, "Тип документа",
                    "Подтверждение заказа нельзя подтвердить как расход. Загрузите фактуру или чек."
                    if non_invoice_type == "order_confirmation"
                    else "Решение о транспортном налоге нельзя подтвердить как фактуру.",
                )
                return
            net_value = parse_decimal(net_amount.text())
            vat_value = parse_decimal(vat_amount.text())
            gross_value = parse_decimal(gross_amount.text())
            date_value = document_date.text().strip() or None
            if date_value:
                try:
                    datetime.strptime(date_value, "%Y-%m-%d")
                except ValueError:
                    QMessageBox.warning(dialog, "Дата", "Дата документа должна быть в формате YYYY-MM-DD.")
                    return
            if status == "confirmed":
                if not supplier.currentText().strip() or not date_value or None in (net_value, vat_value, gross_value):
                    QMessageBox.warning(dialog, "Документ", "Для подтверждения заполните поставщика, дату и все три суммы.")
                    return
                if currency.currentText().strip().upper() == "UNKNOWN":
                    QMessageBox.warning(dialog, "Валюта", "Для подтверждения выберите валюту документа.")
                    return
                rounded_net = Decimal(decimal_text(net_value))
                rounded_vat = Decimal(decimal_text(vat_value))
                rounded_gross = Decimal(decimal_text(gross_value))
                if rounded_net + rounded_vat != rounded_gross:
                    QMessageBox.warning(dialog, "Суммы", "Нетто и НДС не совпадают с итогом документа.")
                    return

            proposal_rows = []
            for row in range(order_table.rowCount()):
                proposal = dict(order_proposals[row])
                object_combo = order_table.cellWidget(row, 2)
                for column in (3, 4):
                    raw_value = order_table.item(row, column).text().strip()
                    if raw_value and parse_decimal(raw_value) is None:
                        QMessageBox.warning(dialog, "Заказы", f"Проверьте net/VAT в строке {row + 1}.")
                        return
                proposal.update({
                    "project_code": order_table.item(row, 0).text().strip(),
                    "order_id": order_table.item(row, 1).text().strip(),
                    "object_id": object_combo.currentData() if object_combo else None,
                    "net_amount": decimal_text(parse_decimal(order_table.item(row, 3).text())),
                    "vat_amount": decimal_text(parse_decimal(order_table.item(row, 4).text())),
                    "gross_amount": decimal_text(parse_decimal(order_table.item(row, 5).text())),
                    "expense_category": order_table.cellWidget(row, 6).currentText(),
                    "expense_category_source": (
                        "user" if order_table.cellWidget(row, 6).currentText() != CATEGORY_UNCLASSIFIED
                        else "unclassified"
                    ),
                    "expense_category_evidence": (
                        "Явный выбор пользователя"
                        if order_table.cellWidget(row, 6).currentText() != CATEGORY_UNCLASSIFIED else ""
                    ),
                    "note": order_table.cellWidget(row, 7).text().strip(),
                    "ambiguous": bool(proposal.get("ambiguous")) and not orders_reviewed.isChecked(),
                })
                proposal_rows.append(proposal)

            allocation_rows = []
            manual_row_count = 0 if status == "confirmed" and fields.get("order_proposals") else allocation_table.rowCount()
            for row in range(manual_row_count):
                combo = allocation_table.cellWidget(row, 0)
                amount_item = allocation_table.item(row, 1)
                raw_amount = amount_item.text().strip() if amount_item else ""
                amount = parse_decimal(raw_amount)
                if not raw_amount:
                    continue
                if amount is None:
                    QMessageBox.warning(dialog, "Распределение", f"Проверьте сумму в строке {row + 1}.")
                    return
                object_id = combo.currentData() if combo else None
                if object_id is None:
                    QMessageBox.warning(dialog, "Объект", f"Выберите объект в строке {row + 1}.")
                    return
                category = allocation_table.cellWidget(row, 2).currentText()
                allocation_rows.append({
                    "object_id": int(object_id), "gross_amount": amount,
                    "expense_category": category,
                    "expense_category_source": "user" if category != CATEGORY_UNCLASSIFIED else "unclassified",
                    "expense_category_evidence": (
                        "Явный выбор пользователя" if category != CATEGORY_UNCLASSIFIED else ""
                    ),
                    "note": allocation_table.cellWidget(row, 3).text().strip(),
                })
            if status == "confirmed" and fields.get("order_proposals"):
                if not orders_reviewed.isChecked():
                    QMessageBox.warning(dialog, "Заказы", "Сверьте строки заказов и VAT с оригиналом.")
                    return
                try:
                    allocation_rows = build_project_order_allocations(
                        proposal_rows, net_value, vat_value, gross_value,
                    )
                except ValueError as error:
                    QMessageBox.warning(dialog, "Распределение по заказам", str(error))
                    return
            if allocation_rows:
                valid, message = validate_allocations(gross_value or Decimal(0), allocation_rows)
                if not valid:
                    QMessageBox.warning(dialog, "Распределение", message)
                    return

            payload = {
                "client_id": fields.get("client_id") or str(uuid.uuid4()),
                "supplier_name": supplier.currentText().strip(),
                "invoice_number": invoice_number.text().strip(),
                "document_date": date_value,
                "currency_code": currency.currentText().strip().upper() or "SEK",
                "net_amount": decimal_text(net_value),
                "vat_amount": decimal_text(vat_value),
                "gross_amount": decimal_text(gross_value),
                "expense_category": CATEGORY_UNCLASSIFIED,
                "document_comment": document_comment.toPlainText().strip(),
                "verification_status": status,
                "recognized_text": fields.get("raw_text") or fields.get("recognized_text") or "",
                "allocations": allocation_rows,
                "order_proposals": proposal_rows,
            }
            if document_id is not None and fields.get("sync_version") is not None:
                payload["expected_version"] = int(fields["sync_version"])
            fields["client_id"] = payload["client_id"]
            staged_paths = []
            try:
                if new_paths:
                    staged_paths = self._store_expense_originals(new_paths, payload["client_id"])
                self.queue_expense_document_operation(
                    payload["client_id"], "upsert", payload,
                    server_document_id=document_id,
                    server_version=fields.get("sync_version") or fields.get("server_version"),
                    attachment_paths=staged_paths if new_paths else fields.get("local_attachment_paths"),
                )
            except Exception as error:
                for path in staged_paths:
                    Path(path).unlink(missing_ok=True)
                QMessageBox.warning(dialog, "Документ не сохранён", str(error))
                return
            dialog.accept()
            self.load_expense_documents()
            self.background_sync_with_cloud()
            QMessageBox.information(dialog, "Документ", "Документ сохранён в очереди синхронизации.")

        save_draft.clicked.connect(lambda: save_document("draft"))
        save_review.clicked.connect(lambda: save_document("requires_review"))
        confirm.clicked.connect(lambda: save_document("confirmed"))
        cancel.clicked.connect(dialog.reject)
        return dialog.exec() == QDialog.DialogCode.Accepted

    def _legacy_expense_document_review_dialog(self, document_id, source_path, fields, suggestions, existing_allocations):
        non_invoice_type = fields.get("non_invoice_document_type") or non_invoice_document_type(
            str(fields.get("raw_text") or fields.get("recognized_text") or "")
        )
        dialog = QDialog(self)
        dialog.setWindowTitle("Проверка документа" if source_path else "Ручная запись расхода")
        dialog.resize(1380, 900)
        root_layout = QVBoxLayout(dialog)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        preview_tabs = QTabWidget()
        preview_widget = QLabel("Оригинал не загружен" if not source_path else "Загрузка предпросмотра…")
        preview_widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview_widget.setMinimumWidth(420)
        if source_path:
            try:
                suffix = Path(source_path).suffix.casefold()
                if suffix == ".pdf":
                    import pypdfium2 as pdfium
                    image = pdfium.PdfDocument(str(source_path))[0].render(scale=1.35).to_pil().convert("RGB")
                    qimage = QImage(image.tobytes(), image.width, image.height, image.width * 3, QImage.Format.Format_RGB888).copy()
                    pixmap = QPixmap.fromImage(qimage)
                else:
                    pixmap = QPixmap(str(source_path))
                if not pixmap.isNull():
                    preview_widget.setPixmap(pixmap.scaled(650, 760, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
            except Exception as error:
                preview_widget.setText(f"Предпросмотр недоступен: {error}")
        preview_scroll = QScrollArea()
        preview_scroll.setWidgetResizable(True)
        preview_scroll.setWidget(preview_widget)
        preview_tabs.addTab(preview_scroll, "Оригинал")
        recognized_text = QTextEdit()
        recognized_text.setReadOnly(True)
        recognized_text.setPlainText(str(fields.get("raw_text") or ""))
        preview_tabs.addTab(recognized_text, "Текст распознавания")
        if non_invoice_type:
            classification_note = QLabel(
                "Подтверждение заказа нельзя подтвердить как расход. Загрузите фактуру или чек."
                if non_invoice_type == "order_confirmation"
                else "Решение о транспортном налоге нельзя подтвердить как фактуру."
            )
            classification_note.setWordWrap(True)
            root_layout.addWidget(classification_note)
        splitter.addWidget(preview_tabs)

        form_widget = QWidget()
        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_scroll.setWidget(form_widget)
        form = QFormLayout(form_widget)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        conn = get_db_connection()
        known_suppliers = conn.execute("SELECT name FROM expense_suppliers ORDER BY name COLLATE NOCASE").fetchall()
        object_rows = [dict(row) for row in conn.execute(
            "SELECT id, name, markning, company, is_active FROM objects ORDER BY name"
        ).fetchall()]
        conn.close()
        supplier = QComboBox()
        supplier.setEditable(True)
        supplier.addItems([str(row[0]) for row in known_suppliers])
        supplier.setCurrentText(str(fields.get("supplier_name") or ""))
        org_number = QLineEdit(str(fields.get("supplier_org_number") or ""))
        vat_number = QLineEdit(str(fields.get("supplier_vat_number") or ""))
        document_type = QComboBox()
        for label, value in (("Счёт", "invoice"), ("Чек", "receipt"), ("Кредитный счёт", "credit_note"), ("Ручная запись", "manual")):
            document_type.addItem(label, value)
        type_index = document_type.findData(str(fields.get("document_type") or "invoice"))
        document_type.setCurrentIndex(max(0, type_index))
        doc_date = QLineEdit(str(fields.get("document_date") or ""))
        doc_date.setPlaceholderText("YYYY-MM-DD")
        due_date = QLineEdit(str(fields.get("due_date") or ""))
        due_date.setPlaceholderText("YYYY-MM-DD; необязательно")
        invoice_number = QLineEdit(str(fields.get("invoice_number") or ""))
        payment_reference = QLineEdit(str(fields.get("payment_reference") or ""))
        currency = QComboBox()
        currency.setEditable(True)
        currency.addItems(["UNKNOWN", "SEK", "EUR", "NOK", "DKK", "USD", "GBP", "CHF", "PLN"])
        currency.setCurrentText(str(fields.get("currency_code") or "UNKNOWN"))
        net_amount = QLineEdit(str(fields.get("net_amount") or ""))
        vat_amount = QLineEdit(str(fields.get("vat_amount") or ""))
        gross_amount = QLineEdit(str(fields.get("gross_amount") or ""))
        amount_due = QLineEdit(str(fields.get("amount_due") or ""))
        document_comment = QTextEdit(str(fields.get("document_comment") or ""))
        document_comment.setMaximumHeight(90)
        document_comment.setPlaceholderText("Необязательный комментарий пользователя")
        reverse_charge = QCheckBox("В документе указано reverse charge / omvänd skattskyldighet")
        reverse_charge.setChecked(bool(fields.get("reverse_charge")))
        reverse_charge_reviewed = QCheckBox("Я сверил reverse-charge с оригиналом")
        reverse_charge_reviewed.setEnabled(reverse_charge.isChecked())
        reverse_charge.toggled.connect(reverse_charge_reviewed.setEnabled)
        payment_status = QComboBox()
        payment_status.addItem("Неизвестно", "unknown")
        payment_status.addItem("Не оплачен", "unpaid")
        current_payment_status = str(fields.get("payment_status") or "unknown")
        if current_payment_status in {"partially_paid", "paid"}:
            payment_status.addItem(
                "Частично оплачен (из платежей)" if current_payment_status == "partially_paid" else "Оплачен (из платежей)",
                current_payment_status,
            )
            payment_status.setEnabled(False)
        else:
            payment_status.setCurrentIndex(max(0, payment_status.findData(current_payment_status)))
        for label, widget in (
            ("Поставщик:", supplier), ("Org.nr:", org_number), ("VAT-номер:", vat_number),
            ("Тип:", document_type), ("Fakturadatum:", doc_date), ("Förfallodatum:", due_date),
            ("Fakturanummer:", invoice_number), ("Платёжная ссылка OCR:", payment_reference),
            ("Валюта:", currency), ("Netto / Belopp exkl. moms:", net_amount),
            ("Moms (в документе):", vat_amount), ("Общая сумма документа:", gross_amount),
            ("Сумма к оплате, если отличается:", amount_due),
            ("Комментарий:", document_comment),
        ):
            form.addRow(label, widget)
        form.addRow(reverse_charge)
        form.addRow(reverse_charge_reviewed)
        form.addRow("Состояние оплаты:", payment_status)
        reasons_label = QLabel(
            "Сигналы распознавания: "
            + ("; ".join(fields.get("review_reasons") or []) or "явных проблем не найдено; всё равно проверьте оригинал")
            + f"\nМетод: {fields.get('ocr_method', 'распознанный текст / ручной ввод')}; "
            + f"уверенность: {fields.get('ocr_confidence') if fields.get('ocr_confidence') is not None else 'не рассчитана'}"
        )
        reasons_label.setWordWrap(True)
        form.addRow(reasons_label)

        vat_table = QTableWidget()
        vat_table.setColumnCount(3)
        vat_table.setHorizontalHeaderLabels(["Ставка %", "База", "Moms"])
        for vat_line in fields.get("vat_lines") or []:
            row = vat_table.rowCount()
            vat_table.insertRow(row)
            for column, key in enumerate(("rate", "taxable_base", "amount")):
                vat_table.setItem(row, column, QTableWidgetItem(str(vat_line.get(key) or "")))
        vat_buttons = QHBoxLayout()
        add_vat_button = QPushButton("Добавить ставку НДС")
        remove_vat_button = QPushButton("Удалить строку НДС")
        vat_buttons.addWidget(add_vat_button)
        vat_buttons.addWidget(remove_vat_button)
        vat_box = QVBoxLayout()
        vat_box.addWidget(vat_table)
        vat_box.addLayout(vat_buttons)
        vat_container = QWidget()
        vat_container.setLayout(vat_box)
        form.addRow("Разбивка НДС:", vat_container)
        add_vat_button.clicked.connect(lambda: vat_table.insertRow(vat_table.rowCount()))
        remove_vat_button.clicked.connect(lambda: vat_table.removeRow(vat_table.currentRow()) if vat_table.currentRow() >= 0 else None)

        suggestion_text = "; ".join(
            f"{item['name']} ({item.get('markning') or 'без маркировки'})"
            + (f" · {item['company']}" if item.get("company") else "")
            + f": {item['reason']}"
            for item in suggestions
        )
        suggestion_label = QLabel(
            "Предложение объекта: " + (suggestion_text if suggestion_text else "совпадение не найдено; объект выберите вручную")
        )
        suggestion_label.setWordWrap(True)
        form.addRow(suggestion_label)

        allocation_table = QTableWidget()
        allocation_table.setColumnCount(4)
        allocation_table.setHorizontalHeaderLabels([
            "Объект / общие расходы", "Сумма с НДС", "Категория", "Пояснение",
        ])
        allocations = existing_allocations if existing_allocations is not None else []
        if not allocations and fields.get("gross_amount"):
            allocations = [{"object_id": None, "gross_amount": fields.get("gross_amount"), "note": ""}]
        object_combos = []
        archive_toggle = QCheckBox("Показать архивные")
        archive_toggle.setObjectName("expenseShowArchivedObjects")

        def add_allocation(allocation=None):
            allocation = allocation or {}
            row = allocation_table.rowCount()
            allocation_table.insertRow(row)
            object_combo = ObjectPickerComboBox()
            selected_object = allocation.get("object_id")
            object_combo.set_object_choices(
                object_rows, selected=selected_object,
                show_archived=archive_toggle.isChecked(),
                placeholder="Без объекта",
            )
            object_combos.append(object_combo)
            allocation_table.setCellWidget(row, 0, object_combo)
            allocation_table.setItem(row, 1, QTableWidgetItem(str(allocation.get("gross_amount") or "")))
            category_value = allocation.get("expense_category")
            if (allocation.get("expense_category_source") != "user"
                    or category_value not in EXPENSE_CATEGORIES[:-1]):
                category_value = CATEGORY_UNCLASSIFIED
            category_combo = QComboBox()
            category_combo.addItems(EXPENSE_CATEGORIES)
            category_combo.setCurrentText(category_value)
            allocation_table.setCellWidget(row, 2, category_combo)
            allocation_table.setItem(row, 3, QTableWidgetItem(str(allocation.get("note") or "")))
        for allocation in allocations:
            add_allocation(allocation)
        allocation_buttons = QHBoxLayout()
        add_allocation_button = QPushButton("Добавить объект")
        remove_allocation_button = QPushButton("Удалить строку")
        add_alias_button = QPushButton("Добавить альтернативное название")
        allocation_buttons.addWidget(add_allocation_button)
        allocation_buttons.addWidget(remove_allocation_button)
        allocation_buttons.addWidget(add_alias_button)
        allocation_box = QVBoxLayout()
        allocation_box.addWidget(allocation_table)
        allocation_box.addLayout(allocation_buttons)
        allocation_container = QWidget()
        allocation_container.setLayout(allocation_box)
        form.addRow("Объекты распределения:", archive_toggle)
        form.addRow("Распределение:", allocation_container)

        def refresh_object_combos():
            for combo in object_combos:
                if sip.isdeleted(combo):
                    continue
                combo.set_object_choices(
                    object_rows, selected=combo.currentData(),
                    show_archived=archive_toggle.isChecked(),
                    placeholder="Без объекта",
                )

        archive_toggle.toggled.connect(refresh_object_combos)
        add_allocation_button.clicked.connect(lambda: add_allocation())
        remove_allocation_button.clicked.connect(lambda: allocation_table.removeRow(allocation_table.currentRow()) if allocation_table.currentRow() >= 0 else None)

        def add_object_alias():
            row = allocation_table.currentRow()
            combo = allocation_table.cellWidget(row, 0) if row >= 0 else None
            object_id = combo.currentData() if combo else None
            if object_id is None:
                QMessageBox.information(dialog, "Объект", "Выберите объект в строке распределения.")
                return
            alias, accepted = QInputDialog.getText(dialog, "Альтернативное название", "Название / адрес / код:")
            if not accepted or not alias.strip():
                return
            conn = get_db_connection()
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO expense_object_aliases (object_id, alias) VALUES (?, ?)",
                    (int(object_id), alias.strip()),
                )
                conn.commit()
            finally:
                conn.close()
            QMessageBox.information(dialog, "Объект", "Альтернативное название сохранено.")

        add_alias_button.clicked.connect(add_object_alias)

        splitter.addWidget(form_scroll)
        splitter.setSizes([620, 700])
        root_layout.addWidget(splitter, 1)
        action_row = QHBoxLayout()
        save_draft = QPushButton("Сохранить черновик")
        save_review = QPushButton("Сохранить: требует проверки")
        confirm = QPushButton("Подтвердить документ")
        if non_invoice_type:
            confirm.setEnabled(False)
            confirm.setToolTip(
                "Подтверждение заказа нельзя подтвердить как расход."
                if non_invoice_type == "order_confirmation"
                else "Решение о транспортном налоге нельзя подтвердить как фактуру."
            )
        cancel = QPushButton("Отмена")
        for button in (save_draft, save_review, confirm, cancel):
            action_row.addWidget(button)
        root_layout.addLayout(action_row)

        def save_document(status):
            if status == "confirmed" and non_invoice_type:
                QMessageBox.warning(
                    dialog, "Тип документа",
                    "Подтверждение заказа нельзя подтвердить как расход. Загрузите фактуру или чек."
                    if non_invoice_type == "order_confirmation"
                    else "Решение о транспортном налоге нельзя подтвердить как фактуру.",
                )
                return
            net_value = parse_decimal(net_amount.text())
            vat_value = parse_decimal(vat_amount.text())
            gross_value = parse_decimal(gross_amount.text())
            due_value = parse_decimal(amount_due.text())
            vat_lines = []
            vat_sum = Decimal(0)
            for row in range(vat_table.rowCount()):
                rate_item = vat_table.item(row, 0)
                base_item = vat_table.item(row, 1)
                value_item = vat_table.item(row, 2)
                if not any((rate_item, base_item, value_item)):
                    continue
                row_vat = parse_decimal(value_item.text() if value_item else None)
                if row_vat is None:
                    QMessageBox.warning(dialog, "НДС", f"Проверьте сумму НДС в строке {row + 1}.")
                    return
                vat_sum += row_vat
                vat_lines.append({
                    "rate": rate_item.text().strip() if rate_item else "",
                    "taxable_base": parse_decimal(base_item.text() if base_item else None),
                    "amount": row_vat,
                })
            if vat_lines:
                vat_value = vat_sum
                vat_amount.setText(decimal_text(vat_sum) or "")

            doc_date_value = doc_date.text().strip()
            due_date_value = due_date.text().strip() or None
            date_error = None
            for label, value in (("Fakturadatum", doc_date_value), ("Förfallodatum", due_date_value)):
                if value:
                    try:
                        datetime.strptime(value, "%Y-%m-%d")
                    except ValueError:
                        date_error = f"{label} должен быть в формате YYYY-MM-DD."
                        break
            if date_error:
                QMessageBox.warning(dialog, "Дата", date_error)
                return

            allocation_rows = []
            for row in range(allocation_table.rowCount()):
                combo = allocation_table.cellWidget(row, 0)
                amount_item = allocation_table.item(row, 1)
                value = parse_decimal(amount_item.text() if amount_item else None)
                if value is None:
                    if status == "confirmed":
                        QMessageBox.warning(dialog, "Распределение", f"Укажите сумму распределения в строке {row + 1}.")
                        return
                    continue
                allocation_category = allocation_table.cellWidget(row, 2).currentText()
                allocation_rows.append({
                    "object_id": combo.currentData() if combo else None,
                    "gross_amount": value,
                    "expense_category": allocation_category,
                    "expense_category_source": (
                        "user" if allocation_category != CATEGORY_UNCLASSIFIED else "unclassified"
                    ),
                    "expense_category_evidence": (
                        "Явный выбор пользователя"
                        if allocation_category != CATEGORY_UNCLASSIFIED else ""
                    ),
                    "note": allocation_table.item(row, 3).text().strip()
                    if allocation_table.item(row, 3) else "",
                })
            if status == "confirmed" and (not allocation_rows or any(item["object_id"] is None for item in allocation_rows)):
                QMessageBox.warning(dialog, "Объект", "Для подтверждения выберите объект в каждой строке распределения. Черновик можно сохранить без объекта.")
                return

            reasons = []
            supplier_name_value = supplier.currentText().strip()
            if not supplier_name_value:
                reasons.append("поставщик не указан")
            if not doc_date_value:
                reasons.append("дата документа не указана")
            if document_type.currentData() == "invoice" and not invoice_number.text().strip():
                reasons.append("номер счёта не указан")
            currency_value = currency.currentText().strip().upper() or "UNKNOWN"
            if currency_value == "UNKNOWN":
                reasons.append("валюта не подтверждена")
            if net_value is None:
                reasons.append("нетто не указано")
            if vat_value is None:
                reasons.append("НДС неизвестен; не подставлен по умолчанию")
            if gross_value is None:
                reasons.append("общая сумма не указана")
            if net_value is not None and vat_value is not None and gross_value is not None and abs(net_value + vat_value - gross_value) > Decimal("0.02"):
                reasons.append("нетто + НДС не сходятся с итогом")
            if reverse_charge.isChecked() and not reverse_charge_reviewed.isChecked():
                reasons.append("reverse charge требует ручной проверки")
            if status == "confirmed" and reasons:
                QMessageBox.warning(dialog, "Нельзя подтвердить", "Проверьте документ:\n• " + "\n• ".join(reasons))
                return

            values = dict(fields)
            values.update({
                "supplier_name": supplier_name_value or None,
                "supplier_org_number": org_number.text().strip() or None,
                "supplier_vat_number": vat_number.text().strip() or None,
                "document_type": document_type.currentData(),
                "document_date": doc_date_value or None,
                "due_date": due_date_value,
                "invoice_number": invoice_number.text().strip() or None,
                "payment_reference": payment_reference.text().strip() or None,
                "currency_code": currency_value,
                "net_amount": net_value,
                "vat_amount": vat_value,
                "gross_amount": gross_value,
                "amount_due": due_value,
                "expense_category": CATEGORY_UNCLASSIFIED,
                "document_comment": document_comment.toPlainText().strip(),
                "reverse_charge": reverse_charge.isChecked(),
                "vat_lines": vat_lines,
                "review_reasons": reasons,
                "payment_status": payment_status.currentData(),
            })
            if status == "confirmed" and allocation_rows:
                valid, message = validate_allocations(gross_value, allocation_rows)
                if not valid:
                    QMessageBox.warning(dialog, "Распределение", message)
                    return

            allow_duplicate = False
            try:
                conn = get_db_connection()
                file_hash = None
                if source_path:
                    from expense_documents import sha256_file
                    file_hash = sha256_file(source_path)
                duplicates = find_document_duplicates(conn, values, file_hash)
                if document_id is not None:
                    duplicates = [item for item in duplicates if int(item["id"]) != int(document_id)]
                if duplicates:
                    answer = QMessageBox.question(
                        dialog, "Возможный дубль",
                        "Найден документ с тем же файлом или поставщиком/номером/датой/суммой. "
                        "Сохранить копию всё равно?\n" + "\n".join(
                            f"#{item['id']} {item['supplier_name']} {item['invoice_number']} {item['gross_amount']} {item['currency_code']}"
                            for item in duplicates[:5]
                        ),
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                    )
                    if answer != QMessageBox.StandardButton.Yes:
                        conn.close()
                        return
                    allow_duplicate = True

                if document_id is None:
                    from expense_documents import save_supplier_document
                    saved_id = save_supplier_document(
                        conn, document_storage_root(), values, allocation_rows, source_path,
                        status, allow_duplicate,
                    )
                else:
                    saved_id = self._api_update_supplier_document_record(
                        conn, document_id, source_path, values, allocation_rows, status, allow_duplicate
                    )
                conn.close()
            except Exception as error:
                if "conn" in locals():
                    conn.close()
                QMessageBox.warning(dialog, "Документ не сохранён", str(error))
                return
            dialog.accept()
            self._api_load_expense_document_filters()
            self._api_load_expense_documents()
            QMessageBox.information(self, "Документ", f"Запись #{saved_id} сохранена со статусом: {status}.")

        save_draft.clicked.connect(lambda: save_document("draft"))
        save_review.clicked.connect(lambda: save_document("requires_review"))
        confirm.clicked.connect(lambda: save_document("confirmed"))
        cancel.clicked.connect(dialog.reject)
        dialog.exec()

    def _api_update_supplier_document_record(self, conn, document_id, source_path, fields, allocations, status, allow_duplicate):
        existing = conn.execute(
            "SELECT stored_path, file_sha256 FROM supplier_documents WHERE id = ?", (int(document_id),)
        ).fetchone()
        if existing is None:
            raise ValueError("Документ не найден.")
        if status == "confirmed":
            net, vat, gross = (parse_decimal(fields.get(key)) for key in ("net_amount", "vat_amount", "gross_amount"))
            if None in (net, vat, gross) or abs(net + vat - gross) > Decimal("0.02"):
                raise ValueError("Нетто + НДС не сходятся с итоговой суммой.")
        file_hash = existing["file_sha256"]
        if source_path:
            from expense_documents import sha256_file
            file_hash = sha256_file(source_path)
        duplicates = find_document_duplicates(conn, fields, file_hash, exclude_document_id=document_id)
        if duplicates and not allow_duplicate:
            raise ValueError("Найден возможный дубль документа; сохранение отменено.")
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("BEGIN IMMEDIATE")
        supplier_name = str(fields.get("supplier_name") or "").strip()
        supplier_org = str(fields.get("supplier_org_number") or "").strip() or None
        supplier_vat = str(fields.get("supplier_vat_number") or "").strip() or None
        supplier_id = None
        if supplier_name:
            found = conn.execute(
                "SELECT id FROM expense_suppliers WHERE name = ? COLLATE NOCASE AND COALESCE(org_number, '') = COALESCE(?, '') ORDER BY id LIMIT 1",
                (supplier_name, supplier_org),
            ).fetchone()
            if found:
                supplier_id = int(found[0])
            else:
                supplier_id = int(conn.execute(
                    "INSERT INTO expense_suppliers (name, org_number, vat_number, created_at) VALUES (?, ?, ?, ?)",
                    (supplier_name, supplier_org, supplier_vat, datetime.now(timezone.utc).isoformat()),
                ).lastrowid)
        object_ids = [int(item["object_id"]) for item in allocations if item.get("object_id") is not None]
        if object_ids:
            placeholders = ",".join("?" for _ in object_ids)
            object_names = [str(item[0]) for item in conn.execute(
                f"SELECT name FROM objects WHERE id IN ({placeholders}) ORDER BY name", object_ids
            ).fetchall()]
        else:
            object_names = []
        conn.execute("""
            UPDATE supplier_documents SET supplier_id=?, supplier_name=?, supplier_org_number=?, supplier_vat_number=?,
                document_type=?, invoice_number=?, payment_reference=?, document_date=?, due_date=?, currency_code=?,
                net_amount=?, vat_amount=?, gross_amount=?, amount_due=?, expense_category=?, is_reverse_charge=?,
                document_comment=?, verification_status=?, payment_status=?, recognized_text=?, review_reasons=?, updated_at=? WHERE id=?
        """, (
            supplier_id, supplier_name or None, supplier_org, supplier_vat, fields["document_type"],
            fields.get("invoice_number"), fields.get("payment_reference"), fields.get("document_date"), fields.get("due_date"),
            fields["currency_code"], decimal_text(fields.get("net_amount")), decimal_text(fields.get("vat_amount")),
            decimal_text(fields.get("gross_amount")), decimal_text(fields.get("amount_due")), fields["expense_category"],
            int(bool(fields.get("reverse_charge"))), str(fields.get("document_comment") or ""), status,
            fields.get("payment_status") or "unknown",
            fields.get("raw_text") or "", "\n".join(fields.get("review_reasons") or []), now, int(document_id),
        ))
        conn.execute("DELETE FROM supplier_document_vat_lines WHERE document_id=?", (int(document_id),))
        conn.execute("DELETE FROM supplier_document_allocations WHERE document_id=?", (int(document_id),))
        for line in fields.get("vat_lines") or []:
            conn.execute(
                "INSERT INTO supplier_document_vat_lines (document_id,vat_rate,taxable_base,vat_amount,note) VALUES (?,?,?,?,?)",
                (int(document_id), str(line.get("rate") or ""), decimal_text(line.get("taxable_base")), decimal_text(line.get("amount")) or "0.00", str(line.get("note") or "")),
            )
        for allocation in allocations:
            conn.execute(
                "INSERT INTO supplier_document_allocations (document_id,object_id,allocated_net,allocated_vat,allocated_gross,allocation_note) VALUES (?,?,?,?,?,?)",
                (int(document_id), allocation.get("object_id"), decimal_text(allocation.get("net_amount")), decimal_text(allocation.get("vat_amount")), decimal_text(allocation.get("gross_amount")) or "0.00", str(allocation.get("note") or "")),
            )
        stored_path = existing["stored_path"]
        destination = None
        if stored_path and Path(stored_path).is_file():
            try:
                destination, _ = store_original_file(
                    stored_path, document_storage_root(), int(document_id), object_names
                )
                if destination != Path(stored_path):
                    conn.execute(
                        "UPDATE supplier_documents SET stored_path = ?, updated_at = ? WHERE id = ?",
                        (str(destination), now, int(document_id)),
                    )
            except Exception:
                conn.rollback()
                if destination and destination != Path(stored_path):
                    destination.unlink(missing_ok=True)
                raise
        try:
            conn.commit()
        except Exception:
            conn.rollback()
            if destination and stored_path and destination != Path(stored_path):
                destination.unlink(missing_ok=True)
            raise
        if destination and stored_path and destination != Path(stored_path):
            old_path = Path(stored_path)
            if old_path.is_relative_to(document_storage_root()):
                old_path.unlink(missing_ok=True)
        return int(document_id)

    def apply_expense_period_preset(self, *_):
        if self._updating_expense_dates:
            return
        preset = self.exp_period_preset.currentData()
        today = QDate.currentDate()
        if preset == "custom":
            self.load_expense_documents()
            return
        if preset == "this_month":
            date_from = QDate(today.year(), today.month(), 1)
            date_to = date_from.addMonths(1).addDays(-1)
        elif preset == "last_month":
            date_from = QDate(today.year(), today.month(), 1).addMonths(-1)
            date_to = date_from.addMonths(1).addDays(-1)
        elif preset == "last_30":
            date_from = today.addDays(-29)
            date_to = today
        else:
            date_from = QDate(today.year(), 1, 1)
            date_to = QDate(today.year(), 12, 31)
        self._updating_expense_dates = True
        self.exp_date_from.setDate(date_from)
        self.exp_date_to.setDate(date_to)
        self._updating_expense_dates = False
        self.load_expense_documents()

    def on_expense_date_changed(self, *_):
        if not self._updating_expense_dates:
            custom_index = self.exp_period_preset.findData("custom")
            if custom_index >= 0 and self.exp_period_preset.currentIndex() != custom_index:
                self._updating_expense_dates = True
                self.exp_period_preset.setCurrentIndex(custom_index)
                self._updating_expense_dates = False
            self.load_expense_documents()

    def open_add_expense_dialog(self):
        if self.exp_date_from.date() > self.exp_date_to.date():
            QMessageBox.warning(self, "Расход", "Сначала выберите корректный период.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Добавить расход")
        dialog.setMinimumWidth(480)
        form = QFormLayout(dialog)
        today = QDate.currentDate()
        period_start = self.exp_date_from.date()
        period_end = self.exp_date_to.date()
        default_date = today if period_start <= today <= period_end else period_end
        expense_date = create_date_field(default_date.toString("yyyy-MM-dd"))
        expense_date.setMinimumDate(period_start)
        expense_date.setMaximumDate(period_end)
        category = QComboBox()
        category.addItems([
            "Инструменты и расходники",
            "Аренда склада / офиса",
            "Лизинг и топливо транспорта (Ford Transit)",
            "Бухгалтерия и страховка",
            "Прочие накладные расходы",
        ])
        description = QLineEdit()
        description.setPlaceholderText("Комментарий к расходу")
        amount = QLineEdit()
        amount.setPlaceholderText("Сумма в SEK")
        form.addRow("Дата:", expense_date)
        form.addRow("Категория:", category)
        form.addRow("Комментарий:", description)
        form.addRow("Сумма (SEK):", amount)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Добавить")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            expense_amount = parse_float(amount.text(), None)
            if expense_amount is None or expense_amount < 0:
                QMessageBox.warning(self, "Расход", "Введите корректную неотрицательную сумму в SEK.")
                return
            self.add_company_expense(
                expense_date.text(), category.currentText(), description.text().strip(), expense_amount
            )

    def apply_expense_journal_filters(self, *_):
        if not hasattr(self, "table_expenses"):
            return
        selected_category = self.exp_filter_category.currentText()
        search_text = self.exp_filter_search.text().strip().casefold()
        for row in range(self.table_expenses.rowCount()):
            category_item = self.table_expenses.item(row, 2)
            description_item = self.table_expenses.item(row, 3)
            matches_category = (
                selected_category == "Все категории"
                or (category_item and category_item.text() == selected_category)
            )
            searchable = " ".join(
                item.text() for item in (category_item, description_item) if item
            ).casefold()
            self.table_expenses.setRowHidden(
                row, not matches_category or bool(search_text and search_text not in searchable)
            )

    def show_expense_details(self, *_):
        row = self.table_expenses.currentRow()
        if row < 0:
            return
        date_item = self.table_expenses.item(row, 1)
        category_item = self.table_expenses.item(row, 2)
        description_item = self.table_expenses.item(row, 3)
        amount_item = self.table_expenses.item(row, 4)
        status_item = self.table_expenses.item(row, 5)
        details = [
            f"ID: {self.table_expenses.item(row, 0).text() if self.table_expenses.item(row, 0) else ''}",
            f"Дата: {date_item.text() if date_item else ''}",
            f"Категория: {category_item.text() if category_item else ''}",
            f"Сумма: {amount_item.text() if amount_item else ''}",
            f"Статус: {status_item.text() if status_item else ''}",
            "",
            description_item.text() if description_item else "",
        ]
        QMessageBox.information(self, "Подробности записи", "\n".join(details))

    def auto_calculate_taxes_and_fora(self):
        d_from = self.exp_date_from.text().strip()
        d_to = self.exp_date_to.text().strip()
        if d_from > d_to:
            QMessageBox.warning(self, "Расчёт", "Сначала выберите корректный период.")
            return
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT name, COALESCE(salary_rate, 0.0) FROM employees")
        rates = {str(row[0]).strip().lower(): row[1] for row in cursor.fetchall()}

        cursor.execute("""
            SELECT employee, SUM(CASE WHEN entry_type = 'work' THEN hours ELSE 0 END) as total_hours
            FROM shifts
            WHERE date >= ? AND date <= ?
            GROUP BY employee
        """, (d_from, d_to))
        shift_rows = cursor.fetchall()

        if not shift_rows:
            conn.close()
            QMessageBox.warning(self, "Внимание", "За выбранный период нет отработанных смен для расчета отчислений!")
            return

        total_payroll = 0.0
        basis_lines = []
        missing_rates = []
        for row in shift_rows:
            emp_key = str(row[0]).strip().lower()
            employee_name = str(row[0])
            work_hours = float(row[1] or 0.0)
            rate = float(rates.get(emp_key, 0.0) or 0.0)
            if work_hours <= 0:
                continue
            if rate <= 0:
                missing_rates.append(employee_name)
                continue
            employee_base = work_hours * rate
            total_payroll += employee_base
            basis_lines.append(
                f"{employee_name}: {work_hours:.2f} ч × {rate:.2f} SEK/ч "
                f"(текущая ставка профиля) = {employee_base:.2f} SEK"
            )

        if missing_rates:
            conn.close()
            QMessageBox.warning(
                self, "Оценка не рассчитана",
                "Не найдена положительная текущая зарплатная ставка для: "
                + ", ".join(missing_rates)
                + ". Условную сумму не показываю и не сохраняю.",
            )
            return

        if total_payroll <= 0:
            conn.close()
            QMessageBox.warning(self, "Внимание", "Фонд оплаты труда за период равен нулю. Проверьте ставки сотрудников!")
            return

        fora_rate = 0.052
        employer_rate = 0.3142
        fora_amount = total_payroll * fora_rate
        employer_amount = total_payroll * employer_rate
        payroll_basis = (
            f"Источник часов: только обычная Работа; OB исключён. "
            f"Источник ставки: employees.salary_rate (текущий профиль, не историческая ставка). "
            f"База оценки: {total_payroll:.2f} SEK. "
            + "; ".join(basis_lines)
        )
        estimate_disclaimer = "Оценка по текущей логике; процент и формула не подтверждены как обязательство"
        calculations = [
            {
                "category": "FORA и страхование рабочих (Kollektivavtal)",
                "prefix": f"Авторасчет FORA за период {d_from} - {d_to}",
                "description": (
                    f"Авторасчет FORA за период {d_from} - {d_to}; Основа: {payroll_basis}; "
                    f"Ставка: {fora_rate * 100:.2f}%; {estimate_disclaimer}"
                ),
                "amount": fora_amount, "rate": fora_rate, "label": "FORA",
            },
            {
                "category": "Налоги компании (Arbetsgivareavgift 31.42%)",
                "prefix": f"Авторасчет социального налога за период {d_from} - {d_to}",
                "description": (
                    f"Авторасчет социального налога за период {d_from} - {d_to}; Основа: {payroll_basis}; "
                    f"Ставка: {employer_rate * 100:.2f}%; {estimate_disclaimer}"
                ),
                "amount": employer_amount, "rate": employer_rate, "label": "Arbetsgivaravgift",
            },
        ]

        review_warnings = []
        pending_calculations = []
        for calculation in calculations:
            cursor.execute(
                "SELECT id, amount, description FROM company_expenses WHERE category = ? AND description LIKE ? ORDER BY id",
                (calculation["category"], calculation["prefix"] + "%"),
            )
            existing = cursor.fetchall()
            if len(existing) > 1:
                review_warnings.append(
                    f"{calculation['label']}: найдено записей: {len(existing)}. Старые строки не меняются; проверьте их вручную."
                )
            elif existing:
                saved = existing[0]
                if abs(float(saved["amount"] or 0.0) - calculation["amount"]) > 0.01:
                    review_warnings.append(
                        f"{calculation['label']}: сохранено {float(saved['amount']):,.2f} SEK, "
                        f"текущий preview {calculation['amount']:,.2f} SEK. Автоизменение запрещено, проверьте вручную."
                    )
                else:
                    calculation["already_saved"] = True
                    saved_description = str(saved["description"] or "")
                    if not all(marker in saved_description for marker in (
                        "Основа:", "Ставка:", "employees.salary_rate", estimate_disclaimer
                    )):
                        review_warnings.append(
                            f"{calculation['label']}: источник исторической базы не подтверждён. "
                            "Требует проверки; сумма оставлена без изменений."
                        )
            else:
                pending_calculations.append(calculation)

        conn.close()
        preview_lines = [
            f"Период: {d_from} — {d_to}",
            "Это условная оценка, не подтверждённое налоговое обязательство. "
            "База использует текущие ставки профиля, а не исторические ставки смен. OB исключён.",
            f"Расчётная база: {total_payroll:,.2f} SEK (обычные часы × текущая ставка)",
            *basis_lines,
            "",
            f"FORA: {total_payroll:,.2f} × {fora_rate * 100:.2f}% = {fora_amount:,.2f} SEK",
            f"Arbetsgivaravgift: {total_payroll:,.2f} × {employer_rate * 100:.2f}% = {employer_amount:,.2f} SEK",
            f"Оценка начислений (не оплата): {fora_amount + employer_amount:,.2f} SEK",
        ]
        if review_warnings:
            preview_lines.extend(["", "Проверки:", *review_warnings])
        if not pending_calculations:
            ending = (
                "За период уже найдены начисления; повторные начисления не добавлены. "
                "При отсутствии сохранённой базы требуется ручная проверка."
                if review_warnings else
                "Оценки за этот период уже сохранены; повторно не добавлялись."
            )
            QMessageBox.information(
                self, "Предварительный расчёт",
                "\n".join(preview_lines + ["", ending]),
            )
            return
        if review_warnings:
            QMessageBox.warning(
                self, "Нужна проверка", "\n".join(preview_lines + ["", "Ничего не сохранено. Проверьте исторические записи вручную."]),
            )
            return

        confirmation = QMessageBox(self)
        confirmation.setWindowTitle("Предварительный расчёт начислений")
        confirmation.setIcon(QMessageBox.Icon.Information)
        confirmation.setText("\n".join(preview_lines))
        save_button = confirmation.addButton("Сохранить оценки", QMessageBox.ButtonRole.AcceptRole)
        confirmation.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        confirmation.exec()
        if confirmation.clickedButton() != save_button:
            return

        conn = None
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            inserted = 0
            for calculation in pending_calculations:
                cursor.execute(
                    "SELECT id, amount FROM company_expenses WHERE category = ? AND description LIKE ? ORDER BY id",
                    (calculation["category"], calculation["prefix"] + "%"),
                )
                concurrent_existing = cursor.fetchall()
                if concurrent_existing:
                    if (len(concurrent_existing) == 1 and
                            abs(float(concurrent_existing[0]["amount"] or 0.0) - calculation["amount"]) <= 0.01):
                        continue
                    raise RuntimeError(
                        f"Период {d_from}–{d_to} уже имеет начисления {calculation['label']}; проверьте журнал."
                    )
                cursor.execute(
                    "INSERT INTO company_expenses (date, category, description, amount) VALUES (?, ?, ?, ?)",
                    (d_to, calculation["category"], calculation["description"], calculation["amount"]),
                )
                inserted += 1
            conn.commit()
        except Exception as error:
            if conn:
                conn.rollback()
            QMessageBox.warning(self, "Начисления не сохранены", str(error))
            return
        finally:
            if conn:
                conn.close()

        self.load_expenses_table()
        if inserted:
            self.background_sync_with_cloud()
        QMessageBox.information(
              self, "Оценка расчёта",
              (f"Сохранено оценок: {inserted}. Это не подтверждение обязанности или оплаты." if inserted else
               "Оценки за этот период уже сохранены; повторные строки не добавлены.")
        )

    def add_company_expense(self, expense_date, category, description, amount):
        expense_qdate = QDate.fromString(str(expense_date), "yyyy-MM-dd")
        if amount is None or amount < 0:
            QMessageBox.warning(self, "Расход", "Введите корректную неотрицательную сумму в SEK.")
            return
        if not expense_qdate.isValid() or not self.exp_date_from.date() <= expense_qdate <= self.exp_date_to.date():
            QMessageBox.warning(self, "Расход", "Дата расхода должна входить в выбранный период.")
            return
        if str(description).startswith("Авторасчет"):
            QMessageBox.warning(self, "Расход", "Комментарий зарезервирован для автооценок.")
            return
        conn = get_db_connection()
        conn.execute(
            "INSERT INTO company_expenses (date, category, description, amount) VALUES (?, ?, ?, ?)",
            (expense_date, category, description, amount),
        )
        conn.commit()
        conn.close()
        self.load_expenses_table()
        self.background_sync_with_cloud()

    def load_expenses_table(self):
        date_from = self.exp_date_from.text().strip()
        date_to = self.exp_date_to.text().strip()
        self.exp_period_label.setText(f"Выбранный период: {date_from} — {date_to}")
        if date_from > date_to:
            self.exp_warning_lbl.setText("Период некорректен: дата начала позже даты окончания.")
            self.exp_warning_lbl.show()
            self.exp_summary_expenses_lbl.setText("0.00 SEK")
            self.exp_summary_fora_lbl.setText("0.00 SEK")
            self.exp_summary_employer_lbl.setText("0.00 SEK")
            self.exp_summary_review_lbl.setText("0 шт.")
            self.table_expenses.setRowCount(0)
            return

        conn = get_db_connection()
        cursor = conn.cursor()
        accrual_pattern = f"Авторасчет%за период {date_from} - {date_to}%"
        cursor.execute("""
            SELECT id, date, category, description, amount
            FROM company_expenses
            WHERE description LIKE ?
               OR ((description IS NULL OR description NOT LIKE 'Авторасчет%') AND date >= ? AND date <= ?)
            ORDER BY date DESC, id DESC
        """, (accrual_pattern, date_from, date_to))
        rows = cursor.fetchall()
        conn.close()

        ordinary_expenses = employer_estimate = fora_estimate = 0.0
        auto_counts = {}
        for row in rows:
            category = str(row["category"] or "")
            description = str(row["description"] or "")
            is_auto = description.startswith("Авторасчет")
            if not is_auto:
                ordinary_expenses += float(row["amount"] or 0.0)
            else:
                auto_key = (category, description.split(";", 1)[0])
                auto_counts[auto_key] = auto_counts.get(auto_key, 0) + 1

        estimate_fora = estimate_employer = 0.0
        review_rows = []
        statuses = {}
        for row in rows:
            expense_id = int(row["id"])
            category = str(row["category"] or "")
            description = str(row["description"] or "")
            if not description.startswith("Авторасчет"):
                statuses[expense_id] = "Расход внесён вручную"
                continue

            auto_key = (category, description.split(";", 1)[0])
            category_key = category.casefold()
            is_fora = "fora" in category_key
            is_employer = "arbetsgivareavgift" in category_key or "arbetsgivaravgift" in category_key
            provenance_ok = all(marker in description for marker in (
                "Основа:", "Ставка:", "employees.salary_rate",
                "формула не подтверждены как обязательство",
            ))
            reason = None
            if auto_counts[auto_key] > 1:
                reason = "дубли периода"
            elif not provenance_ok:
                reason = "нет подтверждённого источника базы/ставки"
            elif not (is_fora or is_employer):
                reason = "неизвестная категория оценки"

            if reason:
                statuses[expense_id] = f"Требует проверки: {reason}; исключено из оценок"
                review_rows.append(expense_id)
            else:
                statuses[expense_id] = "Условная оценка; не подтверждённое обязательство"
                if is_fora:
                    estimate_fora += float(row["amount"] or 0.0)
                else:
                    estimate_employer += float(row["amount"] or 0.0)

        self.exp_summary_expenses_lbl.setText(f"{ordinary_expenses:,.2f} SEK")
        self.exp_summary_fora_lbl.setText(f"{estimate_fora:,.2f} SEK")
        self.exp_summary_employer_lbl.setText(f"{estimate_employer:,.2f} SEK")
        self.exp_summary_review_lbl.setText(f"{len(review_rows)} шт.")

        categories = sorted({str(row["category"] or "") for row in rows if row["category"]})
        selected_category = self.exp_filter_category.currentText()
        self.exp_filter_category.blockSignals(True)
        self.exp_filter_category.clear()
        self.exp_filter_category.addItem("Все категории")
        self.exp_filter_category.addItems(categories)
        category_index = self.exp_filter_category.findText(selected_category)
        if category_index >= 0:
            self.exp_filter_category.setCurrentIndex(category_index)
        self.exp_filter_category.blockSignals(False)

        self.table_expenses.setRowCount(len(rows))
        for row_idx, row in enumerate(rows):
            expense_id, date, category, description, amount = row
            category = str(category or "")
            description = str(description or "")
            status = statuses[int(expense_id)]
            for column, value in enumerate((expense_id, date, category, description, f"{float(amount):,.2f} SEK", status)):
                item = QTableWidgetItem(str(value))
                if column in (2, 3, 5):
                    item.setToolTip(str(value))
                self.table_expenses.setItem(row_idx, column, item)

        if review_rows:
            self.exp_warning_lbl.setText(
                f"Требуют проверки: {len(review_rows)} старых/дублирующихся автооценок исключены из карточек. "
                "Их суммы не считаются подтверждёнными и не складываются с ручными расходами."
            )
            self.exp_warning_lbl.show()
        else:
            self.exp_warning_lbl.clear()
            self.exp_warning_lbl.hide()
        self.apply_expense_journal_filters()

    def delete_company_expense(self, index=None):
        selected = self.table_expenses.currentRow()
        if selected < 0:
            return
        id_item = self.table_expenses.item(selected, 0)
        date_item = self.table_expenses.item(selected, 1)
        category_item = self.table_expenses.item(selected, 2)
        description_item = self.table_expenses.item(selected, 3)
        amount_item = self.table_expenses.item(selected, 4)
        if not all((id_item, date_item, category_item, amount_item)):
            return
        confirmation_text = (
            f"Удалить выбранную запись #{id_item.text()}?\n\n"
            f"Дата: {date_item.text()}\n"
            f"Категория: {category_item.text()}\n"
            f"Сумма: {amount_item.text()}"
        )
        if QMessageBox.question(
            self, "Удаление расхода", confirmation_text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        conn = get_db_connection()
        cursor = conn.execute("DELETE FROM company_expenses WHERE id = ?", (int(id_item.text()),))
        conn.commit()
        deleted = cursor.rowcount == 1
        conn.close()
        if deleted:
            self.load_expenses_table()
            self.background_sync_with_cloud()

    def edit_balance_entry(self, balance_id=None, *_):
        if balance_id is None:
            selected = self.table_balance.currentRow()
            item = self.table_balance.item(selected, 0) if selected >= 0 else None
            balance_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        if balance_id is None:
            QMessageBox.information(self, "Баланс", "Выберите операцию для изменения.")
            return
        conn = get_db_connection()
        row = conn.execute(
            "SELECT id, date, employee, description, change_amount FROM balance WHERE id = ?",
            (int(balance_id),),
        ).fetchone()
        conn.close()
        if row is None:
            QMessageBox.warning(self, "Баланс", "Операция с указанным ID не найдена.")
            self.load_balance_table()
            return
        self._editing_balance_id = int(row["id"])
        self.bal_date.setText(str(row["date"]))
        self.bal_emp_cb.setCurrentText(str(row["employee"]))
        self.bal_desc.setText(str(row["description"]))
        self.bal_amount.setText(str(row["change_amount"]))
        self.add_balance_button.setText("Сохранить изменения")

    def update_balance_entry(self, balance_id=None, date=None, employee=None, description=None, amount=None):
        balance_id = int(balance_id or self.__dict__.get("_editing_balance_id", 0) or 0)
        if not balance_id:
            QMessageBox.warning(self, "Баланс", "Сначала выберите операцию для изменения.")
            return False
        date = self.bal_date.text().strip() if date is None else str(date)
        employee = self.bal_emp_cb.currentText().strip() if employee is None else str(employee).strip()
        description = self.bal_desc.text().strip() if description is None else str(description).strip()
        amount = parse_float(self.bal_amount.text(), None) if amount is None else parse_float(amount, None)
        if amount is None or not math.isfinite(amount) or not employee:
            QMessageBox.warning(self, "Баланс", "Введите сотрудника/контакт и корректную сумму.")
            return False
        conn = get_db_connection()
        cursor = conn.execute(
            "UPDATE balance SET date = ?, employee = ?, description = ?, change_amount = ? WHERE id = ?",
            (date, employee, description, amount, balance_id),
        )
        conn.commit()
        updated = cursor.rowcount == 1
        conn.close()
        if not updated:
            QMessageBox.warning(self, "Баланс", "Операция с указанным ID не найдена.")
            self.cancel_balance_edit()
            self.load_balance_table()
            return False
        self.cancel_balance_edit()
        self.load_balance_table()
        QMessageBox.information(self, "Баланс", f"Операция #{balance_id} обновлена.")
        return True

    def cancel_balance_edit(self):
        self.__dict__["_editing_balance_id"] = None
        self.bal_date.setDate(QDate.currentDate())
        self.bal_emp_cb.setCurrentText("")
        self.bal_desc.clear()
        self.bal_amount.clear()
        self.add_balance_button.setText("Добавить операцию")

    def delete_balance_entry(self):
        selected = self.table_balance.currentRow()
        item = self.table_balance.item(selected, 0) if selected >= 0 else None
        balance_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        if balance_id is None:
            QMessageBox.information(self, "Баланс", "Выберите операцию для удаления.")
            return False
        confirmation = QMessageBox.question(
            self, "Удаление операции",
            f"Удалить операцию #{balance_id}?\nДата: {item.text()}\n"
            f"Сотрудник/контакт: {self.table_balance.item(selected, 1).text()}\n"
            f"Сумма: {self.table_balance.item(selected, 3).text()}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmation != QMessageBox.StandardButton.Yes:
            return False
        conn = get_db_connection()
        cursor = conn.execute("DELETE FROM balance WHERE id = ?", (int(balance_id),))
        conn.commit()
        deleted = cursor.rowcount == 1
        conn.close()
        if deleted:
            self.load_balance_table()
        return deleted

    def edit_company_expense(self, *_):
        selected = self.table_expenses.currentRow()
        id_item = self.table_expenses.item(selected, 0) if selected >= 0 else None
        if id_item is None:
            QMessageBox.information(self, "Расход", "Выберите запись в журнале.")
            return
        expense_id = int(id_item.text())
        conn = get_db_connection()
        row = conn.execute(
            "SELECT id, date, category, description, amount FROM company_expenses WHERE id = ?",
            (expense_id,),
        ).fetchone()
        conn.close()
        if row is None:
            QMessageBox.warning(self, "Расход", "Запись уже отсутствует. Обновите журнал.")
            self.load_expenses_table()
            return

        old_description = str(row["description"] or "")
        is_calculation = old_description.startswith("Авторасчет")
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Изменить запись #{expense_id}")
        dialog.setMinimumWidth(480)
        form = QFormLayout(dialog)
        expense_date = create_date_field(str(row["date"]))
        category = QComboBox()
        category.setEditable(True)
        category.addItems([
            "Инструменты и расходники", "Аренда склада / офиса",
            "Лизинг и топливо транспорта (Ford Transit)",
            "Бухгалтерия и страховка", "Прочие накладные расходы",
            str(row["category"]),
        ])
        category.setCurrentText(str(row["category"]))
        description = QLineEdit(old_description)
        amount = QLineEdit(str(row["amount"]))
        amount.setPlaceholderText("Сумма в SEK")
        if is_calculation:
            category.setEnabled(False)
            description.setReadOnly(True)
            note = QLabel(
                "У расчётной записи можно исправить дату/сумму. Категория и основание сохранены "
                "для аудита и защиты от повторного расчёта. Ставки не подтверждают налоговое обязательство."
            )
            note.setWordWrap(True)
            form.addRow(note)
        else:
            expense_date.setMinimumDate(self.exp_date_from.date())
            expense_date.setMaximumDate(self.exp_date_to.date())
        form.addRow("Дата:", expense_date)
        form.addRow("Категория:", category)
        form.addRow("Комментарий / основание:", description)
        form.addRow("Сумма (SEK):", amount)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить изменения")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        updated_amount = parse_float(amount.text(), None)
        if updated_amount is None or updated_amount < 0:
            QMessageBox.warning(self, "Расход", "Введите корректную неотрицательную сумму в SEK.")
            return
        if is_calculation:
            updated_category = str(row["category"])
            updated_description = old_description
        else:
            updated_category = category.currentText().strip()
            updated_description = description.text().strip()
        self.update_company_expense(
            expense_id, expense_date.text(), updated_category, updated_description, updated_amount
        )

    def update_company_expense(self, expense_id, expense_date, category, description, amount):
        if not str(description).startswith("Авторасчет"):
            if not self.exp_date_from.date() <= create_date_field(expense_date).date() <= self.exp_date_to.date():
                QMessageBox.warning(self, "Расход", "Дата ручного расхода должна входить в выбранный период.")
                return False
        conn = get_db_connection()
        cursor = conn.execute(
            "UPDATE company_expenses SET date = ?, category = ?, description = ?, amount = ? WHERE id = ?",
            (expense_date, category, description, amount, int(expense_id)),
        )
        conn.commit()
        updated = cursor.rowcount == 1
        conn.close()
        if not updated:
            QMessageBox.warning(self, "Расход", "Запись не найдена. Обновите журнал.")
            return False
        self.load_expenses_table()
        self.background_sync_with_cloud()
        return True

    def _create_object_summary_frame(self, heading):
        frame = QFrame()
        frame.setObjectName("card")
        layout = QVBoxLayout(frame)
        layout.addWidget(QLabel(f"<b>{heading}</b>"))
        row = QHBoxLayout()
        labels = {}
        for key, title in (
            ("gross", "Подтверждено с НДС"),
            ("paid", "Оплачено по записям"),
            ("remaining", "Остаток по записям"),
            ("materials", "Материалы"),
            ("other", "Прочие расходы"),
            ("drafts", "Черновики"),
            ("reviews", "Требуют проверки"),
        ):
            cell = QVBoxLayout()
            cell.addWidget(QLabel(title))
            value = QLabel("—")
            value.setWordWrap(True)
            desktop_theme.apply_style(value, "font-weight: bold; color: #63b3ed; border: none;")
            cell.addWidget(value)
            row.addLayout(cell, 1)
            labels[key] = value
        layout.addLayout(row)
        return frame, labels

    def _set_object_expenses_period_enabled(self, enabled):
        self.object_expenses_period_controls.setVisible(enabled)
        self.object_expenses_period_frame.setVisible(enabled)
        self.load_object_expense_overview()

    def load_object_expense_objects(self, *_):
        selected_id = self.object_expenses_object.currentData()
        conn = get_db_connection()
        objects = conn.execute("SELECT id, name, markning FROM objects ORDER BY name").fetchall()
        conn.close()
        self.object_expenses_object.blockSignals(True)
        self.object_expenses_object.clear()
        for row in objects:
            label = str(row["name"])
            if row["markning"]:
                label += f" ({row['markning']})"
            self.object_expenses_object.addItem(label, int(row["id"]))
        if selected_id is not None:
            selected_index = self.object_expenses_object.findData(selected_id)
            if selected_index >= 0:
                self.object_expenses_object.setCurrentIndex(selected_index)
        self.object_expenses_object.blockSignals(False)
        if not objects:
            self.object_expenses_selected_label.setText("В справочнике пока нет объектов.")
            self.object_expenses_table.setRowCount(0)
            return
        self.load_object_expense_overview()

    def _format_object_currency_totals(self, totals, key):
        entries = []
        for currency, values in sorted(totals.items()):
            amount = parse_decimal(values.get(key)) or Decimal(0)
            if amount:
                entries.append(f"{currency} {amount:,.2f}")
        return " · ".join(entries) if entries else "0.00"

    def _format_currency_totals(self, totals):
        if not totals:
            return "0.00"
        return " | ".join(
            f"{currency} {amount:,.2f}"
            for currency, amount in sorted(totals.items())
        )

    def _expense_object_candidates(self):
        conn = get_db_connection()
        objects = conn.execute(
            "SELECT id, name, markning, company, is_active, service_type FROM objects ORDER BY name"
        ).fetchall()
        candidates = []
        for row in objects:
            aliases = conn.execute(
                "SELECT alias FROM expense_object_aliases WHERE object_id = ? ORDER BY alias",
                (row["id"],),
            ).fetchall()
            candidates.append({
                "id": int(row["id"]), "name": str(row["name"]),
                "markning": str(row["markning"] or ""), "company": str(row["company"] or ""),
                "is_active": row["is_active"], "service_type": row["service_type"],
                "aliases": [str(alias[0]) for alias in aliases],
            })
        conn.close()
        return candidates

    def _update_supplier_document_record(self, conn, document_id, source_path, fields, allocations, status, allow_duplicate):
        existing = conn.execute(
            "SELECT stored_path, file_sha256 FROM supplier_documents WHERE id = ?", (int(document_id),)
        ).fetchone()
        if existing is None:
            raise ValueError("Документ не найден.")
        if status == "confirmed":
            net, vat, gross = (parse_decimal(fields.get(key)) for key in ("net_amount", "vat_amount", "gross_amount"))
            if None in (net, vat, gross) or abs(net + vat - gross) > Decimal("0.02"):
                raise ValueError("Нетто + НДС не сходятся с итоговой суммой.")
        file_hash = existing["file_sha256"]
        if source_path:
            from expense_documents import sha256_file
            file_hash = sha256_file(source_path)
        duplicates = find_document_duplicates(conn, fields, file_hash, exclude_document_id=document_id)
        if duplicates and not allow_duplicate:
            raise ValueError("Найден возможный дубль документа; сохранение отменено.")
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("BEGIN IMMEDIATE")
        supplier_name = str(fields.get("supplier_name") or "").strip()
        supplier_org = str(fields.get("supplier_org_number") or "").strip() or None
        supplier_vat = str(fields.get("supplier_vat_number") or "").strip() or None
        supplier_id = None
        if supplier_name:
            found = conn.execute(
                "SELECT id FROM expense_suppliers WHERE name = ? COLLATE NOCASE AND COALESCE(org_number, '') = COALESCE(?, '') ORDER BY id LIMIT 1",
                (supplier_name, supplier_org),
            ).fetchone()
            if found:
                supplier_id = int(found[0])
            else:
                supplier_id = int(conn.execute(
                    "INSERT INTO expense_suppliers (name, org_number, vat_number, created_at) VALUES (?, ?, ?, ?)",
                    (supplier_name, supplier_org, supplier_vat, datetime.now(timezone.utc).isoformat()),
                ).lastrowid)
        object_ids = [int(item["object_id"]) for item in allocations if item.get("object_id") is not None]
        if object_ids:
            placeholders = ",".join("?" for _ in object_ids)
            object_names = [str(item[0]) for item in conn.execute(
                f"SELECT name FROM objects WHERE id IN ({placeholders}) ORDER BY name", object_ids
            ).fetchall()]
        else:
            object_names = []
        conn.execute("""
            UPDATE supplier_documents SET supplier_id=?, supplier_name=?, supplier_org_number=?, supplier_vat_number=?,
                document_type=?, invoice_number=?, payment_reference=?, document_date=?, due_date=?, currency_code=?,
                net_amount=?, vat_amount=?, gross_amount=?, amount_due=?, expense_category=?, is_reverse_charge=?,
                document_comment=?, verification_status=?, payment_status=?, recognized_text=?, review_reasons=?, updated_at=? WHERE id=?
        """, (
            supplier_id, supplier_name or None, supplier_org, supplier_vat, fields["document_type"],
            fields.get("invoice_number"), fields.get("payment_reference"), fields.get("document_date"), fields.get("due_date"),
            fields["currency_code"], decimal_text(fields.get("net_amount")), decimal_text(fields.get("vat_amount")),
            decimal_text(fields.get("gross_amount")), decimal_text(fields.get("amount_due")), fields["expense_category"],
            int(bool(fields.get("reverse_charge"))), str(fields.get("document_comment") or ""), status,
            fields.get("payment_status") or "unknown",
            fields.get("raw_text") or "", "\n".join(fields.get("review_reasons") or []), now, int(document_id),
        ))
        conn.execute("DELETE FROM supplier_document_vat_lines WHERE document_id=?", (int(document_id),))
        conn.execute("DELETE FROM supplier_document_allocations WHERE document_id=?", (int(document_id),))
        for line in fields.get("vat_lines") or []:
            conn.execute(
                "INSERT INTO supplier_document_vat_lines (document_id,vat_rate,taxable_base,vat_amount,note) VALUES (?,?,?,?,?)",
                (int(document_id), str(line.get("rate") or ""), decimal_text(line.get("taxable_base")), decimal_text(line.get("amount")) or "0.00", str(line.get("note") or "")),
            )
        for allocation in allocations:
            conn.execute(
                "INSERT INTO supplier_document_allocations (document_id,object_id,allocated_net,allocated_vat,allocated_gross,allocation_note) VALUES (?,?,?,?,?,?)",
                (int(document_id), allocation.get("object_id"), decimal_text(allocation.get("net_amount")), decimal_text(allocation.get("vat_amount")), decimal_text(allocation.get("gross_amount")) or "0.00", str(allocation.get("note") or "")),
            )
        stored_path = existing["stored_path"]
        destination = None
        if stored_path and Path(stored_path).is_file():
            try:
                destination, _ = store_original_file(
                    stored_path, document_storage_root(), int(document_id), object_names
                )
                if destination != Path(stored_path):
                    conn.execute(
                        "UPDATE supplier_documents SET stored_path = ?, updated_at = ? WHERE id = ?",
                        (str(destination), now, int(document_id)),
                    )
            except Exception:
                conn.rollback()
                if destination and destination != Path(stored_path):
                    destination.unlink(missing_ok=True)
                raise
        try:
            conn.commit()
        except Exception:
            conn.rollback()
            if destination and stored_path and destination != Path(stored_path):
                destination.unlink(missing_ok=True)
            raise
        if destination and stored_path and destination != Path(stored_path):
            old_path = Path(stored_path)
            if old_path.is_relative_to(document_storage_root()):
                old_path.unlink(missing_ok=True)
        return int(document_id)

    def record_selected_document_payment(self, *_):
        row = self.table_supplier_documents.currentRow()
        id_item = self.table_supplier_documents.item(row, 0) if row >= 0 else None
        if id_item is None:
            QMessageBox.information(self, "Оплата", "Выберите документ.")
            return
        document_id = int(id_item.text())
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Платёж по документу #{document_id}")
        form = QFormLayout(dialog)
        paid_date = create_date_field(QDate.currentDate().toString("yyyy-MM-dd"))
        amount = QLineEdit()
        reference = QLineEdit()
        conn = get_db_connection()
        document = conn.execute(
            "SELECT currency_code, amount_due, gross_amount FROM supplier_documents WHERE id = ?",
            (document_id,),
        ).fetchone()
        paid = sum((parse_decimal(item[0]) or Decimal(0) for item in conn.execute(
            "SELECT amount FROM supplier_document_payments WHERE document_id = ?", (document_id,)
        ).fetchall()), Decimal(0))
        conn.close()
        if document:
            due = parse_decimal(document["amount_due"]) or parse_decimal(document["gross_amount"])
            if due is not None:
                amount.setText(decimal_text(max(Decimal(0), due - paid)) or "")
                amount.setPlaceholderText(str(document["currency_code"]))
        form.addRow("Дата оплаты:", paid_date)
        form.addRow("Сумма:", amount)
        form.addRow("Платёжная ссылка / комментарий:", reference)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        conn = get_db_connection()
        try:
            from expense_documents import record_document_payment
            status = record_document_payment(conn, document_id, paid_date.text(), amount.text(), reference.text())
        except Exception as error:
            conn.close()
            QMessageBox.warning(self, "Оплата не записана", str(error))
            return
        conn.close()
        QMessageBox.information(self, "Оплата", f"Платёж сохранён. Состояние: {status}.")
        self.load_expense_documents()
    def _api_load_object_expense_overview(self, *_):
        if not hasattr(self, "object_expenses_table"):
            return
        object_id = self.object_expenses_object.currentData()
        if object_id is None:
            self.object_expenses_selected_label.setText("Выберите объект проекта.")
            self.object_expenses_table.setRowCount(0)
            return

        period_enabled = self.object_expenses_period_enabled.isChecked()
        date_from = self.object_expenses_date_from.text().strip() if period_enabled else ""
        date_to = self.object_expenses_date_to.text().strip() if period_enabled else ""
        if period_enabled and date_from > date_to:
            self.object_expenses_selected_label.setText("Некорректный период; проверьте даты.")
            self.object_expenses_table.setRowCount(0)
            return

        try:
            lifetime = request_expense_api(
                "GET", f"/api/expense-objects/{int(object_id)}/expenses"
            )
            selected = lifetime
            if period_enabled:
                selected = request_expense_api(
                    "GET", f"/api/expense-objects/{int(object_id)}/expenses",
                    params={"date_from": date_from, "date_to": date_to},
                )
        except Exception as error:
            self.object_expenses_selected_label.setText(f"Объектный реестр недоступен: {error}")
            self.object_expenses_table.setRowCount(0)
            return

        object_info = lifetime["object"]
        object_name = object_info["name"]
        self.object_expenses_selected_label.setText(
            f"{object_name} · {date_from} — {date_to}" if period_enabled else f"{object_name} · весь срок проекта"
        )

        def apply_summary(labels, source):
            totals = source["summary"]
            for key in ("gross", "net", "vat", "materials", "other"):
                labels[key].setText(self._format_object_currency_totals(totals, key))
            labels["drafts"].setText(str(source["draft_count"]))
            labels["reviews"].setText(str(source["review_count"]))

        apply_summary(self.object_expenses_lifetime_labels, lifetime)
        if period_enabled:
            apply_summary(self.object_expenses_period_labels, selected)

        rows = selected["documents"]
        self.object_expenses_table.setRowCount(len(rows))
        for row_index, document in enumerate(rows):
            currency = document["currency_code"]
            values = (
                document["id"], document["document_date"] or "—",
                document["supplier_name"] or "Не указан", document["invoice_number"] or "—",
                document["expense_category"],
                f"{currency} {document['object_net']}" if document["object_net"] is not None else "—",
                f"{currency} {document['object_vat']}" if document["object_vat"] is not None else "—",
                f"{currency} {document['object_gross'] or '0.00'}",
                f"{currency} {document['gross_amount']}" if document["gross_amount"] else "—",
                f"{currency} {document['unallocated_gross']}" if document["unallocated_gross"] else "0.00",
                document["verification_status"],
            )
            for column, value in enumerate(values):
                self.object_expenses_table.setItem(row_index, column, QTableWidgetItem(str(value)))
            self.object_expenses_table.item(row_index, 0).setData(Qt.ItemDataRole.UserRole, document["id"])

    def open_object_expense_document(self, row, _column):
        id_item = self.object_expenses_table.item(row, 0)
        if id_item is None:
            return
        document_id = int(id_item.data(Qt.ItemDataRole.UserRole) or id_item.text())
        try:
            document = request_expense_api("GET", f"/api/expense-documents/{document_id}")["document"]
            source_path = self._download_expense_original(document) if document["has_original"] else None
        except Exception as error:
            QMessageBox.warning(self, "Документ", f"Не удалось открыть основание: {error}")
            return
        fields = dict(document)
        fields["raw_text"] = document.get("recognized_text") or ""
        suggestions = match_objects(fields["raw_text"], self._expense_object_candidates())
        self._expense_document_review_dialog(
            document_id, source_path, fields, suggestions, document["allocations"]
        )

    def setup_expenses_tab(self):
        layout = QVBoxLayout(self.tab_expenses)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)
        self.exp_document_tabs = QTabWidget(self.tab_expenses)
        self.exp_documents_page = QWidget()
        page_layout = QVBoxLayout(self.exp_documents_page)
        page_layout.setContentsMargins(8, 8, 8, 8)
        page_layout.setSpacing(10)

        title_row = QHBoxLayout()
        title_block = QVBoxLayout()
        title = QLabel("Расходы")
        title.setStyleSheet("font-size: 20px; font-weight: 700;")
        subtitle = QLabel("Проверьте документы и распределите затраты по фирме и объектам.")
        subtitle.setWordWrap(True)
        title_block.addWidget(title)
        title_block.addWidget(subtitle)
        title_row.addLayout(title_block, 1)
        actions_menu = QMenu(self)
        action_items = (
            ("Загрузить PDF / фото", self.upload_expense_document),
            ("Добавить вручную", self.open_manual_document_dialog),
            ("Проверить почту", self.open_mail_queue),
            ("Открыть входящие", self.open_incoming_documents),
            ("Распознать сохранённый оригинал", self.reprocess_selected_document),
            ("НДС по позициям", lambda: self.calculate_allocation_vat(self.table_supplier_documents)),
            ("Изменить документ", self.review_selected_document),
            ("Открыть оригинал", self.open_selected_document_original),
            ("Удалить документ", self.delete_selected_expense_document),
        )
        from incoming_documents import enabled as incoming_enabled
        self.exp_actions = {}
        for label, callback in action_items:
            if label in {"Проверить почту", "Открыть входящие"} and not incoming_enabled():
                continue
            action = actions_menu.addAction(label)
            action.triggered.connect(lambda _checked=False, handler=callback: handler())
            self.exp_actions[label] = action
        self.exp_actions["Удалить документ"].setObjectName("danger")
        actions_button = QToolButton()
        actions_button.setText("Ещё действия")
        actions_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        actions_button.setMenu(actions_menu)
        actions_button.setToolTip("Загрузка, распознавание и другие действия с расходами")
        if incoming_enabled():
            fortnox_button = QPushButton("Расходы из Fortnox…")
            def open_fortnox_expenses():
                from fortnox_expenses_ui import open_import
                open_import(self)
            fortnox_button.clicked.connect(open_fortnox_expenses)
            title_row.addWidget(fortnox_button, 0, Qt.AlignmentFlag.AlignTop)
        auto_categories_button = QPushButton("Авторазбор всех объектов")
        auto_categories_button.setObjectName("autoExpenseCategoriesAllObjects")
        auto_categories_button.clicked.connect(lambda: self.open_expense_category_review(all_objects=True, automatic=True))
        title_row.addWidget(auto_categories_button, 0, Qt.AlignmentFlag.AlignTop)
        title_row.addWidget(actions_button, 0, Qt.AlignmentFlag.AlignTop)
        page_layout.addLayout(title_row)

        self.mail_reminder_banner = QFrame(self.exp_documents_page)
        self.mail_reminder_banner.setObjectName("mailReminderBanner")
        desktop_theme.apply_style(
            self.mail_reminder_banner,
            "QFrame#mailReminderBanner { background-color: #26394b; "
            "border: 1px solid #2b6cb0; border-radius: 7px; }",
        )
        reminder_layout = QHBoxLayout(self.mail_reminder_banner)
        reminder_layout.setContentsMargins(12, 8, 12, 8)
        reminder_layout.setSpacing(10)
        reminder_text = QVBoxLayout()
        self.mail_reminder_title = QLabel("Проверить новые фактуры в почте?")
        self.mail_reminder_title.setStyleSheet("font-weight: 700;")
        self.mail_reminder_last_check = QLabel("Последняя успешная проверка: ещё не выполнялась")
        self.mail_reminder_last_check.setWordWrap(True)
        desktop_theme.apply_style(
            self.mail_reminder_last_check, "QLabel { color: #a0aec0; }")
        self.mail_reminder_result = QLabel("")
        self.mail_reminder_result.setWordWrap(True)
        desktop_theme.apply_style(
            self.mail_reminder_result, "QLabel { color: #a0aec0; }")
        reminder_text.addWidget(self.mail_reminder_title)
        reminder_text.addWidget(self.mail_reminder_last_check)
        reminder_text.addWidget(self.mail_reminder_result)
        reminder_layout.addLayout(reminder_text, 1)
        self.mail_reminder_check = QPushButton("Проверить")
        self.mail_reminder_check.setObjectName("primaryAction")
        self.mail_reminder_check.clicked.connect(self.open_mail_queue)
        self.mail_reminder_later = QPushButton("Позже")
        self.mail_reminder_later.setObjectName("secondaryAction")
        self.mail_reminder_later.clicked.connect(self.mail_reminder_banner.hide)
        reminder_layout.addWidget(self.mail_reminder_check)
        reminder_layout.addWidget(self.mail_reminder_later)
        desktop_theme.adapt_box_layout(self.mail_reminder_banner, reminder_layout, compact_width=900)
        self.mail_reminder_banner.hide()
        page_layout.addWidget(self.mail_reminder_banner)

        self.exp_metrics = {}
        self.exp_metric_labels = {}
        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(9)
        for key, title_text, accent in (
            ("accounted", "Учтённые расходы", "#68d391"),
            ("review", "Требуют проверки", "#f6ad55"),
            ("unallocated", "Не распределены", "#63b3ed"),
        ):
            card = QFrame()
            card.setObjectName("expenseSummaryCard")
            desktop_theme.apply_style(
                card,
                "QFrame#expenseSummaryCard { background-color: #242933; border: 1px solid #323946; border-radius: 9px; }",
            )
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(13, 9, 13, 9)
            card_layout.setSpacing(3)
            label = QLabel(title_text)
            label.setStyleSheet("font-size: 12px; font-weight: 650;")
            value = QLabel("—")
            desktop_theme.apply_style(
                value, f"QLabel {{ font-size: 18px; font-weight: 750; color: {accent}; }}"
            )
            meta = QLabel("")
            meta.setWordWrap(True)
            meta.setStyleSheet("font-size: 12px;")
            card_layout.addWidget(label)
            card_layout.addWidget(value)
            card_layout.addWidget(meta)
            metrics_row.addWidget(card, 1)
            self.exp_metrics[key] = (value, meta)
            self.exp_metric_labels[key] = label
        page_layout.addLayout(metrics_row)

        filters = QGridLayout()
        filters.setHorizontalSpacing(8)
        filters.setVerticalSpacing(3)
        filters.addWidget(QLabel("Период с"), 0, 0)
        filters.addWidget(QLabel("по"), 0, 1)
        filters.addWidget(QLabel("Объект / назначение"), 0, 2)
        filters.addWidget(QLabel("Состояние"), 0, 3)
        filters.addWidget(QLabel("Поставщик или номер документа"), 0, 4)
        today = QDate.currentDate()
        month_start = QDate(today.year(), today.month(), 1)
        month_end = month_start.addMonths(1).addDays(-1)
        self.exp_date_from = create_date_field(month_start.toString("yyyy-MM-dd"))
        self.exp_date_to = create_date_field(month_end.toString("yyyy-MM-dd"))
        for date_field in (self.exp_date_from, self.exp_date_to):
            date_field.setMinimumWidth(112)
            date_field.setMaximumWidth(155)
        filters.addWidget(self.exp_date_from, 1, 0)
        filters.addWidget(self.exp_date_to, 1, 1)
        self.exp_filter_object = QComboBox()
        self.exp_filter_object.setMinimumWidth(110)
        filters.addWidget(self.exp_filter_object, 1, 2)
        self.exp_filter_status = QComboBox()
        self.exp_filter_status.setMinimumWidth(120)
        for label, key in (
            ("Активные", "active"),
            ("Все состояния", "all"),
            ("Требуют проверки", "requires_review"),
            ("Отложен", "later"),
            ("Учтён", "accounted"),
            ("Не учитывать", "ignored"),
            ("Ошибка / передача", "transfer"),
        ):
            self.exp_filter_status.addItem(label, key)
        filters.addWidget(self.exp_filter_status, 1, 3)
        self.exp_search = QLineEdit()
        self.exp_search.setPlaceholderText("Например, поставщик или номер фактуры")
        self.exp_search.setClearButtonEnabled(True)
        filters.addWidget(self.exp_search, 1, 4)
        filters.setColumnStretch(4, 1)
        self.exp_filter_unallocated = QCheckBox("Только нераспределённые")
        self.exp_filter_unallocated.hide()
        page_layout.addLayout(filters)

        self.exp_api_status_lbl = QLabel("")
        self.exp_api_status_lbl.setWordWrap(True)
        self.exp_docs_state_counts_lbl = QLabel()
        self.exp_docs_state_counts_lbl.setWordWrap(True)
        self.exp_docs_state_counts_lbl.hide()
        self.exp_docs_state_legend_lbl = QLabel()
        self.exp_docs_state_legend_lbl.setWordWrap(True)
        self.exp_docs_state_legend_lbl.setAccessibleName("Легенда цветов состояний расходов")
        self.exp_docs_state_legend_lbl.hide()
        theme_manager = getattr(QApplication.instance(), "_smartreport_theme", None)
        if theme_manager is not None:
            theme_manager.changed.connect(self._update_expense_register_legend)
        self._update_expense_register_legend()

        legacy_totals = QHBoxLayout()
        for attribute, label in (
            ("exp_docs_gross_lbl", "Сумма с НДС"),
            ("exp_docs_vat_lbl", "Известный НДС"),
            ("exp_docs_net_lbl", "Сумма без НДС"),
            ("exp_docs_unallocated_lbl", "К распределению, не входит в учтённое"),
            ("exp_docs_review_lbl", "Требуют проверки"),
        ):
            value = QLabel("—")
            value.setWordWrap(True)
            value.setToolTip(label)
            desktop_theme.apply_style(value, "font-weight: bold; color: #63b3ed; border: none;")
            setattr(self, attribute, value)
            legacy_totals.addWidget(QLabel(f"{label}:"))
            legacy_totals.addWidget(value)
            value.hide()

        self.table_supplier_documents = QTableWidget(0, 9)
        self.table_supplier_documents.setHorizontalHeaderLabels([
            "ID", "Дата", "Поставщик", "№ документа", "Назначение / распределение",
            "Сумма фактуры с НДС", "Без НДС", "НДС", "Состояние",
        ])
        self.table_supplier_documents.setColumnHidden(0, True)
        self.table_supplier_documents.setColumnHidden(3, True)
        self.table_supplier_documents.setColumnHidden(7, True)
        self.table_supplier_documents.setHorizontalHeaderLabels([
            "ID", "Дата", "Поставщик / документ", "№ документа", "Назначение",
            "Сумма фактуры с НДС", "Без НДС", "НДС", "Состояние",
        ])
        document_header = self.table_supplier_documents.horizontalHeader()
        for column, width in {1: 90, 2: 180, 5: 135, 6: 115, 8: 150}.items():
            document_header.resizeSection(column, width)
        document_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table_supplier_documents.setItemDelegate(
            desktop_ui.ExpenseRegisterTableDelegate(self.table_supplier_documents))
        self.table_supplier_documents.setAlternatingRowColors(True)
        self.table_supplier_documents.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_supplier_documents.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table_supplier_documents.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_supplier_documents.setWordWrap(True)
        self.table_supplier_documents.verticalHeader().setVisible(False)
        self.table_supplier_documents.verticalHeader().setDefaultSectionSize(48)
        self.table_supplier_documents.setMinimumHeight(190)
        self.table_supplier_documents.setAccessibleName("Реестр документов расходов")
        self.table_supplier_documents.cellDoubleClicked.connect(self.open_selected_document_original)
        self.table_supplier_documents.currentCellChanged.connect(
            self._update_expense_detail)

        register_panel = QFrame()
        register_panel.setObjectName("expensePanel")
        register_layout = QVBoxLayout(register_panel)
        register_layout.setContentsMargins(0, 0, 0, 0)
        register_title_row = QHBoxLayout()
        register_title = QLabel("Документы")
        register_title.setStyleSheet("font-size: 13px; font-weight: 700;")
        self.exp_docs_result_count = QLabel("—")
        register_title_row.addWidget(register_title)
        register_title_row.addStretch(1)
        self.exp_mail_filter = QComboBox()
        self.exp_mail_filter.setObjectName("expenseMailGroup")
        self.exp_mail_filter.setAccessibleName("Документы из одного письма")
        self.exp_mail_filter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.exp_mail_filter.setMinimumContentsLength(18)
        self.exp_mail_filter.setMaximumWidth(490)
        self.exp_mail_filter.hide()
        self.exp_mail_filter.currentIndexChanged.connect(self.load_expense_documents)
        register_title_row.addWidget(self.exp_mail_filter, 3)
        register_title_row.addWidget(self._expense_original_archive_button(self.table_supplier_documents))
        register_title_row.addWidget(self.exp_docs_result_count)
        register_layout.addLayout(register_title_row)
        register_layout.addWidget(self.table_supplier_documents, 1)

        self.exp_detail_scroll = QScrollArea()
        self.exp_detail_scroll.setWidgetResizable(True)
        self.exp_detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.exp_detail_scroll.setMinimumWidth(260)
        self.exp_detail_content = QFrame()
        self.exp_detail_content.setObjectName("expensePanel")
        detail_layout = QVBoxLayout(self.exp_detail_content)
        detail_layout.setContentsMargins(12, 12, 12, 12)
        detail_layout.setSpacing(8)
        heading_row = QHBoxLayout()
        self.exp_detail_supplier = QLabel("Выберите документ")
        self.exp_detail_supplier.setStyleSheet("font-size: 15px; font-weight: 700;")
        self.exp_detail_supplier.setWordWrap(True)
        self.exp_detail_status = QLabel("")
        self.exp_detail_status.setWordWrap(True)
        heading_row.addWidget(self.exp_detail_supplier, 1)
        heading_row.addWidget(self.exp_detail_status, 0, Qt.AlignmentFlag.AlignTop)
        detail_layout.addLayout(heading_row)

        self.exp_detail_preview = QLabel("Выберите фактуру, чтобы проверить оригинал и реквизиты.")
        self.exp_detail_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.exp_detail_preview.setWordWrap(True)
        self.exp_detail_preview.setMinimumHeight(110)
        desktop_theme.apply_style(
            self.exp_detail_preview,
            "QLabel { background-color: #2a313d; border: 1px solid #323946; border-radius: 8px; padding: 8px; }",
        )
        detail_layout.addWidget(self.exp_detail_preview)
        self.exp_detail_original_button = QPushButton("Открыть оригинал")
        self.exp_detail_original_button.clicked.connect(self.open_selected_document_original)
        self.exp_detail_copy_button = QPushButton("Скачать копию")
        self.exp_detail_copy_button.clicked.connect(
            lambda: self._save_selected_expense_original(self.table_supplier_documents)
        )
        self.exp_detail_copy_button.setToolTip("Сохраняет оригинал со всеми страницами.")
        original_actions = QHBoxLayout()
        original_actions.addWidget(self.exp_detail_original_button)
        original_actions.addWidget(self.exp_detail_copy_button)
        detail_layout.addLayout(original_actions)

        info_grid = QGridLayout()
        self.exp_detail_values = {}
        for index, (key, caption) in enumerate((
            ("supplier", "Поставщик"), ("date", "Дата"),
            ("number", "Номер документа"), ("category", "Категория"),
            ("net", "Фактура без НДС"), ("vat", "НДС фактуры"),
            ("gross", "Сумма фактуры с НДС"), ("destination", "Назначение"),
        )):
            cell = QVBoxLayout()
            label = QLabel(caption)
            label.setStyleSheet("font-size: 12px;")
            value = QLabel("—")
            value.setWordWrap(True)
            value.setStyleSheet("font-size: 13px; font-weight: 650;")
            cell.addWidget(label)
            cell.addWidget(value)
            info_grid.addLayout(cell, index // 2, index % 2)
            self.exp_detail_values[key] = value
        detail_layout.addLayout(info_grid)
        from invoice_split_ui import InvoiceSplitView
        self.exp_split_view = InvoiceSplitView()
        detail_layout.addWidget(self.exp_split_view)
        self.exp_detail_progress = QLabel("")
        self.exp_detail_progress.setWordWrap(True)
        detail_layout.addWidget(self.exp_detail_progress)
        self.exp_assign_button = QPushButton("Назначить расход")
        self.exp_assign_button.clicked.connect(self.assign_selected_expense_document)
        detail_layout.addWidget(self.exp_assign_button)
        self.exp_primary_action = QPushButton("Проверить фактуру")
        self.exp_primary_action.setObjectName("primaryAction")
        self.exp_primary_action.setMinimumHeight(38)
        self.exp_primary_action.clicked.connect(self.expense_detail_primary_action)
        detail_layout.addWidget(self.exp_primary_action)
        self.exp_bcm_action = QPushButton("Учесть в долге BCM Car")
        self.exp_bcm_action.hide()
        self.exp_bcm_action.clicked.connect(self._post_bcm_expense)
        detail_layout.addWidget(self.exp_bcm_action)
        self.exp_detail_hint = QLabel("")
        self.exp_detail_hint.setWordWrap(True)
        self.exp_detail_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        detail_layout.addWidget(self.exp_detail_hint)
        detail_layout.addStretch(1)
        self.exp_detail_scroll.setWidget(self.exp_detail_content)

        self.expense_splitter = ResponsiveExpenseSplitter(self.exp_documents_page)
        self.expense_splitter.addWidget(register_panel)
        self.expense_splitter.addWidget(self.exp_detail_scroll)
        self.expense_splitter.setStretchFactor(0, 3)
        self.expense_splitter.setStretchFactor(1, 2)
        page_layout.addWidget(self.expense_splitter, 1)

        information_row = QHBoxLayout()
        self.exp_api_status_lbl.setMinimumHeight(0)
        information_row.addWidget(self.exp_api_status_lbl, 1)
        page_layout.addLayout(information_row)

        self.exp_document_tabs.addTab(self.exp_documents_page, "Все документы")
        self.expense_splitter.track_window(self.window())
        self.exp_document_tabs.setUsesScrollButtons(True)
        self.exp_document_tabs.setElideMode(Qt.TextElideMode.ElideNone)
        self.exp_document_tabs.addTab(self.tab_object_expenses, "По объектам")
        from company_expenses_ui import CompanyExpensesWidget
        self.company_expenses = CompanyExpensesWidget(
            fetch_all_expense_documents, self._company_article_review, self._save_company_articles,
            self._reveal_expense_document, ObjectOverviewTask,
            originals=self._download_object_report_originals,
            open_original=self._open_expense_document_original, today=stockholm_today,
        )
        self.exp_document_tabs.addTab(self.company_expenses, "Расходы фирмы")
        self.exp_document_tabs.currentChanged.connect(self._on_expense_view_changed)
        layout.addWidget(self.exp_document_tabs, 1)
        self.exp_date_from.dateChanged.connect(self.load_expense_documents)
        self.exp_date_to.dateChanged.connect(self.load_expense_documents)
        self.exp_filter_object.currentIndexChanged.connect(self.load_expense_documents)
        self.exp_filter_unallocated.toggled.connect(self.load_expense_documents)
        self.exp_filter_status.currentIndexChanged.connect(self.load_expense_documents)
        self.exp_search.textChanged.connect(self.load_expense_documents)
        self.table_supplier_documents.currentCellChanged.connect(self._on_expense_row_changed)

    def _on_expense_row_changed(self, row, *_):
        if row < 0:
            return
        item = self.table_supplier_documents.item(row, 0)
        document = item.data(Qt.ItemDataRole.UserRole) if item else None
        if isinstance(document, dict):
            self._selected_expense_identity = self._expense_document_identity(document)
            self._selected_expense_document_snapshot = dict(document)
            self._expense_reveal_identity = None
            self._expense_selection_message = ""

    def _expense_document_hidden_reasons(self, document):
        """Причины, по которым текущие фильтры реестра скрывают документ."""
        if not hasattr(self, "exp_date_from"):
            return []
        reasons = []
        date_from = self.exp_date_from.text().strip()
        mail_group = getattr(self, "_active_mail_group", None)
        if mail_group and document.get("incoming_document_id") not in mail_group.ids:
            reasons.append("выбрано другое письмо")
        date_to = self.exp_date_to.text().strip()
        document_date = str(document.get("document_date") or "")
        if QDate.fromString(document_date, "yyyy-MM-dd").isValid() and not date_from <= document_date <= date_to:
            reasons.append(f"дата документа {document_date} вне периода {date_from} — {date_to}")
        selected_filter = self.exp_filter_object.currentData()
        allocations = document.get("allocations") or []
        if (selected_filter == "unassigned" and allocations
                or selected_filter == "company" and not any(
                    item.get("object_id") is None and item.get("destination", "company") == "company"
                    for item in allocations)
                or isinstance(selected_filter, int) and not any(
                    item.get("object_id") == selected_filter for item in allocations)):
            reasons.append("выбран другой объект или назначение")
        if ((self.exp_filter_unallocated.isChecked() or selected_filter == "unassigned")
                and not self._expense_register_is_unallocated(document)):
            reasons.append("включён фильтр «Только нераспределённые»")
        status_filter = self.exp_filter_status.currentData()
        status_key = self._expense_register_status_key(document)
        if not (status_filter == "all" or status_filter == "active" and status_key != "ignored"
                or status_key == status_filter):
            reasons.append(f"фильтр состояния «{self.exp_filter_status.currentText()}»")
        search_text = self.exp_search.text().strip().casefold()
        if search_text and search_text not in " ".join(
                str(document.get(key) or "") for key in ("supplier_name", "invoice_number")).casefold():
            reasons.append("поиск по поставщику или номеру")
        return reasons

    def _reveal_expense_document(self, document, *, show_tab=False):
        """Расширяет фильтры до документа, не меняя его дату, и выбирает его по ID."""
        identity = self._expense_document_identity(document)
        self._selected_expense_identity = identity
        self._expense_reveal_identity = identity
        self._selected_expense_document_snapshot = dict(document)
        widgets = (self.exp_date_from, self.exp_date_to, self.exp_filter_object,
                   self.exp_filter_unallocated, self.exp_filter_status, self.exp_search,
                   self.exp_document_tabs)
        if hasattr(self, "exp_mail_filter"):
            widgets += (self.exp_mail_filter,)
        blockers = [QSignalBlocker(widget) for widget in widgets]
        try:
            document_date = QDate.fromString(str(document.get("document_date") or ""), "yyyy-MM-dd")
            if document_date.isValid():
                if document_date < self.exp_date_from.date():
                    self.exp_date_from.setDate(document_date)
                if document_date > self.exp_date_to.date():
                    self.exp_date_to.setDate(document_date)
            if self.exp_filter_object.currentData() is not None:
                self.exp_filter_object.setCurrentIndex(0)
            self.exp_filter_unallocated.setChecked(False)
            self.exp_filter_status.setCurrentIndex(max(0, self.exp_filter_status.findData("all")))
            if hasattr(self, "exp_mail_filter"):
                self.exp_mail_filter.setCurrentIndex(0)
            self.exp_search.clear()
            self.exp_document_tabs.setCurrentIndex(0)
        finally:
            del blockers
        self._invalidate_expense_reads()
        if show_tab:
            self.tabs.setCurrentIndex(3)
        self.load_expense_documents()

    def _reveal_analytics_expense(self, document):
        self._reveal_expense_document(document, show_tab=True)

    def _focus_revealed_expense(self):
        identity = getattr(self, "_expense_reveal_identity", None)
        if identity is None:
            return False
        table = self.table_supplier_documents
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            document = item.data(Qt.ItemDataRole.UserRole) if item else None
            if isinstance(document, dict) and self._expense_document_identity(document) == identity:
                self._expense_reveal_identity = None
                self._expense_selection_message = ""
                table.setCurrentCell(row, 2)
                table.scrollToItem(table.item(row, 2), QAbstractItemView.ScrollHint.PositionAtCenter)
                return True
        return False

    def _confirm_show_hidden_expense_document(self, document, reasons, intro):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Документ скрыт фильтром")
        box.setText(
            f"{intro}\n\nТекущий фильтр скрывает документ: {'; '.join(reasons)}.\n"
            "Дата документа не изменялась."
        )
        show_button = box.addButton("Показать документ", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Оставить фильтр", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        return box.clickedButton() is show_button

    def _offer_hidden_expense_document(self, document, intro):
        """Возвращает True, если документ уже виден; иначе предлагает его показать."""
        reasons = self._expense_document_hidden_reasons(document)
        if not reasons:
            return True
        if self._confirm_show_hidden_expense_document(document, reasons, intro):
            self._reveal_expense_document(document)
        return False

    def _open_existing_expense_document(self, document):
        self._selected_expense_identity = self._expense_document_identity(document)
        intro = "Этот оригинал уже есть в реестре или очереди синхронизации; второй расход не создан."
        reasons = self._expense_document_hidden_reasons(document)
        if reasons:
            if not self._confirm_show_hidden_expense_document(document, reasons, intro):
                return
            self._reveal_expense_document(document)
        else:
            QMessageBox.information(
                self, "Документ уже загружен", intro + " Сейчас откроется карточка этого документа.",
            )
        self._expense_document_review_dialog(document=document)
    @staticmethod
    def _expense_document_identity(document):
        client_id = str(document.get("client_id") or "").strip()
        if client_id:
            return ("expense-client", client_id)
        incoming_id = document.get("incoming_document_id")
        if incoming_id is not None:
            return ("incoming-review", str(incoming_id))
        document_id = document.get("id")
        if document_id is not None:
            return ("expense-server", str(document_id))
        return None

    @staticmethod
    def _expense_selected_allocations(document, selected_filter):
        allocations = document.get("allocations") or []
        if isinstance(selected_filter, int):
            return [item for item in allocations if item.get("object_id") == selected_filter]
        if selected_filter == "company":
            return [
                item for item in allocations
                if item.get("object_id") is None
                and item.get("destination", "company") == "company"
            ]
        return []

    @staticmethod
    def _expense_allocation_total(allocations, field):
        amounts = [parse_decimal(item.get(field)) for item in allocations]
        if not amounts or any(amount is None for amount in amounts):
            return None
        return sum(amounts, Decimal(0))

    @classmethod
    def _expense_totals_label(cls, totals, incomplete=False):
        label = cls._expense_money_label(totals)
        if not incomplete:
            return label
        if not totals:
            return "Неизвестно"
        return f"Частично известно: {label}"

    def _update_expense_summary_cards(self, documents):
        buckets = {"accounted": [], "review": [], "unallocated": []}
        for document in documents:
            status = self._expense_register_status_key(document)
            if status == "accounted":
                buckets["accounted"].append(document)
            elif status == "requires_review":
                buckets["review"].append(document)
            if status not in {"accounted", "ignored"}:
                remaining = self._expense_register_unallocated_amount(document)
                if remaining is None or remaining != 0:
                    buckets["unallocated"].append(document)

        def totals(rows, field):
            result = {}
            incomplete = False
            selected_filter = (
                self.exp_filter_object.currentData()
                if hasattr(self, "exp_filter_object") else None
            )
            allocation_scope = isinstance(selected_filter, int) or selected_filter == "company"
            for row in rows:
                if allocation_scope:
                    allocations = self._expense_selected_allocations(row, selected_filter)
                    amount = self._expense_allocation_total(allocations, field)
                    incomplete = incomplete or amount is None
                else:
                    amount = parse_decimal(row.get(field))
                if amount is not None:
                    currency = row.get("currency_code")
                    if not currency or currency == "UNKNOWN":
                        incomplete = True
                        continue
                    result[currency] = result.get(currency, Decimal(0)) + amount
            return self._expense_totals_label(result, incomplete)

        if not hasattr(self, "exp_metrics"):
            return
        accounted, review, unallocated = (
            self.exp_metrics[key] for key in ("accounted", "review", "unallocated")
        )
        selected_filter = (
            self.exp_filter_object.currentData()
            if hasattr(self, "exp_filter_object") else None
        )
        allocation_scope = isinstance(selected_filter, int) or selected_filter == "company"
        labels = getattr(self, "exp_metric_labels", {})
        if allocation_scope:
            selected_title = (
                "Учтённая доля объекта" if isinstance(selected_filter, int)
                else "Учтённые общие расходы"
            )
            if "accounted" in labels:
                labels["accounted"].setText(selected_title)
            if "review" in labels:
                labels["review"].setText(
                    "Доля объекта требует проверки" if isinstance(selected_filter, int)
                    else "Общие расходы требуют проверки"
                )
            if "unallocated" in labels:
                labels["unallocated"].setText("Остаток полных документов")
        else:
            for key, title in (
                ("accounted", "Учтённые расходы"),
                ("review", "Требуют проверки"),
                ("unallocated", "Не распределены"),
            ):
                if key in labels:
                    labels[key].setText(title)
        accounted[0].setText(totals(buckets["accounted"], "gross_amount"))
        accounted[1].setText(
            ("доля с НДС · доля без НДС " if allocation_scope else "с НДС · без НДС ")
            + totals(buckets["accounted"], "net_amount")
        )
        review[0].setText(totals(buckets["review"], "gross_amount"))
        review[1].setText(
            ("доля с НДС · " if allocation_scope else "с НДС · ")
            + f"{len(buckets['review'])} "
            + ("долей, отдельно от учтённых" if allocation_scope else "документа, отдельно от учтённых")
        )
        unallocated_amounts = {}
        incomplete_unallocated = False
        for document in buckets["unallocated"]:
            amount = self._expense_register_unallocated_amount(document)
            if amount is not None and amount != 0:
                currency = document.get("currency_code")
                if not currency or currency == "UNKNOWN":
                    incomplete_unallocated = True
                    continue
                unallocated_amounts[currency] = unallocated_amounts.get(
                    currency, Decimal(0)
                ) + amount
        unallocated[0].setText(self._expense_totals_label(unallocated_amounts, incomplete_unallocated))
        unallocated[1].setText(
            f"остаток с НДС · {len(buckets['unallocated'])} документа, "
            + ("полные суммы документов; не доля объекта" if allocation_scope
               else "не входят в учтённые")
        )

    def _update_expense_detail(self, *_):
        if not hasattr(self, "exp_detail_supplier"):
            return
        document = self._selected_expense_document(self.table_supplier_documents, notify=False)
        if hasattr(self, "exp_bcm_action"):
            self._update_bcm_action(document)
        if document is None:
            selection_message = str(getattr(self, "_expense_selection_message", "") or "")
            self.exp_split_view.set_split([], {})
            self.exp_detail_supplier.setText(
                "Ранее выбранный документ скрыт"
                if selection_message and "скрыт" in selection_message.casefold()
                else "Выбранный документ недоступен"
                if selection_message else "Выберите документ"
            )
            self.exp_detail_status.setText("Выбор не изменён" if selection_message else "")
            self.exp_detail_preview.setPixmap(QPixmap())
            self.exp_detail_preview.setText(
                selection_message
                or "Выберите фактуру, чтобы проверить оригинал и реквизиты."
            )
            for value in self.exp_detail_values.values():
                value.setText("—")
            self.exp_detail_progress.setText("")
            self.exp_detail_hint.setText(
                "Снимите фильтр, чтобы вернуться к документу."
                if selection_message and "скрыт" in selection_message.casefold()
                else "Обновите реестр: документ больше не найден в текущем снимке."
                if selection_message else ""
            )
            self.exp_assign_button.setEnabled(False)
            self.exp_primary_action.setEnabled(False)
            self.exp_detail_original_button.setEnabled(False)
            self.exp_detail_copy_button.setEnabled(False)
            return

        status = self._expense_register_status_key(document)
        split_rows = document.get("allocations") or []
        is_proposal = False
        objects = getattr(self, "_expense_objects", []) or []
        if (document.get("order_proposals") and status != "accounted"
                and not SmartReportApp._expense_has_assignment(document)):
            from document_costs import propose_object_allocations
            proposed = propose_object_allocations(document, objects)
            if proposed["parts"] and not proposed["errors"]:
                split_rows = proposed["parts"]
                is_proposal = True
        object_names = {obj["id"]: obj.get("name") for obj in objects}
        self.exp_split_view.set_split(
            [{**part, "object_name": part.get("object_name") or object_names.get(part.get("object_id"))}
             for part in split_rows], document, proposal=is_proposal,
        )
        currency = currency_label(document.get("currency_code"))

        def money_value(key):
            value = parse_decimal(document.get(key))
            if value is None and key in {"net_amount", "vat_amount"} and SmartReportApp._transport_tax_decision(document):
                return "НДС не применяется"
            return f"{value:,.2f} {currency}" if value is not None else "Не указана"

        self.exp_detail_supplier.setText(document.get("supplier_name") or "Не указан поставщик")
        self.exp_detail_values["supplier"].setText(document.get("supplier_name") or "Не указан")
        self.exp_detail_values["date"].setText(document.get("document_date") or "Не указана")
        self.exp_detail_values["number"].setText(document.get("invoice_number") or "Не указан")
        self.exp_detail_values["category"].setText(document.get("expense_category") or "—")
        self.exp_detail_values["net"].setText(money_value("net_amount"))
        self.exp_detail_values["vat"].setText(money_value("vat_amount"))
        self.exp_detail_values["gross"].setText(money_value("gross_amount"))
        self.exp_detail_values["destination"].setText(
            self._expense_distribution_label(document) or "Не назначено"
        )

        status_label = self._expense_register_status_label(document)
        if status == "ignored":
            status_label = f"Исключён — {document.get('exclusion_reason') or 'Не фактура'}"
        if status == "requires_review" and SmartReportApp._expense_has_assignment(document):
            status_label = "Назначено · ждёт проверки"
        self.exp_detail_status.setText(status_label)
        tone = self._expense_register_row_tone(document)
        status_colors = {
            "unassigned": ("#4a3b24", "#f6ad55"),
            "distributed": ("#26394b", "#90cdf4"),
            "accounted": ("#1c4532", "#68d391"),
            "neutral": ("#30343b", "#cbd5e1"),
        }
        background, foreground = status_colors.get(
            "error" if self._expense_register_has_transfer_error(document) else tone,
            ("#632c2c", "#fca5a5"),
        )
        desktop_theme.apply_style(
            self.exp_detail_status,
            f"QLabel {{ background-color: {background}; color: {foreground}; "
            "border-radius: 8px; padding: 4px 7px; font-size: 12px; font-weight: 650; }",
        )

        allocated = SmartReportApp._expense_has_assignment(document)
        verified = status == "accounted"
        if status == "ignored":
            self.exp_detail_progress.setText("Исключён — не фактура")
            self.exp_detail_hint.setText(
                "Оригинал сохранён. Чтобы вернуть документ в очередь проверки, откройте его "
                "и нажмите «Восстановить документ»."
            )
        else:
            self.exp_detail_progress.setText(
                ("✓ Проверено   " if verified else "1 · Проверить   ")
                + ("✓ Назначено   " if allocated else "2 · Назначить   ")
                + ("✓ Учтено" if verified else "3 · Подтвердить")
            )
            self.exp_detail_hint.setText(
                "Назначение не подтверждает расход: в учёт входят только подтверждённые документы."
                if allocated and not verified else
                ("Расход подтверждён и включён в учтённые суммы." if verified else
                 "Сверьте реквизиты с оригиналом и подтвердите расход после проверки.")
            )

        prefers_incoming = SmartReportApp._expense_document_prefers_incoming_review(document)
        self.exp_assign_button.setEnabled(not verified)
        if prefers_incoming:
            self.exp_assign_button.setText("Назначение во входящих документах")
            self.exp_assign_button.setToolTip(
                "Откройте проверку входящего документа, чтобы изменить назначение."
            )
        else:
            self.exp_assign_button.setText("Изменить назначение" if allocated else "Назначить расход")
            self.exp_assign_button.setToolTip("Сохранить назначение отдельно от подтверждения расхода.")

        transfer_retry = (
            status == "transfer"
            and document.get("sync_state") in {"pending", "unverified"}
            and bool(document.get("sync_error"))
        )
        self.exp_primary_action.setEnabled(True)
        if transfer_retry:
            self.exp_primary_action.setText("Повторить передачу")
            self.exp_primary_action.setToolTip("Повторить отправку сохранённого расхода на сервер.")
        elif status == "ignored":
            self.exp_primary_action.setText("Открыть исключённый документ")
            self.exp_primary_action.setToolTip("Оригинал сохранён; восстановление доступно в карточке документа.")
        elif status == "accounted":
            self.exp_primary_action.setText("Открыть распределение…")
            self.exp_primary_action.setToolTip("Показывает назначения, суммы и категории учтённой фактуры.")
        elif status == "transfer":
            self.exp_primary_action.setText("Проверить передачу")
            self.exp_primary_action.setToolTip("Открыть фактуру и проверить состояние передачи.")
        else:
            self.exp_primary_action.setText("Проверить фактуру")
        if status == "transfer" and document.get("sync_error"):
            self.exp_detail_hint.setText(str(document["sync_error"]))

        self.exp_detail_original_button.setEnabled(True)
        self.exp_detail_copy_button.setEnabled(bool(
            document.get("local_attachment_paths") or document.get("attachments") or document.get("has_original")
        ))
        self.exp_detail_preview.setPixmap(QPixmap())
        local_paths = [
            Path(path) for path in document.get("local_attachment_paths") or []
            if Path(path).is_file()
        ]
        if local_paths:
            source = local_paths[0]
            try:
                if source.suffix.casefold() == ".pdf":
                    import pypdfium2 as pdfium
                    pdf = pdfium.PdfDocument(str(source))
                    try:
                        image = pdf[0].render(scale=1.1).to_pil().convert("RGB")
                        qimage = QImage(
                            image.tobytes(), image.width, image.height, image.width * 3,
                            QImage.Format.Format_RGB888,
                        ).copy()
                        pixmap = QPixmap.fromImage(qimage)
                    finally:
                        pdf.close()
                else:
                    pixmap = QPixmap(str(source))
                if not pixmap.isNull():
                    self.exp_detail_preview.setPixmap(pixmap.scaled(
                        270, 210, Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    ))
                    self.exp_detail_preview.setText("")
                else:
                    self.exp_detail_preview.setText("Предпросмотр оригинала недоступен.")
            except Exception:
                logging.getLogger(__name__).exception(
                    "Не удалось показать оригинал расходного документа %s", source
                )
                self.exp_detail_preview.setText(
                    "Не удалось показать предпросмотр. Откройте оригинал отдельно."
                )
        else:
            self.exp_detail_preview.setText(
                "Оригинал сохранён отдельно. Откройте его для просмотра страниц."
                if document.get("has_original") or document.get("attachments")
                else "Оригинал к документу не прикреплён."
            )

    def _update_bcm_action(self, document):
        button = self.exp_bcm_action
        eligible = bcm_expenses.is_candidate(document)
        button.setVisible(eligible)
        if not eligible:
            return
        button.setText("Учесть в долге BCM Car")
        button.setEnabled(False)
        try:
            row = SmartReportApp._bcm_movement(document)
            if row and row["status"] == "posted":
                button.setText(f"Уже учтено в BCM Car · {row['amount'] / 100:,.2f} SEK")
                button.setToolTip("Сумма включена в карточку автомобиля.")
                return
            if row and row["status"] == "void":
                button.setText("Вернуть фактуру в долг BCM Car")
            bcm_expenses.invoice_cents(document)
            date.fromisoformat(str(document.get("document_date")))
            button.setEnabled(True)
            button.setToolTip("Учесть фактуру по BCM12S при получении.")
        except (ValueError, sqlite3.Error, OSError) as error:
            button.setToolTip(str(error) if document.get("document_date") else "Проверьте дату фактуры в расходах.")

    @staticmethod
    def _bcm_movement(document, paths=()):
        digest = None
        if (len(paths) == 1 and not document.get("original_sha256") and not document.get("attachments")
                and Path(paths[0]).is_file() and Path(paths[0]).stat().st_size <= 30 * 1024**2):
            digest = sha256_file(paths[0])
        keys = bcm_expenses.source_keys(document, SmartReportApp._expense_document_identity(document), digest)
        path = desktop_auth.app_data_dir() / "company-receivables.sqlite3"
        with debt_ledger(path) as db:
            return bcm_expenses.matching_movement(db, bcm_expenses.case_id(db), keys)

    def _post_bcm_expense(self, *, document=None, original_paths=None):
        if document is None:
            document = self._selected_expense_document(self.table_supplier_documents, notify=False)
        if not bcm_expenses.is_candidate(document):
            return
        try:
            identity = self._expense_document_identity(document)
            paths = ([Path(p) for p in original_paths] if original_paths
                     else self._expense_document_original_paths(document))
            pdfs = [p for p in paths if p.suffix.lower() == ".pdf"]
            if not pdfs:
                raise ValueError("Для учёта в долге нужен оригинал фактуры в PDF.")
            path = pdfs[0]
            if len(pdfs) > 1:
                names = [f"{i + 1}. {p.name}" for i, p in enumerate(pdfs)]
                chosen, ok = QInputDialog.getItem(self, "BCM Car", "Оригинал фактуры по BCM12S", names, 0, False)
                if not ok:
                    return
                path = pdfs[names.index(chosen)]
            if path.stat().st_size > 30 * 1024**2:
                raise ValueError("Максимальный размер PDF — 30 МБ.")
            pdf = path.read_bytes()
            recognized = str(document.get("recognized_text") or document.get("raw_text") or "")
            original_text = debt_pdf_text(pdf)
            text = original_text + "\n" + recognized
            if document.get("amount_due") in (None, "") and len(paths) == 1:
                from company_debts import amount_from_text
                original_due = amount_from_text(original_text or recognized)
                if original_due is not None:
                    document = dict(document, amount_due=Decimal(original_due) / 100)
            gross = bcm_expenses.invoice_cents(document)
            plates = bcm_expenses.vehicle_numbers(text)
            if plates and "BCM12S" not in plates:
                raise ValueError("В документе указан другой автомобиль. Проверьте оригинал.")
            cents = gross
            if plates != {"BCM12S"} or len(paths) > 1:
                amount, ok = QInputDialog.getDouble(self, "Сумма для BCM Car",
                    f"Итого по документу {gross / 100:,.2f} SEK. Укажите сумму только для BCM12S.",
                    0, 0, gross / 100, 2)
                if not ok:
                    return
                cents = round(amount * 100)
            with debt_ledger(desktop_auth.app_data_dir() / "company-receivables.sqlite3") as db:
                bcm_expenses.post_invoice(db, document, identity, path.name, pdf, cents)
            self.statusBar().showMessage(f"Учтено в долге BCM Car · {cents / 100:,.2f} SEK", 8000)
        except (ValueError, sqlite3.Error, OSError) as error:
            QMessageBox.warning(self, "BCM Car", str(error))
        self._update_bcm_action(self._selected_expense_document(self.table_supplier_documents, notify=False))

    def _bcm_review_strip(self, fields, saved_document, paths, parent):
        if not bcm_expenses.is_candidate(fields):
            return None
        from company_debts_ui import money
        strip = QFrame(parent)
        strip.setObjectName("bcmReviewStrip")
        bar = QHBoxLayout(strip)
        bar.setContentsMargins(12, 6, 12, 6)
        label = QLabel()
        bar.addWidget(label, 1)
        amount = QLabel()
        amount.setObjectName("bcmReviewAmount")
        bar.addWidget(amount)
        action = QPushButton("Учесть в долге BCM Car")
        bar.addWidget(action)

        def display():
            action.hide()
            amount.clear()
            background, ink = desktop_theme.SHIFT_CONFIRMED_BG, desktop_theme.SHIFT_CONFIRMED_FG
            try:
                row = SmartReportApp._bcm_movement(fields, paths)
                if row and row["status"] == "posted":
                    label.setText("✓  Учтено в долге BCM Car")
                    amount.setText(money(row["amount"]))
                    background, ink = desktop_theme.SHIFT_INVOICED_BG, desktop_theme.SHIFT_INVOICED_FG
                elif not SmartReportApp._expense_document_identity(saved_document):
                    label.setText("BCM Car · для учёта в долге сохраните фактуру")
                else:
                    label.setText("BCM Car · запись отменена" if row and row["status"] == "void"
                                  else "BCM Car · ожидает учёта")
                    action.setText("Вернуть фактуру в долг" if row and row["status"] == "void"
                                   else "Учесть в долге BCM Car")
                    action.show()
            except (ValueError, sqlite3.Error, OSError) as error:
                label.setText("BCM Car · статус недоступен")
                strip.setToolTip(str(error))
            desktop_theme.apply_style(strip, f"QFrame#bcmReviewStrip {{ background: {background}; border-radius: 6px; }}"
                                      f"QFrame#bcmReviewStrip QLabel {{ background: transparent; color: {ink}; }}"
                                      "QLabel#bcmReviewAmount { font-size: 15px; font-weight: bold; }")

        def post():
            self._post_bcm_expense(document=fields, original_paths=paths)
            display()

        def edited():
            if not action.isHidden():
                action.hide()
                label.setText("BCM Car · сохраните изменения фактуры перед учётом в долге")

        action.clicked.connect(post)
        display()
        # A separate ledger entry always refers to the saved expense, even if the form is cancelled.
        for edit in parent.findChildren(QLineEdit):
            edit.textChanged.connect(edited)
        for combo in parent.findChildren(QComboBox):
            combo.currentIndexChanged.connect(edited)
        return strip

    def assign_selected_expense_document(self, *_):
        document = self._selected_expense_document(self.table_supplier_documents, notify=False)
        if not document:
            return
        if SmartReportApp._expense_document_prefers_incoming_review(document):
            SmartReportApp._open_incoming_expense_review(self, document)
            return
        self._expense_document_review_dialog(document=document, assignment_only=True)

    def expense_detail_primary_action(self, *_):
        document = self._selected_expense_document(self.table_supplier_documents, notify=False)
        if not document:
            return
        if (
            self._expense_register_status_key(document) == "transfer"
            and document.get("sync_state") in {"pending", "unverified"}
            and document.get("sync_error")
        ):
            self._invalidate_expense_reads()
            self.sync_with_cloud()
            return
        self.review_selected_document()

    def open_mail_queue(self):
        from incoming_documents import enabled
        if not enabled():
            self.open_incoming_documents()
            return
        started = time.monotonic()
        self.open_incoming_documents(for_mail=True)
        viewer = getattr(self, "_incoming_viewer", None)
        if viewer is None:
            return
        from folder_mail import open_import_dialog
        dialog = open_import_dialog(viewer, on_complete=self.mail_import_completed)
        logging.info("Mail check dialog preparation %.2fs", time.monotonic()-started)
        return dialog

    def _format_mail_check_time(self, value):
        if not value:
            return "Последняя успешная проверка: ещё не выполнялась"
        try:
            checked_at = datetime.fromisoformat(value)
            if checked_at.tzinfo is None:
                raise ValueError("timezone missing")
        except ValueError:
            logging.warning("Invalid saved mail check timestamp")
            return "Последняя успешная проверка: дата недоступна"
        return "Последняя успешная проверка: " + checked_at.astimezone().strftime("%d.%m.%Y %H:%M")

    def _maybe_show_mail_reminder(self):
        from folder_mail import FolderError, load_reminder_state
        try:
            state = load_reminder_state()
        except (FolderError, OSError, ValueError):
            logging.exception("Не удалось прочитать состояние напоминания о почте")
            self.mail_reminder_last_check.setText(
                "Последняя успешная проверка: состояние недоступно")
            self.mail_reminder_result.setText(
                "Не удалось прочитать состояние проверки почты.")
            self.mail_reminder_banner.show()
            return
        self.mail_reminder_last_check.setText(
            self._format_mail_check_time(state.get("last_successful_check")))
        self.mail_reminder_banner.show()

    def mail_import_completed(self, successful, report):
        from folder_mail import FolderError, save_reminder_state
        successful = bool(
            successful and report and not report.get("stopped")
            and report.get("phase") == "finished"
            and report.get("completed") == report.get("total")
        )
        if not successful:
            self.mail_reminder_result.setText(
                "Проверка не завершена. Время последней успешной проверки не изменено.")
            return
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            save_reminder_state(last_successful_check=timestamp)
        except (FolderError, OSError, ValueError):
            logging.exception("Почта проверена, но время успешной проверки не сохранено")
            self.mail_reminder_result.setText(
                f"Новых документов: {report.get('new_drafts', 0)}. "
                "Не удалось сохранить время проверки.")
            return
        self.mail_reminder_last_check.setText(self._format_mail_check_time(timestamp))
        self.mail_reminder_result.setText(
            f"Проверка завершена. Новых документов: {report.get('new_drafts', 0)}. "
            "Расходы не подтверждены и не распределены.")
        if report.get("timings"):
            from folder_mail import timing_text
            self.mail_reminder_result.setText(self.mail_reminder_result.text() + "\n" + timing_text(report["timings"]))

    def incoming_register_snapshot(self):
        cached = getattr(self, "_expense_read_cache", {})
        if (None, None) not in cached or not getattr(self, "_expense_online", False):
            raise ValueError("Для проверки дублей нужен актуальный снимок обычного реестра. Передача остановлена.")
        documents = list(cached[(None, None)])
        conn = get_db_connection()
        try:
            documents.extend(json.loads(row[0]) for row in conn.execute(
                "SELECT payload_json FROM expense_document_outbox WHERE operation='upsert'"))
        finally:
            conn.close()
        return documents

    def refresh_incoming_capabilities(self):
        self._incoming_costs_supported = False
        result = request_expense_api("GET", "/api/expense-documents/capabilities")
        self._incoming_costs_supported = "object_costs_v1" in result.get("features", [])

    def incoming_delivery_pending(self, client_id):
        conn = get_db_connection()
        try:
            return conn.execute("SELECT state,last_error,operation,server_document_id,revision "
                                "FROM expense_document_outbox WHERE client_id=?",
                                (client_id,)).fetchone()
        finally:
            conn.close()

    def refresh_incoming_register(self):
        result = request_expense_api("GET", "/api/expense-documents")
        self._expense_read_cache[(None, None)] = list(result["documents"])
        self._expense_online = True
        self._expense_read_dirty = False

    def incoming_after_queue(self):
        self._expense_read_dirty = True
        self.load_expense_documents()
        self.background_sync_with_cloud()

    def incoming_review_changed(self):
        self.load_expense_documents()

    def _incoming_documents_root(self):
        profile = hashlib.sha256(
            str(Path(DB_FILE).resolve()).casefold().encode("utf-8")
        ).hexdigest()[:16]
        return desktop_auth.app_data_dir() / "incoming-documents" / profile

    def open_incoming_documents(self, document_id=None, *, for_mail=False):
        from incoming_documents import enabled, open_incoming
        if not enabled():
            QMessageBox.information(self, "Входящие документы", "Функция выключена; фоновых запусков нет.")
            return
        viewer = getattr(self, "_incoming_viewer", None)
        if viewer is not None and document_id is not None:
            try:
                exists = any(row["id"] == document_id for row in viewer.store.documents())
            except (OSError, sqlite3.Error, ValueError) as error:
                logging.exception("Не удалось найти входящий документ")
                QMessageBox.warning(self, "Входящие документы", f"Не удалось найти документ: {error}")
                return
            if not exists:
                QMessageBox.warning(self, "Входящие документы", "Документ не найден. Текущая карточка не изменена.")
                return
            if viewer.document_id != document_id and not viewer.keep_unsaved():
                return
        if viewer is None:
            try:
                viewer = open_incoming(self, self._incoming_documents_root(), document_id=document_id, for_mail=for_mail)
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                logging.exception("Не удалось открыть входящие документы")
                QMessageBox.warning(self, "Входящие документы", str(error))
                return
            self._incoming_viewer = viewer
            viewer.finished.connect(lambda: setattr(self, "_incoming_viewer", None))
        if document_id is not None:
            viewer.reload_documents(document_id=document_id)
            index = viewer.selector.findData(document_id)
            if index >= 0:
                viewer.selector.setCurrentIndex(index)
                if viewer.document_id != document_id:
                    viewer.select_document()
            else:
                QMessageBox.warning(self, "Входящие документы", "Документ не найден. Текущая карточка не изменена.")
                return
        viewer.show()
        viewer.raise_()
        viewer.activateWindow()
        if getattr(self, "_async_expense_reads", False):
            self._schedule_expense_read((None, None))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        splitter = getattr(self, "expense_splitter", None)
        if splitter is not None:
            splitter._update_orientation()

    def closeEvent(self, event):
        incoming = getattr(self, "_incoming_viewer", None)
        if incoming is not None and not incoming.close():
            event.ignore()
            return
        viewer = getattr(self, "_mail_viewer", None)
        if viewer is not None and not viewer.close():
            event.ignore()
            return
        assistant = getattr(self, "_assistant_dialog", None)
        if assistant is not None and not assistant.close():
            event.ignore()
            return
        from profile_sync_ui import ProfileWorker
        running = [worker for cls in (SyncWorker, ProfileWorker) for worker in self.findChildren(cls) if worker.isRunning()]
        if not running and not getattr(self, "_final_profile_sync", False) and getattr(self, "_profile_available", False):
            self._final_profile_sync = True
            self._start_profile_sync(force=True)
            if self._profile_worker:
                running.append(self._profile_worker)
        if running:
            if not getattr(self, "_closing_after_sync", False):
                self._closing_after_sync = True
                timer = getattr(self, "auto_sync_timer", None)
                if timer is not None:
                    timer.stop()
            for worker in running:
                if not getattr(worker, "_close_connected", False):
                    worker._close_connected = True
                    worker.finished.connect(self.close)
            self.statusBar().showMessage("Завершение синхронизации перед закрытием…")
            event.ignore()
            return
        session = getattr(self, "_sync_http_session", None)
        if session is not None:
            session.close()
            self._sync_http_session = None
        super().closeEvent(event)

    def open_assistant(self):
        import assistant_ui
        assistant_ui.open_dialog(self)

    def _on_expense_view_changed(self, index):
        if index == 2:
            self.company_expenses.reload()
            return
        self.load_expense_document_filters()
        if index == 0:
            self.load_expense_documents()
        else:
            self.load_object_expense_overview()

    @staticmethod
    def _require_company_articles():
        features = request_expense_api("GET", "/api/expense-documents/capabilities").get("features", [])
        if "company_expense_articles_v1" not in features:
            raise RuntimeError("Для подтверждения статей фирмы требуется обновление общего сервера.")

    def _company_article_review(self, rows):
        from company_expenses import review_proposals
        self._require_company_articles()
        objects, _online = self._expense_server_objects(include_inactive=True)
        return review_proposals(rows, request_expense_api, self._download_object_report_originals, objects)

    def _save_company_articles(self, changes):
        self._require_company_articles()
        return request_expense_api("POST", "/api/expense-documents/company-articles", json={"changes": changes})

    def setup_object_expenses_tab(self):
        layout = QVBoxLayout(self.tab_object_expenses)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Объект:"))
        self.object_expenses_object = QComboBox()
        self.object_expenses_object.setMinimumWidth(0)
        self.object_expenses_object.setMaximumWidth(420)
        controls.addWidget(self.object_expenses_object, 1)
        self.object_expenses_period_enabled = QCheckBox("За период")
        controls.addWidget(self.object_expenses_period_enabled)
        self.object_expenses_date_from = create_date_field(self.exp_date_from.text())
        self.object_expenses_date_to = create_date_field(self.exp_date_to.text())
        controls.addWidget(self.object_expenses_date_from)
        controls.addWidget(QLabel("по"))
        controls.addWidget(self.object_expenses_date_to)
        layout.addLayout(controls)

        self.object_expenses_selected_label = QLabel("Выберите объект или общие расходы фирмы.")
        self.object_expenses_selected_label.setWordWrap(True)
        layout.addWidget(self.object_expenses_selected_label)
        summary = QGridLayout()
        self.object_expenses_total_lbl = QLabel("Доля с НДС: —")
        self.object_expenses_vat_lbl = QLabel("НДС доли: —")
        self.object_expenses_net_lbl = QLabel("Доля без НДС: —")
        self.object_expenses_unallocated_lbl = QLabel("Не распределено в документах: —")
        for column, label in enumerate((
            self.object_expenses_total_lbl, self.object_expenses_vat_lbl,
            self.object_expenses_net_lbl, self.object_expenses_unallocated_lbl,
        )):
            label.setWordWrap(True)
            summary.addWidget(label, 0, column)
        self.object_expenses_category_labels = {}
        for index, category in enumerate(EXPENSE_CATEGORIES):
            label = QLabel(f"{category} · без НДС: —")
            label.setWordWrap(True)
            label.setVisible(False)
            self.object_expenses_category_labels[category] = label
            summary.addWidget(label, 1 + index // 3, index % 3)
        layout.addLayout(summary)

        self.object_expenses_table = QTableWidget(0, 9)
        self.object_expenses_table.setHorizontalHeaderLabels([
            "ID", "Дата", "Поставщик", "Документ", "Доля с НДС",
            "Без НДС", "НДС доли", "Категория · пояснение", "Статус распределения",
        ])
        self.object_expenses_table.setColumnHidden(0, True)
        object_header = self.object_expenses_table.horizontalHeader()
        for column, width in {1: 95, 3: 165, 4: 125, 5: 115, 6: 105, 8: 185}.items():
            object_header.resizeSection(column, width)
        object_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        object_header.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        self.object_expenses_table.setAlternatingRowColors(True)
        self.object_expenses_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.object_expenses_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.object_expenses_table.cellDoubleClicked.connect(self.open_selected_object_expense_original)
        controls.addWidget(self._expense_original_archive_button(self.object_expenses_table))
        layout.addWidget(self.object_expenses_table, 1)

        actions = QHBoxLayout()
        edit_button = QPushButton("Изменить документ")
        edit_button.clicked.connect(self.review_selected_object_expense)
        vat_button = QPushButton("НДС по позициям")
        vat_button.clicked.connect(lambda: self.calculate_allocation_vat(self.object_expenses_table))
        delete_button = QPushButton("Удалить документ")
        delete_button.setObjectName("danger")
        delete_button.clicked.connect(self.delete_selected_object_expense)
        open_button = QPushButton("Открыть оригинал")
        open_button.clicked.connect(self.open_selected_object_expense_original)
        copy_button = QPushButton("Скачать копию")
        copy_button.setToolTip("Сохраняет оригинал выбранного документа со всеми страницами.")
        copy_button.clicked.connect(lambda: self._save_selected_expense_original(self.object_expenses_table))
        classify_button = QPushButton("Разобрать расходы по категориям")
        classify_button.clicked.connect(self.open_expense_category_review)
        auto_classify_button = QPushButton("Авторазбор всех объектов")
        auto_classify_button.clicked.connect(lambda: self.open_expense_category_review(all_objects=True, automatic=True))
        retry_originals_button = QPushButton("Повторить проверку оригиналов")
        retry_originals_button.clicked.connect(self.retry_object_expense_original_recovery)
        for button in (
            edit_button, vat_button, delete_button, open_button, copy_button,
            auto_classify_button, classify_button, retry_originals_button,
        ):
            actions.addWidget(button)
        layout.addLayout(actions)
        self.object_expenses_object.currentIndexChanged.connect(self.load_object_expense_overview)
        self.object_expenses_period_enabled.toggled.connect(self.load_object_expense_overview)
        self.object_expenses_date_from.dateChanged.connect(self.load_object_expense_overview)
        self.object_expenses_date_to.dateChanged.connect(self.load_object_expense_overview)
        self.load_expense_document_filters()

    def _invalidate_expense_reads(self):
        if getattr(self, "_async_expense_reads", False):
            self._expense_read_attempts.clear()
            self._expense_refresh_again = self._expense_read_busy

    def _schedule_expense_read(self, key):
        self._expense_requested_key = key
        if self._expense_read_busy or time.monotonic() - self._expense_read_attempts.get(key, -1000) < 30:
            return
        self._expense_read_busy = True
        self._expense_read_attempts[key] = time.monotonic()
        task = ExpenseReadTask(key)
        self._expense_read_task = task
        task.signals.completed.connect(self._on_expense_read_completed)
        QThreadPool.globalInstance().start(task)

    def _on_expense_read_completed(self, key, objects, documents, error):
        refresh_again = getattr(self, "_expense_refresh_again", False)
        self._expense_refresh_again = False
        self._expense_read_busy = False
        self._expense_read_task = None
        was_online = self._expense_online
        self._expense_online = not error
        self._expense_read_error = error
        self._expense_read_attempts[key] = time.monotonic()
        objects_changed = False
        documents_changed = False
        if not error:
            documents_changed = self._expense_read_cache.get(key) != list(documents)
            objects_changed = self._expense_objects != list(objects)
            self._expense_read_cache[key] = list(documents)
            self._expense_objects = list(objects)
        incoming_changed = (
            documents_changed or objects_changed or was_online != self._expense_online
        )
        force_refresh = getattr(self, "_expense_read_force_refresh", False)
        self._expense_read_force_refresh = False
        should_refresh = incoming_changed or force_refresh
        if error and hasattr(self, "exp_api_status_lbl"):
            self.exp_api_status_lbl.setText(
                f"Общий реестр недоступен; сохранённый снимок не изменён. {error}"
            )
        incoming = getattr(self, "_incoming_viewer", None)
        if incoming is not None and should_refresh:
            incoming.refresh_server_review()
        if refresh_again:
            self._expense_read_attempts.clear()
        if getattr(self, "tabs", None) and self.tabs.currentIndex() == 3:
            if objects_changed or was_online != self._expense_online:
                self.load_expense_document_filters()
            if should_refresh:
                self.load_expense_documents()
                if self.exp_document_tabs.currentIndex() == 1:
                    self.load_object_expense_overview()
        elif should_refresh and getattr(self, "tabs", None) and self.tabs.currentIndex() == 5:
            self.load_object_overview()
        requested = getattr(self, "_expense_requested_key", key)
        if requested != key or refresh_again:
            self._schedule_expense_read(requested)

    def incoming_allocation_objects(self):
        return self._expense_server_objects(include_inactive=True)[0]

    def incoming_category_suggestions(self, proposals):
        from expense_category_ai import classify_unknown

        def request(payload):
            capabilities = request_expense_api("GET", "/api/expense-documents/capabilities")
            if "expense_category_ai_v1" not in capabilities.get("features", []):
                raise RuntimeError("Для ИИ-разбора товарных строк требуется обновление сервера.")
            return request_expense_api("POST", "/api/assistant/expense-categories", json=payload, timeout=105)

        from PyQt6.QtCore import QThread
        if not any(isinstance(items, dict) and any(
                item.get("category") == CATEGORY_UNCLASSIFIED and item.get("content") for item in items.values())
                for items in proposals.values()):
            return
        if QThread.currentThread() != QApplication.instance().thread():
            classify_unknown(proposals, request)
            return
        from PyQt6.QtWidgets import QProgressDialog
        loop = QEventLoop()
        task = ObjectOverviewTask(0, lambda: classify_unknown(proposals, request))
        task.signals.completed.connect(lambda *_args: loop.quit())
        progress = QProgressDialog("ИИ определяет категории по товарным строкам…", "", 0, 0, self)
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.show()
        QThreadPool.globalInstance().start(task)
        loop.exec()
        progress.close()

    def _expense_server_objects(self, *, include_inactive=False):
        if include_inactive:
            conn = get_db_connection()
            try:
                catalog = [dict(row) for row in conn.execute("""
                    SELECT server_id AS id,sync_id,name,markning,company,is_active,service_type
                    FROM objects WHERE server_id IS NOT NULL ORDER BY company,name,id
                """)]
            finally:
                conn.close()
            by_id = {int(item["id"]): item for item in catalog}
            for item in getattr(self, "_expense_objects", []):
                by_id.setdefault(int(item["id"]), item)
            return list(by_id.values()), getattr(self, "_expense_online", False)
        cache_name = "_expense_objects_all" if include_inactive else "_expense_objects"
        if getattr(self, "_async_expense_reads", False):
            if not hasattr(self, cache_name):
                conn = get_db_connection()
                try:
                    objects = [dict(row) for row in conn.execute("""
                        SELECT server_id AS id,sync_id,name,markning,company,is_active FROM objects
                        WHERE server_id IS NOT NULL
                        ORDER BY company,name,id
                    """)]
                finally:
                    conn.close()
                if not include_inactive:
                    objects = [item for item in objects if item.get("is_active", 1)]
                setattr(self, cache_name, objects)
            return list(getattr(self, cache_name, [])), self._expense_online
        try:
            params = {"include_inactive": "1"} if include_inactive else None
            result = request_expense_api("GET", "/api/expense-objects", params=params)
            objects = result.get("objects", [])
            setattr(self, cache_name, objects)
            return objects, True
        except Exception as error:
            cached = getattr(self, cache_name, None)
            if cached is None:
                conn = get_db_connection()
                try:
                    cached = [dict(row) for row in conn.execute("""
                        SELECT server_id AS id, sync_id, name, markning, company,
                               is_active FROM objects
                        WHERE server_id IS NOT NULL
                        ORDER BY company, name, id
                    """).fetchall()]
                finally:
                    conn.close()
                if not include_inactive:
                    cached = [item for item in cached if item.get("is_active", 1)]
                setattr(self, cache_name, cached)
            message = f"Сервер недоступен; используется кэш объектов. Расходы останутся в очереди. {error}"
            status_label = getattr(self, "exp_api_status_lbl", None)
            if status_label is not None:
                status_label.setText(message)
            else:
                logging.getLogger(__name__).warning(message)
            return cached, False

    def _expense_assignment_objects(self):
        return self._expense_server_objects(include_inactive=True)[0]

    def load_expense_document_filters(self, *_):
        objects, online = self._expense_server_objects()
        object_expense_objects = list(objects)
        known_ids = {int(item["id"]) for item in objects}
        conn = get_db_connection()
        try:
            object_expense_objects.extend(
                dict(row) for row in conn.execute("""
                    SELECT server_id AS id, sync_id, name, markning, company, is_active
                    FROM objects WHERE server_id IS NOT NULL
                    ORDER BY company, name, id
                """) if int(row["id"]) not in known_ids
            )
        finally:
            conn.close()
        self._object_expense_object_rows = {
            int(item["id"]): dict(item) for item in object_expense_objects
        }
        for combo, include_all in (
            (getattr(self, "exp_filter_object", None), True),
            (getattr(self, "object_expenses_object", None), False),
        ):
            if combo is None:
                continue
            selected_id = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            if include_all:
                combo.addItem("Все объекты", None)
                combo.addItem("Без назначения", "unassigned")
            else:
                combo.addItem("Выберите объект", None)
            combo.addItem("Общие расходы фирмы", "company")
            combo_objects = object_expense_objects if combo is getattr(self, "object_expenses_object", None) else objects
            for item in combo_objects:
                combo.addItem(
                    f"{item['name']} ({item.get('markning') or 'без кода'}) · {item.get('company') or ''}"
                    + (" · архив" if not item.get("is_active", 1) else ""),
                    int(item["id"]),
                )
            index = combo.findData(selected_id)
            if index >= 0:
                combo.setCurrentIndex(index)
            elif not include_all and combo.count() > 1:
                combo.setCurrentIndex(1)
            combo.blockSignals(False)
        if online:
            self.exp_api_status_lbl.setText("Общий реестр доступен.")

    def _expense_document_snapshot(self, date_from=None, date_to=None, fresh=False, *, server_snapshot=None,
                                   scoped_report=False):
        params = {}
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to
        online = True
        if server_snapshot is not None:
            documents, online = list(server_snapshot[0]), bool(server_snapshot[1])
        elif getattr(self, "_async_expense_reads", False) and not fresh:
            key = (date_from, date_to)
            documents = list(self._expense_read_cache.get(key, []))
            online = self._expense_online
            self._schedule_expense_read(key)
        else:
            try:
                result = request_expense_api("GET", "/api/expense-documents", params=params)
                documents = list(result.get("documents", []))
            except Exception as error:
                documents = []
                online = False
                self.exp_api_status_lbl.setText(
                    f"Нет связи с общим реестром; показана локальная очередь. {error}"
                )

        conn = get_db_connection()
        try:
            queued = conn.execute("""
                  SELECT client_id, operation, server_document_id, server_version, revision,
                       payload_json, attachment_paths_json, state, last_error
                FROM expense_document_outbox
                WHERE state IN ('pending', 'conflict')
                ORDER BY updated_at DESC
            """).fetchall()
        finally:
            conn.close()
        object_names = {int(item["id"]): str(item["name"]) for item in getattr(self, "_expense_objects", [])}
        if scoped_report and queued:
            # A queued edit can move a document between objects. Reconcile against
            # its original server row as well, including conflicts and deletes.
            documents = fetch_all_expense_documents(date_from, date_to)
        pending_by_client = {}
        deleted_clients = set()
        for row in queued:
            if row["operation"] == "delete":
                deleted_clients.add(row["client_id"])
                continue
            payload = json.loads(row["payload_json"])
            allocations = []
            for allocation in payload.get("allocations", []):
                object_id = allocation.get("object_id")
                allocations.append({
                    **allocation,
                    "object_id": int(object_id) if object_id is not None else None,
                    "object_name": object_names.get(int(object_id)) if object_id is not None else
                        ("Общие расходы фирмы" if allocation.get("destination", "company") == "company" else "Не выбрано"),
                    "company_expense": object_id is None and allocation.get("destination", "company") == "company",
                })
            gross = parse_decimal(payload.get("gross_amount"))
            vat = parse_decimal(payload.get("vat_amount"))
            allocated_gross = sum(
                (parse_decimal(item.get("gross_amount")) or Decimal(0) for item in allocations), Decimal(0)
            ) if all(item.get("gross_amount") is not None for item in allocations) else None
            net_basis = payload.get("allocation_basis") == "net"
            net = parse_decimal(payload.get("net_amount")) if net_basis else (gross - vat if gross is not None and vat is not None else None)
            allocated_net_values = [parse_decimal(item.get("net_amount")) for item in allocations]
            allocated_net = sum(allocated_net_values, Decimal(0)) if all(value is not None for value in allocated_net_values) else None
            allocated_vat_values = [parse_decimal(item.get("vat_amount")) for item in allocations]
            allocated_vat = (
                sum(allocated_vat_values, Decimal(0))
                if vat is not None and all(value is not None for value in allocated_vat_values)
                else None
            )
            pending_by_client[row["client_id"]] = {
                **payload,
                "id": row["server_document_id"] or f"pending:{row['client_id']}",
                "client_id": row["client_id"],
                "server_document_id": row["server_document_id"],
                "server_version": row["server_version"],
                "allocations": allocations,
                "net_amount": decimal_text(net),
                "allocated_net": decimal_text(allocated_net),
                "unallocated_net": decimal_text(net - allocated_net) if net is not None and allocated_net is not None else None,
                "allocated_gross": decimal_text(allocated_gross),
                "unallocated_gross": decimal_text(gross - allocated_gross) if gross is not None and allocated_gross is not None else None,
                "allocated_vat": decimal_text(allocated_vat),
                "unallocated_vat": decimal_text(vat - allocated_vat) if vat is not None and allocated_vat is not None else None,
                "fully_allocated": (net is not None and net == allocated_net) if net_basis else gross is not None and gross == allocated_gross,
                "sync_state": row["state"],
                "sync_error": row["last_error"],
                "local_attachment_paths": json.loads(row["attachment_paths_json"] or "[]"),
                "attachments": [],
            }

        merged = [doc for doc in documents if doc.get("client_id") not in deleted_clients]
        positions = {doc.get("client_id"): index for index, doc in enumerate(merged)}
        by_server_id = {doc.get("id"): index for index, doc in enumerate(merged) if isinstance(doc.get("id"), int)}

        def identity(doc):
            parts = tuple(str(doc.get(key) or "").strip().casefold() for key in (
                "supplier_name", "invoice_number", "document_date", "currency_code", "gross_amount"))
            return parts if all(parts[:3]) and parts[4] else None

        by_identity = {identity(doc): index for index, doc in enumerate(merged) if identity(doc)}
        for client_id, pending in pending_by_client.items():
            # Одна фактура не должна считаться дважды из очереди и серверного реестра.
            if client_id not in positions:
                match = by_server_id.get(pending.get("server_document_id"))
                if match is None and identity(pending):
                    match = by_identity.get(identity(pending))
                if match is not None:
                    positions[client_id] = match
            if client_id in positions:
                remote_document = merged[positions[client_id]]
                if pending.get("sync_state") == "conflict":
                    remote_document["sync_state"] = "conflict"
                    remote_document["sync_error"] = pending.get("sync_error")
                    remote_document["local_conflict_payload"] = pending
                    remote_document["local_attachment_paths"] = pending.get("local_attachment_paths", [])
                    remote_document["server_document_id"] = int(remote_document["id"])
                    remote_document["server_version"] = int(remote_document.get("sync_version") or 1)
                else:
                    pending["server_document_id"] = pending.get("server_document_id") or int(remote_document["id"])
                    pending["server_version"] = pending.get("server_version") or remote_document.get("sync_version")
                    merged[positions[client_id]] = pending
            else:
                merged.append(pending)
        if date_from or date_to:
            # Очередь фильтруется тем же правилом, что и сервер (недатированные видны),
            # чтобы документ не исчезал после завершения синхронизации.
            merged = [
                doc for doc in merged
                if not str(doc.get("document_date") or "")
                or (not date_from or str(doc["document_date"]) >= date_from)
                and (not date_to or str(doc["document_date"]) <= date_to)
            ]
        if server_snapshot is not None:
            return merged, online
        if getattr(self, "_async_expense_reads", False):
            if self._expense_read_busy:
                self.exp_api_status_lbl.setText(f"Показаны доступные данные; обновление в фоне. В очереди: {len(queued)}.")
            elif getattr(self, "_expense_read_error", ""):
                self.exp_api_status_lbl.setText(f"Показаны сохранённые данные и очередь; обновление недоступно: {self._expense_read_error}")
            else:
                self.exp_api_status_lbl.setText(f"Общий реестр обновлён. В очереди: {len(queued)}.")
        elif online:
            self.exp_api_status_lbl.setText(
                f"Общий реестр доступен. В очереди: {len(queued)}."
            )
        return merged, online

    def _local_incoming_expense_documents(self, date_from=None, date_to=None, *, readonly=False):
        self._incoming_expense_documents_outside_period = 0
        if not readonly:
            self._expense_mail_groups = {}
        from incoming_documents import IncomingStore, enabled as incoming_enabled
        if not incoming_enabled():
            if readonly:
                raise ValueError("Входящие документы отключены; проверить локальные черновики не удалось.")
            return []
        root = self._incoming_documents_root()
        if not readonly and not (root / "review.sqlite3").is_file():
            return []
        store = None
        try:
            store = IncomingStore.open_readonly(root, self) if readonly else IncomingStore(root, self)
            if not readonly:
                from expense_mail_groups import mail_groups
                self._expense_mail_groups = mail_groups(store)
            object_names = {
                int(item["id"]): str(item["name"])
                for item in getattr(self, "_expense_objects", [])
            }
            documents = []
            for record in store.documents():
                document_id = int(record["id"])
                revision, payload = store.latest(document_id)
                document_date = payload.get("document_date")
                if document_date and (
                        (date_from and document_date < date_from)
                        or (date_to and document_date > date_to)):
                    self._incoming_expense_documents_outside_period += 1
                    continue
                action = store.action(document_id)[1]
                card = store.card(document_id)
                if not card and not revision and payload.get("currency_code") in (None, "", "UNKNOWN"):
                    evidence = store.currency_evidence(document_id, revision, payload)
                    if evidence:
                        payload = {**payload, "currency_code": evidence.get("currency_code")}
                        suggestion = review_currency(evidence, cached_invoices(self))
                        if suggestion:
                            payload["currency_note"] = suggestion[1]
                parts = []
                for part in store.allocations(payload):
                    object_id = part.get("object_id")
                    destination = part.get("destination") or (
                        "object" if object_id is not None else "unselected")
                    if object_id is not None:
                        try:
                            object_id = int(object_id)
                        except (TypeError, ValueError):
                            object_id = None
                    parts.append({
                        **part,
                        "destination": destination,
                        "object_id": object_id,
                        "object_name": (
                            "Общие расходы фирмы" if destination == "company" else
                            object_names.get(object_id, "Объект не найден")
                            if destination == "object" else "Назначение не выбрано"),
                        "company_expense": destination == "company",
                    })
                gross = parse_decimal(payload.get("gross_amount"))
                allocated_parts = [parse_decimal(part.get("gross_amount")) for part in parts]
                allocated = (sum(allocated_parts, Decimal(0))
                             if parts and all(value is not None for value in allocated_parts) else None)
                remaining = (gross if not parts else gross - allocated
                             if gross is not None and allocated is not None else None)
                original_row = store.conn.execute(
                    "SELECT filename FROM originals WHERE sha256=?", (record["sha256"],)
                ).fetchone()
                original_path = (
                    store.root / "originals" / original_row["filename"] if original_row else None)
                documents.append({
                    **payload,
                    "id": f"incoming:{document_id}",
                    "document_type": store.base(document_id).get("document_type"),
                    "client_id": card["client_id"] if card else f"incoming:{document_id}",
                    "incoming_document_id": document_id,
                    "incoming_revision": revision,
                    "incoming_action": action,
                    "exclusion_reason": store.exclusion_reason(document_id),
                    "incoming_local": True,
                    "document_date": document_date,
                    "allocations": parts,
                    "net_amount": payload.get("net_amount"),
                    "gross_amount": payload.get("gross_amount"),
                    "vat_amount": payload.get("vat_amount"),
                    "unallocated_gross": decimal_text(remaining),
                    "verification_status": (
                        "requires_review" if card or action not in ("ignore", "later") else
                        "ignored" if action == "ignore" else "later"),
                    "sync_state": "unverified" if card else None,
                    "sync_error": (
                        "Сохранение в общем реестре ещё не подтверждено."
                        if card else None),
                    "local_attachment_paths": (
                        [str(original_path)] if original_path is not None and original_path.is_file() else []),
                    "source_filename": original_row["filename"] if original_row else None,
                    "original_sha256": record["sha256"],
                    "attachments": [],
                    "has_original": original_row is not None,
                })
            return documents
        except (OSError, sqlite3.Error, ValueError) as error:
            self._incoming_expense_documents_outside_period = 0
            logging.exception("Не удалось прочитать локальные входящие документы")
            if readonly:
                raise
            self.exp_api_status_lbl.setText(
                f"Локальные входящие документы не загружены; проверьте профиль и базу. {error}")
            return []
        finally:
            if store is not None:
                store.close()

    def _expense_register_snapshot(self, date_from=None, date_to=None, fresh=False):
        documents, online = self._expense_document_snapshot(date_from, date_to, fresh)
        incoming = self._local_incoming_expense_documents(date_from, date_to)
        return SmartReportApp._merge_incoming_expense_documents(documents, incoming), online

    @staticmethod
    def _merge_incoming_expense_documents(documents, incoming_documents):
        positions = {
            document.get("client_id"): index
            for index, document in enumerate(documents) if document.get("client_id")
        }
        sha_positions = {}
        for index, document in enumerate(documents):
            for attachment in document.get("attachments") or []:
                sha256 = attachment.get("sha256")
                if sha256:
                    sha_positions.setdefault(sha256, index)
        for incoming in incoming_documents:
            client_id = incoming.get("client_id")
            index = positions.get(client_id)
            if index is None:
                # Тот же оригинал уже в общем реестре: одна строка и один подсчёт,
                # даже если входящий документ ещё не связан карточкой.
                index = sha_positions.get(incoming.get("original_sha256"))
            if index is not None:
                document = documents[index]
                document["incoming_document_id"] = incoming["incoming_document_id"]
                document["incoming_action"] = incoming["incoming_action"]
                document["incoming_local"] = True
                continue
            documents.append(incoming)
        return documents

    @staticmethod
    def _expense_register_status_key(document):
        action = document.get("incoming_action")
        if action == "ignore" or document.get("verification_status") in ("ignored", "not_to_account"):
            return "ignored"
        if document.get("sync_error") or document.get("sync_state") in (
                "pending", "conflict", "unverified"):
            return "transfer"
        if action == "later" or document.get("verification_status") == "later":
            return "later"
        if document.get("verification_status") == "confirmed":
            return "accounted"
        return "requires_review"

    @classmethod
    def _expense_register_status_label(cls, document):
        key = cls._expense_register_status_key(document)
        if key == "transfer":
            if document.get("sync_state") == "conflict":
                return "Ошибка передачи: конфликт синхронизации"
            if document.get("sync_error"):
                return "Ошибка передачи: " + str(document["sync_error"])
            if document.get("sync_state") == "unverified":
                return "Передача не подтверждена сервером"
            return "Ожидает подтверждения сервера"
        return {
            "requires_review": "Требует проверки",
            "later": "Отложен",
            "accounted": "Учтён",
            "ignored": "Не учитывать",
        }[key]

    @staticmethod
    def _expense_register_row_tone(document):
        status = SmartReportApp._expense_register_status_key(document)
        if status in {"later", "ignored"}:
            return "neutral"
        if status == "accounted":
            return "accounted"
        for allocation in document.get("allocations") or []:
            destination = allocation.get("destination")
            if destination == "company" and allocation.get("object_id") is None:
                return "distributed"
            if destination == "object" and allocation.get("object_id") is not None:
                return "distributed"
        return "unassigned"

    @staticmethod
    def _expense_register_has_transfer_error(document):
        return bool(document.get("sync_error")) or document.get("sync_state") in {
            "conflict", "unverified",
        }

    def _update_expense_register_legend(self, *_):
        if not hasattr(self, "exp_docs_state_legend_lbl"):
            return
        import html
        text_color = desktop_theme.color("#e2e8f0").name()
        labels = (
            ("unassigned", "Назначение не выбрано", EXPENSE_REGISTER_ROW_COLORS["unassigned"]),
            ("distributed", "Распределено · требует проверки", EXPENSE_REGISTER_ROW_COLORS["distributed"]),
            ("accounted", "Учтено", EXPENSE_REGISTER_ROW_COLORS["accounted"]),
            ("neutral", "Отложено / исключено", EXPENSE_REGISTER_ROW_COLORS["neutral"]),
            ("error", "Ошибка передачи", EXPENSE_REGISTER_TRANSFER_ERROR_COLOR),
        )
        entries = []
        for _key, label, dark_color in labels:
            background = desktop_theme.color(dark_color).name()
            entries.append(
                f'<span style="background-color:{background};color:{text_color};'
                f'padding:2px 5px;border-radius:3px">{html.escape(label)}</span>'
            )
        self.exp_docs_state_legend_lbl.setText("Цвета: " + " · ".join(entries))

    @staticmethod
    def _expense_has_assignment(document):
        return any(
            item.get("destination") in {"object", "company"}
            and not (item.get("destination") == "object" and item.get("object_id") is None)
            for item in document.get("allocations") or []
        )

    @staticmethod
    def _expense_document_type(document):
        explicit = document.get("confirmed_type") or document.get("document_type")
        if explicit and explicit not in {"manual", "unclassified"}:
            return explicit
        # Сервер не хранит тип: распознанная фактура с номером, поставщиком и суммой остаётся фактурой.
        if (document.get("invoice_number") and document.get("supplier_name")
                and document.get("gross_amount") is not None
                and not non_invoice_document_type(str(document.get("recognized_text") or ""))):
            return "invoice"
        return explicit or "unclassified"

    @staticmethod
    def _transport_tax_decision(document):
        return (SmartReportApp._expense_document_type(document) == "tax_decision"
                and (document.get("supplier_name") or "").strip().casefold() == "transportstyrelsen")

    @staticmethod
    def _expense_register_is_unallocated(document):
        if SmartReportApp._expense_register_status_key(document) == "ignored":
            return False
        remaining = SmartReportApp._expense_register_unallocated_amount(document)
        if remaining is not None:
            return remaining != 0
        return SmartReportApp._expense_register_status_key(document) != "accounted"

    @staticmethod
    def _expense_register_unallocated_amount(document):
        net_basis = document.get("allocation_basis") == "net"
        total = parse_decimal(document.get("net_amount" if net_basis else "gross_amount"))
        allocations = document.get("allocations") or []
        valid = [
            item for item in allocations
            if item.get("destination") in {"object", "company"}
            and not (item.get("destination") == "object" and item.get("object_id") is None)
        ]
        incomplete = len(valid) != len(allocations)
        if not allocations:
            return total
        if incomplete:
            amounts = [parse_decimal(item.get("net_amount" if net_basis else "gross_amount"))
                       for item in valid]
            if total is None or any(amount is None for amount in amounts):
                return None
            return total - sum(amounts, Decimal(0))
        remaining = parse_decimal(
            document.get("unallocated_net" if net_basis else "unallocated_gross"))
        if remaining is not None:
            return remaining
        amounts = [parse_decimal(item.get("net_amount" if net_basis else "gross_amount"))
                   for item in valid]
        if total is not None and all(amount is not None for amount in amounts):
            return total - sum(amounts, Decimal(0))
        return None

    @staticmethod
    def _expense_money_label(totals):
        return " · ".join(
            f"{currency} {amount:,.2f}"
            for currency, amount in sorted(totals.items())
        ) or "0.00"

    @staticmethod
    def _expense_distribution_label(document):
        allocations = document.get("allocations") or []
        if not allocations:
            return "Не распределено"
        if any(
                item.get("destination") not in {"object", "company"}
                or item.get("destination") == "object" and item.get("object_id") is None
                for item in allocations):
            return "Назначение не выбрано"
        net_basis = document.get("allocation_basis") == "net"
        remaining = SmartReportApp._expense_register_unallocated_amount(document)
        if remaining is None:
            return "Распределение не проверено"
        if remaining != 0:
            return f"Частично; осталось {document['currency_code']} {remaining:,.2f}" + (" без НДС" if net_basis else " с НДС")
        if document.get("sync_state") == "conflict":
            return "Конфликт синхронизации"
        if document.get("sync_state") == "pending":
            return "Ожидает синхронизации"
        return "Распределено"

    def load_expense_documents(self, *_):
        if not hasattr(self, "table_supplier_documents"):
            return
        date_from = self.exp_date_from.text().strip()
        date_to = self.exp_date_to.text().strip()
        if date_from > date_to:
            self.table_supplier_documents.setRowCount(0)
            self.exp_api_status_lbl.setText("Проверьте период: начало позже окончания.")
            if hasattr(self, "exp_metrics"):
                self._update_expense_summary_cards([])
            if hasattr(self, "exp_docs_result_count"):
                self.exp_docs_result_count.setText("0")
                self._update_expense_detail()
            return
        selected_filter = self.exp_filter_object.currentData()
        only_unallocated = self.exp_filter_unallocated.isChecked() or selected_filter == "unassigned"
        status_filter = self.exp_filter_status.currentData()
        search_text = (
            self.exp_search.text().strip().casefold()
            if hasattr(self, "exp_search") else ""
        )
        documents, online = self._expense_register_snapshot(date_from, date_to)
        from expense_mail_groups import mail_progress, refresh_mail_filter
        groups = mail_progress(getattr(self, "_expense_mail_groups", {}), documents,
                               SmartReportApp._expense_register_status_key)
        active_mail = refresh_mail_filter(self.exp_mail_filter, groups) if hasattr(self, "exp_mail_filter") else None
        self._active_mail_group = active_mail
        mail_by_document = {}
        for group in groups:
            if not active_mail or active_mail == group:
                for doc_id in group.ids:
                    mail_by_document.setdefault(doc_id, []).append(group)
        base_filtered = []
        for document in documents:
            if active_mail and document.get("incoming_document_id") not in active_mail.ids:
                continue
            allocations = document.get("allocations") or []
            if selected_filter == "unassigned" and allocations:
                continue
            if selected_filter == "company" and not any(item.get("object_id") is None and item.get("destination", "company") == "company" for item in allocations):
                continue
            if isinstance(selected_filter, int) and not any(item.get("object_id") == selected_filter for item in allocations):
                continue
            if only_unallocated and not self._expense_register_is_unallocated(document):
                continue
            base_filtered.append(document)
        filtered = [
            document for document in base_filtered
            if (status_filter == "all"
                or status_filter == "active" and self._expense_register_status_key(document) != "ignored"
                or self._expense_register_status_key(document) == status_filter)
            and (
                not search_text
                or search_text in " ".join(str(document.get(key) or "")
                                           for key in ("supplier_name", "invoice_number")).casefold()
            )
        ]
        if hasattr(self, "exp_metrics"):
            self._update_expense_summary_cards(base_filtered)

        # Выбор хранится по типизированному устойчивому ключу: числовой ID черновика
        # не может совпасть с серверным ID зарегистрированного расхода.
        selected_identity = getattr(self, "_selected_expense_identity", None)
        pinned_identity = selected_identity is not None
        reveal_pending = getattr(self, "_expense_reveal_identity", None) is not None
        current_row = self.table_supplier_documents.currentRow()
        if selected_identity is None and current_row >= 0 and self.table_supplier_documents.item(current_row, 0):
            old_doc = self.table_supplier_documents.item(current_row, 0).data(Qt.ItemDataRole.UserRole)
            if isinstance(old_doc, dict):
                selected_identity = self._expense_document_identity(old_doc)
                self._selected_expense_identity = selected_identity
                self._selected_expense_document_snapshot = dict(old_doc)
        vertical_scroll = self.table_supplier_documents.verticalScrollBar().value()
        horizontal_scroll = self.table_supplier_documents.horizontalScrollBar().value()
        gross_totals, vat_totals, net_totals, unallocated_totals = {}, {}, {}, {}
        allocation_scope = isinstance(selected_filter, int) or selected_filter == "company"
        incomplete_totals = {"gross_amount": False, "vat_amount": False, "net_amount": False}
        counts = {key: 0 for key in ("requires_review", "later", "accounted", "ignored", "transfer")}
        for document in base_filtered:
            key = self._expense_register_status_key(document)
            counts[key] += 1
        reviews = counts["requires_review"]
        incomplete_unallocated = False
        for document in filtered:
            currency = document.get("currency_code")
            if not currency or currency == "UNKNOWN":
                if self._expense_register_status_key(document) == "accounted":
                    incomplete_totals = dict.fromkeys(incomplete_totals, True)
                if (self._expense_register_status_key(document) != "ignored"
                        and self._expense_register_unallocated_amount(document)):
                    incomplete_unallocated = True
                continue
            if self._expense_register_status_key(document) == "accounted":
                allocations = self._expense_selected_allocations(document, selected_filter)
                for field, totals in (
                    ("gross_amount", gross_totals), ("vat_amount", vat_totals),
                    ("net_amount", net_totals),
                ):
                    amount = (
                        self._expense_allocation_total(allocations, field)
                        if allocation_scope else parse_decimal(document.get(field))
                    )
                    if amount is not None:
                        totals[currency] = totals.get(currency, Decimal(0)) + amount
                    elif allocation_scope:
                        incomplete_totals[field] = True
            remaining = self._expense_register_unallocated_amount(document)
            if remaining is not None and remaining != 0 and self._expense_register_status_key(document) != "ignored":
                unallocated_totals[currency] = unallocated_totals.get(currency, Decimal(0)) + remaining
        total_labels = {
            "gross_amount": gross_totals,
            "vat_amount": vat_totals,
            "net_amount": net_totals,
        }
        for field, totals in total_labels.items():
            label = self._expense_totals_label(totals, incomplete_totals[field])
            if allocation_scope:
                label = "Доля: " + label
            getattr(self, {
                "gross_amount": "exp_docs_gross_lbl",
                "vat_amount": "exp_docs_vat_lbl",
                "net_amount": "exp_docs_net_lbl",
            }[field]).setText(label)
        self.exp_docs_unallocated_lbl.setText(self._expense_totals_label(unallocated_totals, incomplete_unallocated))
        self.exp_docs_review_lbl.setText(str(reviews))
        state_summary = (
            f"Показано {len(filtered)} из {len(base_filtered)} · "
            f"Проверка: {counts['requires_review']} · Отложены: {counts['later']} · "
            f"Учтены: {counts['accounted']} · Исключены: {counts['ignored']} · "
            f"Ошибка / передача: {counts['transfer']}")
        outside_period = getattr(self, "_incoming_expense_documents_outside_period", 0)
        if outside_period:
            state_summary += f" · Входящих вне выбранного периода: {outside_period}"
        self.exp_docs_state_counts_lbl.setText(state_summary)

        table = self.table_supplier_documents
        render_signature = (
            date_from, date_to, selected_filter, only_unallocated, status_filter, search_text,
            active_mail, tuple(groups),
            tuple(
                repr(self._expense_document_identity(document)) for document in documents
            ),
            json.dumps(filtered, ensure_ascii=False, sort_keys=True, default=str),
        )
        if (render_signature == getattr(self, "_expense_register_render_signature", None)
                and (not reveal_pending or self._focus_revealed_expense())):
            self._update_expense_detail()
            if getattr(self, "_expense_selection_message", ""):
                self.exp_api_status_lbl.setText(self._expense_selection_message)
            elif online:
                self.exp_api_status_lbl.setText(
                    "Реестр обновлён. Учтённые суммы включают только подтверждённые сервером документы.")
            return

        selected_document = None
        if selected_identity is not None:
            selected_document = next(
                (document for document in documents
                 if self._expense_document_identity(document) == selected_identity),
                None,
            )
            if selected_document is not None:
                self._selected_expense_document_snapshot = dict(selected_document)
        self._expense_selection_message = ""
        if selected_identity is not None and not any(
                self._expense_document_identity(document) == selected_identity
                for document in filtered):
            previous_document = selected_document or getattr(
                self, "_selected_expense_document_snapshot", None
            )
            hidden_reasons = (
                self._expense_document_hidden_reasons(previous_document)
                if isinstance(previous_document, dict) else []
            )
            if hidden_reasons:
                self._expense_selection_message = (
                    "Ранее выбранный документ скрыт текущими фильтрами: "
                    + "; ".join(hidden_reasons) + "."
                )
            else:
                self._selected_expense_document_snapshot = None
                self._expense_selection_message = (
                    "Ранее выбранный документ больше не найден в актуальном реестре. "
                    "Карточка очищена; другой документ не выбран."
                )

        sorting_enabled = table.isSortingEnabled()
        sort_column = table.horizontalHeader().sortIndicatorSection()
        sort_order = table.horizontalHeader().sortIndicatorOrder()
        table.setHorizontalHeaderLabels([
            "ID", "Дата", "Поставщик / документ", "№ документа", "Назначение",
            "Доля с НДС" if allocation_scope else "Сумма фактуры с НДС",
            "Без НДС", "НДС доли" if allocation_scope else "НДС", "Состояние",
        ])
        blocker = QSignalBlocker(table)
        table.setSortingEnabled(False)
        table.setCurrentCell(-1, -1)
        table.setRowCount(len(filtered))
        restored_row = -1
        for row_index, document in enumerate(filtered):
            allocations = document.get("allocations") or []
            selected_allocations = (
                self._expense_selected_allocations(document, selected_filter)
                if allocation_scope else allocations
            )
            object_names = sorted({
                item.get("object_name") or (
                    "Общие расходы фирмы" if item.get("destination") == "company"
                    else "Назначение не выбрано")
                for item in selected_allocations
            })
            object_label = ", ".join(object_names) if object_names else "Назначение не выбрано"
            currency = currency_label(document.get("currency_code"))
            row_amounts = {
                field: (
                    self._expense_allocation_total(selected_allocations, field)
                    if allocation_scope else parse_decimal(document.get(field))
                )
                for field in ("gross_amount", "net_amount", "vat_amount")
            }
            row_amount_labels = {
                field: (
                    f"{amount:,.2f} {currency}" if amount is not None else "Неизвестно"
                )
                for field, amount in row_amounts.items()
            }
            transport_decision = not allocation_scope and SmartReportApp._transport_tax_decision(document)
            if transport_decision:
                for field in ("net_amount", "vat_amount"):
                    if row_amounts[field] is None:
                        row_amount_labels[field] = "НДС не применяется"
            allocation_rounding = (
                row_amounts["gross_amount"] - row_amounts["net_amount"] - row_amounts["vat_amount"]
                if all(row_amounts[field] is not None
                       for field in ("gross_amount", "net_amount", "vat_amount"))
                else None
            )
            allocation_rounding_label = (
                f"{allocation_rounding:,.2f} {currency}"
                if allocation_rounding is not None else "Неизвестно"
            )
            document_rounding = parse_decimal(document.get("rounding_amount"))
            document_rounding_label = (
                f"{document_rounding:,.2f} {currency}"
                if document_rounding is not None else "Не указано"
            )
            vat_text = (
                row_amount_labels["vat_amount"]
                if row_amounts["vat_amount"] is not None or transport_decision
                else "Неизвестно" if allocation_scope
                else "Не указан / не распознан"
            )
            status = self._expense_register_status_label(document)
            distribution = self._expense_distribution_label(document)
            if distribution:
                status += f" · {distribution}"
            processing = document.get("processing") or {}
            if processing:
                status += f"; обработка: {processing.get('state')}"
                if processing.get("errors"):
                    status += "; " + "; ".join(processing["errors"])
            row_color = EXPENSE_REGISTER_ROW_COLORS[
                self._expense_register_row_tone(document)]
            short_status = {
                "requires_review": "Требует проверки",
                "later": "Отложен",
                "accounted": "Учтён",
                "ignored": "Не учитывать",
                "transfer": "Ошибка передачи",
            }[self._expense_register_status_key(document)]
            if (self._expense_register_status_key(document) == "requires_review"
                    and SmartReportApp._expense_has_assignment(document)):
                short_status = "Назначено · ждёт проверки"
            if (self._expense_register_status_key(document) == "transfer"
                    and document.get("sync_state") in {"pending", "unverified"}):
                short_status = "Повторить передачу"
            if self._expense_register_status_key(document) == "ignored":
                reason = document.get("exclusion_reason") or "Не фактура"
                short_status = f"Исключён — {reason}"
            related = mail_by_document.get(document.get("incoming_document_id"))
            if related:
                group = related[0]
                short_status += f"\nПисьмо · {group.done} из {len(group.ids)}"
                if len(related) > 1:
                    short_status += f" (+{len(related) - 1})"
            document_type = SmartReportApp._expense_document_type(document)
            type_labels = {
                "invoice": "Фактура", "receipt": "Чек", "tax_decision": "Решение",
                "order_confirmation": "Подтверждение заказа", "credit_note": "Кредитная фактура",
                "proforma": "Проформа", "unclassified": "Тип не установлен",
            }
            type_label = type_labels.get(document_type, document_type or "Тип не установлен")
            values = (
                str(document.get("id") or document.get("client_id")),
                document.get("document_date") or "Не указана",
                (document.get("supplier_name") or "Не указан")
                + "\n" + str(type_label)
                + "\n№ " + str(document.get("invoice_number") or "не указан"),
                document.get("invoice_number") or "Не указан",
                object_label,
                row_amount_labels["gross_amount"],
                row_amount_labels["net_amount"],
                vat_text,
                short_status,
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                desktop_theme.item_color(item, row_color)
                if column == 8 and self._expense_register_has_transfer_error(document):
                    desktop_theme.item_color(item, EXPENSE_REGISTER_TRANSFER_ERROR_COLOR)
                if column == 1 and not document.get("document_date"):
                    item.setToolTip("Дата в документе не указана или не распознана.")
                elif column == 2 and not document.get("supplier_name"):
                    item.setToolTip("Поставщик не указан или не распознан.")
                elif column == 2:
                    item.setToolTip(
                        f"{document['supplier_name']} · "
                        f"№ {document.get('invoice_number') or 'не указан'}"
                    )
                elif column == 3 and not document.get("invoice_number"):
                    item.setToolTip("Номер документа отсутствует или не распознан.")
                elif column == 5:
                    if allocation_scope:
                        item.setToolTip(
                            f"Доля выбранного назначения с НДС: "
                            f"{row_amount_labels['gross_amount']}\n"
                            f"Без НДС: {row_amount_labels['net_amount']}\n"
                            f"НДС доли: {row_amount_labels['vat_amount']}\n"
                            f"Округление доли отдельно: {allocation_rounding_label}\n"
                            f"Полная сумма фактуры с НДС: "
                            f"{document.get('gross_amount') or 'неизвестно'} {currency}\n"
                            f"Округление фактуры отдельно: {document_rounding_label}"
                        )
                    else:
                        item.setToolTip(
                            f"Полная сумма фактуры с НДС: "
                            f"{row_amount_labels['gross_amount']}\n"
                            f"Фактура без НДС: "
                            f"{row_amount_labels['net_amount']}\n"
                            f"НДС фактуры: {vat_text}\n"
                            f"Округление фактуры отдельно: {document_rounding_label}"
                        )
                elif column in (6, 7) and transport_decision and row_amounts[
                        "net_amount" if column == 6 else "vat_amount"] is None:
                    item.setToolTip("Сумма к оплате указана в решении Transportstyrelsen.")
                elif column == 6 and row_amounts["net_amount"] is None:
                    item.setToolTip(
                        "Доля без НДС не сохранена или не распознана."
                        if allocation_scope else "Сумма фактуры без НДС не определена."
                    )
                elif column == 7 and row_amounts["vat_amount"] is None:
                    item.setToolTip("НДС не указан или не распознан. Он не вычислялся автоматически.")
                elif column == 8:
                    item.setToolTip(
                        f"{status}\nПричина исключения: {document.get('exclusion_reason') or 'Не фактура'}"
                        if self._expense_register_status_key(document) == "ignored" else status
                    )
                if column in (5, 6, 8) and document.get("currency_note"):
                    item.setToolTip((item.toolTip() + "\n" + document["currency_note"]).strip())
                if column == 8 and related:
                    item.setToolTip(item.toolTip() + "\n" + "\n".join(g.description for g in related))
                table.setItem(row_index, column, item)
            table.item(row_index, 0).setData(Qt.ItemDataRole.UserRole, document)
            if (selected_identity is not None
                    and self._expense_document_identity(document) == selected_identity):
                restored_row = row_index
        desktop_theme.refresh_table_item_colors(table)
        if sorting_enabled:
            table.setSortingEnabled(True)
            if sort_column >= 0:
                table.sortItems(sort_column, sort_order)
            if restored_row >= 0 and sort_column >= 0:
                selected_identity = self._expense_document_identity(filtered[restored_row])
                restored_row = next(
                    (row for row in range(table.rowCount())
                     if self._expense_document_identity(
                         table.item(row, 0).data(Qt.ItemDataRole.UserRole) or {}
                     ) == selected_identity),
                    -1,
                )
        if restored_row >= 0:
            table.setCurrentCell(restored_row, 1)
        elif filtered and not pinned_identity:
            table.setCurrentCell(0, 1)
            selected = table.item(0, 0).data(Qt.ItemDataRole.UserRole)
            if isinstance(selected, dict):
                self._selected_expense_identity = self._expense_document_identity(selected)
                self._selected_expense_document_snapshot = dict(selected)
        table.verticalScrollBar().setValue(vertical_scroll)
        table.horizontalScrollBar().setValue(horizontal_scroll)
        del blocker
        if reveal_pending:
            self._focus_revealed_expense()
        self._expense_register_render_signature = render_signature
        if hasattr(self, "exp_docs_result_count"):
            self.exp_docs_result_count.setText(f"{len(filtered)} из {len(documents)}")
        if hasattr(self, "exp_detail_scroll"):
            self._update_expense_detail()

        if not filtered:
            if not documents:
                if outside_period:
                    message = (
                        f"За выбранный период документов нет; {outside_period} входящих вне периода. "
                        "Измените период, чтобы показать их.")
                    if not online:
                        message += " Общий реестр недоступен; проверьте подключение."
                else:
                    message = ("За выбранный период документов нет." if online else
                               "Общий реестр недоступен. Проверьте подключение; "
                               "локальные входящие показаны, если сохранены.")
            elif not base_filtered:
                message = "Документы за период есть, но их скрывают фильтр объекта или «Только нераспределённые»."
            else:
                message = (f"Документы за период есть, но их скрывает фильтр состояния "
                           f"«{self.exp_filter_status.currentText()}».")
            self.exp_api_status_lbl.setText(message)
        elif restored_row < 0 and selected_identity is not None:
            self.exp_api_status_lbl.setText(
                f"Показано {len(filtered)} документов. Ранее выбранная запись скрыта текущим фильтром.")
        elif getattr(self, "_expense_selection_message", ""):
            self.exp_api_status_lbl.setText(self._expense_selection_message)
        elif online:
            self.exp_api_status_lbl.setText(
                f"Реестр обновлён. Учтённые суммы включают только подтверждённые сервером документы.")

    @staticmethod
    def _object_expense_recovery_key(document, object_id):
        version = document.get("sync_version") or document.get("server_version") or 0
        return expense_document_key(document), str(version), int(object_id)

    def _schedule_object_expense_original_recovery(
        self, object_id, date_from, date_to, documents, target_object,
    ):
        confirmed, _excluded = collect_object_expenses(
            documents, object_id, date_from, date_to,
        )
        needed = []
        for document in confirmed:
            if not any(parse_decimal(part.get("net_amount")) is None
                       for part in document.get("object_allocations") or []):
                continue
            key = self._object_expense_recovery_key(document, object_id)
            if (key in self._object_expense_recovery_cache
                    or key in self._object_expense_recovery_inflight):
                continue
            needed.append((key, document))
        if not needed:
            return
        target_object = dict(target_object or {})
        try:
            target_object_id = int(target_object.get("id"))
        except (TypeError, ValueError):
            target_object_id = None
        if (target_object_id != int(object_id)
                or not str(target_object.get("markning") or "").strip()):
            error = (
                "В справочнике отсутствует маркировка выбранного объекта; "
                "сопоставить заказ оригинала с долей нельзя."
            )
            for key, _document in needed:
                self._object_expense_recovery_cache[key] = {
                    "allocations": {}, "status": "object_metadata_unavailable",
                    "error": error, "verified_count": 0,
                }
            return

        request_id = self._object_expense_recovery_request_id + 1
        self._object_expense_recovery_request_id = request_id
        keys = [key for key, _document in needed]
        self._object_expense_recovery_inflight.update(keys)
        self._object_expense_recovery_requests[request_id] = {
            "keys": keys, "object_id": int(object_id),
            "date_from": date_from, "date_to": date_to,
        }
        source_documents = [dict(document) for _key, document in needed]

        def recover():
            expenses, _excluded = collect_object_expenses(
                documents, object_id, date_from, date_to,
            )
            target_keys = {key for key, _document in needed}
            expenses = [
                document for document in expenses
                if self._object_expense_recovery_key(document, object_id) in target_keys
            ]
            with tempfile.TemporaryDirectory(prefix="smartreport-overview-tax-") as directory:
                source_paths, source_errors = self._download_object_report_originals(
                    source_documents, directory, lambda _message: None,
                )
                data = {"object": target_object, "expenses": expenses}
                _recover_report_share_tax(data, source_paths, source_errors)

            results = {}
            for document in expenses:
                key = self._object_expense_recovery_key(document, object_id)
                recovered = {}
                for allocation, source_index in zip(
                    document.get("object_allocations") or [],
                    document.get("object_allocation_indexes") or [],
                ):
                    if allocation.get("net_recovered_from_original"):
                        recovered[int(source_index)] = {
                            field: allocation.get(field)
                            for field in (
                                "net_amount", "vat_amount", "rounding_amount",
                                "net_recovered_from_original",
                            )
                        }
                results[key] = {
                    "allocations": recovered,
                    "status": document.get("net_recovery_status"),
                    "error": document.get("net_recovery_error"),
                    "verified_count": len(recovered),
                }
            return {
                "object_id": int(object_id), "date_from": date_from,
                "date_to": date_to, "results": results,
            }

        task = ObjectOverviewTask(request_id, recover)
        task.signals.completed.connect(self._on_object_expense_original_recovery_completed)
        self._object_expense_recovery_tasks[request_id] = task
        QThreadPool.globalInstance().start(task)

    def _on_object_expense_original_recovery_completed(self, request_id, result, error):
        request = self._object_expense_recovery_requests.pop(request_id, None)
        self._object_expense_recovery_tasks.pop(request_id, None)
        if request is None:
            return
        self._object_expense_recovery_inflight.difference_update(request["keys"])
        if error:
            logging.error("Could not verify object expense originals: %s", error)
            for key in request["keys"]:
                self._object_expense_recovery_cache[key] = {
                    "allocations": {}, "status": "original_unavailable",
                    "error": error, "verified_count": 0,
                }
        else:
            self._object_expense_recovery_cache.update(result.get("results") or {})

        current_object = self.object_expenses_object.currentData()
        current_object_id = (
            None if current_object in (None, "company") else int(current_object)
        )
        current_from = (
            self.object_expenses_date_from.text().strip()
            if self.object_expenses_period_enabled.isChecked() else None
        )
        current_to = (
            self.object_expenses_date_to.text().strip()
            if self.object_expenses_period_enabled.isChecked() else None
        )
        if (current_object_id == request["object_id"]
                and current_from == request["date_from"]
                and current_to == request["date_to"]):
            self.load_object_expense_overview()
            if error:
                self.object_expenses_selected_label.setText(
                    self.object_expenses_selected_label.text()
                    + f" Проверка оригинала завершилась ошибкой: {error}"
                )

        if (getattr(self, "tabs", None) and self.tabs.currentIndex() == 5
                and all(hasattr(self, name) for name in (
                    "table_objects", "object_all_period", "object_date_from", "object_date_to",
                ))):
            selected_row = (
                self.table_objects.currentRow()
                if self.table_objects.selectionModel().hasSelection() else -1
            )
            identity = self.table_objects.item(selected_row, 0) if selected_row >= 0 else None
            current_object_id = (
                identity.data(Qt.ItemDataRole.UserRole + 3) if identity is not None else None
            )
            current_from = (
                None if self.object_all_period.isChecked()
                else self.object_date_from.text().strip()
            )
            current_to = (
                None if self.object_all_period.isChecked()
                else self.object_date_to.text().strip()
            )
            if (current_object_id == request["object_id"]
                    and current_from == request["date_from"]
                    and current_to == request["date_to"]):
                self.load_object_overview()

    def retry_object_expense_original_recovery(self, *_):
        selected = self.object_expenses_object.currentData()
        if selected in (None, "company"):
            return
        object_id = int(selected)
        stale = [
            key for key in self._object_expense_recovery_cache
            if key[2] == object_id
        ]
        for key in stale:
            self._object_expense_recovery_cache.pop(key, None)
        self.load_object_expense_overview()

    def load_object_expense_overview(self, *_):
        if not hasattr(self, "object_expenses_table"):
            return
        object_id = self.object_expenses_object.currentData()
        if object_id is None:
            self.object_expenses_table.setRowCount(0)
            return
        date_from = self.object_expenses_date_from.text().strip() if self.object_expenses_period_enabled.isChecked() else None
        date_to = self.object_expenses_date_to.text().strip() if self.object_expenses_period_enabled.isChecked() else None
        if date_from and date_to and date_from > date_to:
            self.object_expenses_table.setRowCount(0)
            self.object_expenses_selected_label.setText("Проверьте период: начало позже окончания.")
            return
        documents, _online = self._expense_document_snapshot(date_from, date_to)
        is_company = object_id == "company"
        selected_id = None if is_company else int(object_id)
        if selected_id is not None:
            target_object = getattr(self, "_object_expense_object_rows", {}).get(
                selected_id,
            )
            if target_object is None:
                target_object = next(
                    (
                        item for item in getattr(self, "_expense_objects", [])
                        if int(item.get("id", -1)) == selected_id
                    ),
                    None,
                )
            self._schedule_object_expense_original_recovery(
                selected_id, date_from, date_to, documents, target_object,
            )
        rows = []
        totals = {"gross": {}, "vat": {}, "net": {}, "unallocated": {}, "categories": {}}
        unknown = {"gross": False, "vat": False, "net": False}
        recovered_share_count = 0
        pending_recovery_count = 0
        recovery_checked_count = 0
        recovery_error_count = 0
        for document in documents:
            if document.get("supporting_to_document_id"):
                continue
            allocations = []
            recovery_entry = None
            if selected_id is not None:
                recovery_key = self._object_expense_recovery_key(document, selected_id)
                recovery_entry = self._object_expense_recovery_cache.get(recovery_key)
            for allocation_index, source_allocation in enumerate(document.get("allocations") or []):
                matches = (
                    source_allocation.get("object_id") is None
                    and source_allocation.get("destination", "company") == "company"
                    if is_company else source_allocation.get("object_id") == selected_id
                )
                if not matches:
                    continue
                allocation = dict(source_allocation)
                if recovery_entry:
                    allocation.update(
                        recovery_entry.get("allocations", {}).get(allocation_index, {})
                    )
                allocations.append(allocation)
            if not allocations:
                continue
            display_document = dict(document)
            if recovery_entry:
                display_document["net_recovery_status"] = recovery_entry.get("status")
                display_document["net_recovery_error"] = recovery_entry.get("error")
                if recovery_entry.get("status"):
                    recovery_checked_count += 1
                    if recovery_entry.get("status") not in {"recovered", "verified"}:
                        recovery_error_count += 1
            currency = str(document.get("currency_code") or "SEK")
            if document.get("verification_status") == "confirmed":
                for allocation_index, allocation in enumerate(allocations):
                    for field, key in (("gross_amount", "gross"), ("vat_amount", "vat"), ("net_amount", "net")):
                        amount = parse_decimal(allocation.get(field))
                        if amount is not None:
                            totals[key][currency] = totals[key].get(currency, Decimal(0)) + amount
                        else:
                            unknown[key] = True
                    category, _source = confirmed_expense_category(
                        allocation.get("expense_category"),
                        allocation.get("expense_category_source"),
                    )
                    category_totals = totals["categories"].setdefault(
                        category, {
                            "amounts": {}, "unknown_count": 0, "allocation_count": 0,
                            "document_ids": set(),
                        }
                    )
                    category_totals["allocation_count"] += 1
                    category_totals["document_ids"].add(
                        expense_document_key(document) or str(document.get("id"))
                    )
                    net_amount = parse_decimal(allocation.get("net_amount"))
                    if net_amount is None:
                        category_totals["unknown_count"] += 1
                    else:
                        category_totals["amounts"][currency] = (
                            category_totals["amounts"].get(currency, Decimal(0)) + net_amount
                        )
                    if allocation.get("net_recovered_from_original"):
                        recovered_share_count += 1
                    elif net_amount is None and selected_id is not None:
                        recovery_key = self._object_expense_recovery_key(document, selected_id)
                        if recovery_key in self._object_expense_recovery_inflight:
                            pending_recovery_count += 1
            remaining = parse_decimal(document.get("unallocated_gross"))
            if remaining is not None and remaining:
                totals["unallocated"][currency] = totals["unallocated"].get(currency, Decimal(0)) + remaining
            rows.append((display_document, allocations))
        self.object_expenses_total_lbl.setText(
            "Доля с НДС: " + self._expense_totals_label(totals["gross"], unknown["gross"])
        )
        self.object_expenses_vat_lbl.setText(
            "НДС доли: " + self._expense_totals_label(totals["vat"], unknown["vat"])
        )
        net_summary = "Доля без НДС: " + self._expense_totals_label(
            totals["net"], unknown["net"],
        )
        if recovered_share_count:
            net_summary += (
                f"; {recovered_share_count} долей проверено по оригиналу, "
                "сохранённая запись не изменена"
            )
        if pending_recovery_count:
            net_summary += f"; проверка оригиналов выполняется для {pending_recovery_count} долей"
        if recovery_checked_count:
            net_summary += (
                f"; проверка оригиналов завершена для {recovery_checked_count} документов"
            )
            if recovery_error_count:
                net_summary += (
                    f", без восстановления: {recovery_error_count} "
                    "(причина указана в строке документа)"
                )
        self.object_expenses_net_lbl.setText(net_summary)
        for category, label in self.object_expenses_category_labels.items():
            category_total = totals["categories"].get(
                category, {
                    "amounts": {}, "unknown_count": 0, "allocation_count": 0,
                    "document_ids": set(),
                }
            )
            value = self._expense_money_label(category_total["amounts"])
            if category_total["unknown_count"]:
                value += f"; нетто неизвестно у {category_total['unknown_count']} долей"
            has_parts = category_total["allocation_count"] > 0
            label.setVisible(has_parts)
            if has_parts and category == CATEGORY_UNCLASSIFIED and len(totals["categories"]) == 1:
                title = "Расходы без разбивки / Ej kategoriserade kostnader"
            else:
                title = category
            if has_parts:
                document_count = len(category_total["document_ids"])
                count_label = (
                    "документ" if document_count % 10 == 1 and document_count % 100 != 11
                    else "документа" if 2 <= document_count % 10 <= 4
                    and not 12 <= document_count % 100 <= 14
                    else "документов"
                )
                value += f"; {document_count} {count_label}"
            label.setText(f"{title} · без НДС: {value}")
        self.object_expenses_unallocated_lbl.setText(
            "Не распределено в полных документах (отдельно от доли): "
            + self._expense_money_label(totals["unallocated"])
        )
        self.object_expenses_selected_label.setText(
            "Общие расходы фирмы" if is_company else self.object_expenses_object.currentText()
        )
        self.object_expenses_table.setRowCount(len(rows))
        for row_index, (document, allocations) in enumerate(rows):
            currency = str(document.get("currency_code") or "SEK")
            allocated_gross = self._expense_allocation_total(allocations, "gross_amount")
            allocated_net = self._expense_allocation_total(allocations, "net_amount")
            amount_label = f"{allocated_gross:,.2f} {currency}" if allocated_gross is not None else "Неизвестно"
            net_label = f"{allocated_net:,.2f} {currency}" if allocated_net is not None else "Неизвестно"
            allocated_vat = self._expense_allocation_total(allocations, "vat_amount")
            allocation_descriptions = []
            for allocation in allocations:
                category, _source = confirmed_expense_category(
                    allocation.get("expense_category"),
                    allocation.get("expense_category_source"),
                )
                net = parse_decimal(allocation.get("net_amount"))
                net_text = f"{net:,.2f} {currency}" if net is not None else "нетто неизвестно"
                note = str(allocation.get("note") or "").strip()
                if allocation.get("net_recovered_from_original"):
                    note = (note + " · " if note else "") + (
                        "Проверено по оригиналу; сохранённая запись не изменена"
                    )
                allocation_descriptions.append(
                    f"{category}: {net_text}" + (f" — {note}" if note else "")
                )
            for supporting in document.get("supporting_documents") or []:
                allocation_descriptions.append(
                    f"Подтверждение: #{supporting.get('id')} · "
                    f"{supporting.get('supplier_name') or 'поставщик не указан'} · "
                    f"{supporting.get('invoice_number') or 'номер не указан'}"
                )
            if display_document.get("net_recovery_error"):
                allocation_descriptions.append(
                    "Проверка оригинала: "
                    + str(display_document["net_recovery_error"])
                )
            values = (
                str(document.get("id") or document.get("client_id")),
                document.get("document_date") or "—", document.get("supplier_name") or "Не указан",
                document.get("invoice_number") or "Документ расходов",
                amount_label,
                net_label,
                f"{allocated_vat:,.2f} {currency}" if allocated_vat is not None else "Неизвестно",
                "\n".join(allocation_descriptions),
                self._expense_distribution_label(document),
            )
            for column, value in enumerate(values):
                self.object_expenses_table.setItem(row_index, column, QTableWidgetItem(str(value)))
            self.object_expenses_table.item(row_index, 7).setToolTip(
                "Категория применяется к каждой части отдельно; неизвестное нетто в итог не включается."
            )
            rounding = (allocated_gross - allocated_net - allocated_vat
                        if all(value is not None for value in (allocated_gross, allocated_net, allocated_vat)) else None)
            self.object_expenses_table.item(row_index, 4).setToolTip("\n".join(
                f"{label}: {f'{value:,.2f} {currency}' if value is not None else 'Неизвестно'}"
                for label, value in (("Доля без НДС", allocated_net), ("НДС доли", allocated_vat), ("Отдельное округление", rounding))
            ) + "\n" + "\n".join(
                f"{label}: {document.get(field) or 'Неизвестно'} {currency}"
                for label, field in (
                    ("Полная сумма фактуры с НДС", "gross_amount"),
                    ("Фактура без НДС", "net_amount"),
                    ("НДС фактуры", "vat_amount"),
                    ("Округление фактуры отдельно", "rounding_amount"),
                )
            ))
            net_tooltip = (
                "Сохранённая доля без НДС." if allocated_net is not None
                else "Доля без НДС не сохранена или не распознана."
            )
            if any(part.get("net_recovered_from_original") for part in allocations):
                net_tooltip += (
                    "\nПроверено по оригиналу; сохранённая запись не изменена."
                )
            elif document.get("net_recovery_status") == "original_unavailable":
                net_tooltip += "\nОригинал недоступен для проверки."
            elif document.get("net_recovery_status") == "original_not_verified":
                net_tooltip += "\nДанные оригинала не прошли сверку."
            elif document.get("net_recovery_status") == "no_unique_match":
                net_tooltip += "\nНет однозначного совпадения с заказом оригинала."
            elif document.get("net_recovery_status") == "partially_recovered":
                net_tooltip += "\nЧасть долей не подтверждена оригиналом."
            if document.get("net_recovery_error"):
                net_tooltip += "\n" + str(document["net_recovery_error"])
            self.object_expenses_table.item(row_index, 5).setToolTip(net_tooltip)
            self.object_expenses_table.item(row_index, 0).setData(Qt.ItemDataRole.UserRole, document)

    def open_expense_category_review(self, *_, all_objects=False, automatic=False):
        selected_object = self.object_expenses_object.currentData() if not all_objects else None
        if not all_objects and selected_object in (None, "company"):
            QMessageBox.information(
                self, "Категории расходов",
                "Выберите объект, чтобы разобрать категории его долей расходов.",
            )
            return
        object_id = int(selected_object) if not all_objects else None
        date_from = (
            self.object_expenses_date_from.text().strip()
            if not all_objects and self.object_expenses_period_enabled.isChecked() else None
        )
        date_to = (
            self.object_expenses_date_to.text().strip()
            if not all_objects and self.object_expenses_period_enabled.isChecked() else None
        )
        if all_objects:
            try:
                snapshot = fetch_all_expense_documents(None, None)
                documents, _online = self._expense_document_snapshot(None, None, server_snapshot=(snapshot, True))
            except Exception as error:
                QMessageBox.warning(self, "Авторазбор расходов", str(error))
                return
        else:
            documents, _online = self._expense_document_snapshot(date_from, date_to)
        target_ids = sorted({int(part["object_id"]) for document in documents
                             for part in document.get("allocations") or [] if part.get("object_id") is not None}) if all_objects else [object_id]
        confirmed = [(target_id, document) for target_id in target_ids
                     for document in collect_object_expenses(documents, target_id, date_from, date_to)[0]]

        dialog = QDialog(self)
        dialog.setWindowTitle("Авторазбор расходов · все объекты" if all_objects else "Разбор расходов по категориям")
        dialog.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        dialog.setWindowState(dialog.windowState() | Qt.WindowState.WindowMaximized)
        dialog.resize(1160, 650)
        dialog.setMinimumSize(980, 500)
        layout = QVBoxLayout(dialog)
        layout.addWidget(desktop_theme.SectionHeading("expenses", dialog.windowTitle()))
        instruction = QLabel(
            "Программа читает оригиналы по всем объектам и сама подставляет найденные категории. "
            "Нажмите «Сохранить изменения», чтобы подтвердить весь найденный набор. Неоднозначные строки оставлены на проверку."
            if all_objects else
            "Расходы уже распределены по объектам. Здесь выбирается только категория для отчёта: "
            "материалы, подрядчики или другие расходы. При выборе категории строка отмечается автоматически."
        )
        instruction.setWordWrap(True)
        layout.addWidget(instruction)
        table = QTableWidget(0, 8)
        table.setHorizontalHeaderLabels([
            "Подтвердить", "Поставщик / фактура", "Доля без НДС",
            "Содержание", "Предложенная категория", "Основание",
            "Оригинал", "Результат",
        ])
        table.setColumnWidth(0, 88)
        table.setColumnWidth(1, 180)
        table.setColumnWidth(2, 130)
        table.setColumnWidth(3, 210)
        table.setColumnWidth(4, 245)
        table.setColumnWidth(5, 245)
        table.setColumnWidth(6, 90)
        table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Stretch,
        )
        table.horizontalHeader().setSectionResizeMode(
            5, QHeaderView.ResizeMode.Stretch,
        )
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(table, 1)

        review_rows = []
        for row_object_id, document in confirmed:
            server_id = document.get("server_document_id") or document.get("id")
            version = document.get("sync_version")
            if not isinstance(server_id, int) or version is None:
                continue
            allocations = document.get("object_allocations") or []
            allocation_indexes = document.get("object_allocation_indexes") or []
            recovery_key = self._object_expense_recovery_key(document, row_object_id)
            recovery_entry = getattr(self, "_object_expense_recovery_cache", {}).get(recovery_key) or {}
            for allocation, allocation_index in zip(allocations, allocation_indexes):
                share = dict(allocation)
                share.update(
                    recovery_entry.get("allocations", {}).get(int(allocation_index), {})
                )
                current_category, current_source = confirmed_expense_category(
                    share.get("expense_category"),
                    share.get("expense_category_source"),
                )
                if all_objects and current_source == "user":
                    continue
                if current_source == "user":
                    suggested = current_category
                    evidence = str(
                        share.get("expense_category_evidence")
                        or "Категория ранее подтверждена пользователем."
                    )
                else:
                    suggested, evidence = suggest_expense_category(
                        document, share, len(document.get("allocations") or []),
                    )
                    if document.get("has_original") or document.get("attachments"):
                        suggested, evidence = CATEGORY_UNCLASSIFIED, "Читаем товарные строки оригинала."
                currency = str(document.get("currency_code") or "SEK")
                net = parse_decimal(share.get("net_amount"))
                net_label = f"{net:,.2f} {currency}" if net is not None else "Неизвестно"
                content = str(
                    share.get("note") or document.get("document_comment")
                    or "Описание в документе не извлечено."
                ).strip()
                row = table.rowCount()
                table.insertRow(row)
                include = QTableWidgetItem()
                include.setFlags(
                    include.flags()
                    | Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsEnabled
                )
                include.setCheckState(Qt.CheckState.Unchecked)
                table.setItem(row, 0, include)
                table.setItem(row, 1, QTableWidgetItem(
                    (f"{share.get('object_name') or 'Объект ' + str(row_object_id)}\n" if all_objects else "")
                    + f"{document.get('supplier_name') or 'Поставщик не указан'}\n"
                    f"№ {document.get('invoice_number') or 'не указан'}"
                ))
                table.setItem(row, 2, QTableWidgetItem(net_label))
                table.setItem(row, 3, QTableWidgetItem(content[:240]))
                category_combo = QComboBox()
                for category in EXPENSE_CATEGORIES:
                    category_combo.addItem(category, category)
                category_index = category_combo.findData(suggested)
                category_combo.setCurrentIndex(
                    category_index if category_index >= 0
                    else category_combo.findData(CATEGORY_UNCLASSIFIED)
                )
                table.setCellWidget(row, 4, category_combo)
                table.setItem(row, 5, QTableWidgetItem(evidence))
                original_button = QPushButton("Открыть")
                original_button.clicked.connect(
                    lambda _checked=False, source=dict(document):
                    self._open_expense_document_original(source)
                )
                table.setCellWidget(row, 6, original_button)
                table.setItem(row, 7, QTableWidgetItem(
                    "Текущее подтверждение" if current_source == "user"
                    else "Категория не выбрана" if suggested == CATEGORY_UNCLASSIFIED
                    else "Предложено · не сохранено"
                ))
                table.item(row, 5).setToolTip(evidence)
                review_rows.append({
                    "document": dict(document),
                    "allocation_index": int(allocation_index),
                    "share": share,
                    "saved_share": dict(allocation),
                    "checkbox": include,
                    "category_combo": category_combo,
                    "saved_category": current_category,
                    "suggested": suggested,
                    "evidence": evidence,
                    "evidence_item": table.item(row, 5),
                    "content_item": table.item(row, 3),
                    "amount_item": table.item(row, 2),
                    "status_item": table.item(row, 7),
                })

        table.resizeRowsToContents()
        if not review_rows:
            message = QLabel(
                "В выбранном объекте нет подтверждённых долей, доступных для категоризации."
            )
            message.setWordWrap(True)
            layout.addWidget(message)

        selection_actions = QHBoxLayout()
        find_categories_button = QPushButton("Предложить категории по документам")
        find_categories_button.setObjectName("suggestStoredExpenseCategories")
        find_categories_button.setEnabled(bool(review_rows))
        selection_actions.addWidget(find_categories_button)
        select_all_button = QPushButton("Отметить все предложения")
        select_all_button.setObjectName("selectAllExpenseCategorySuggestions")
        selection_actions.addWidget(select_all_button)
        clear_selection_button = QPushButton("Снять все отметки")
        clear_selection_button.setObjectName("clearExpenseCategorySelection")
        selection_actions.addWidget(clear_selection_button)
        selection_actions.addStretch(1)
        layout.insertLayout(1, selection_actions)

        bulk_actions = QHBoxLayout()
        bulk_actions.addWidget(QLabel("Для всех строк без категории:"))
        bulk_category = QComboBox()
        bulk_category.setObjectName("bulkExpenseCategory")
        bulk_category.addItem("Выберите категорию…", None)
        for category in EXPENSE_CATEGORIES:
            if category != CATEGORY_UNCLASSIFIED:
                bulk_category.addItem(category, category)
        bulk_actions.addWidget(bulk_category, 1)
        bulk_apply = QPushButton("Применить к неразобранным")
        bulk_apply.setObjectName("applyBulkExpenseCategory")
        bulk_apply.setEnabled(False)
        bulk_actions.addWidget(bulk_apply)
        layout.insertLayout(2, bulk_actions)
        change_note = QLabel("Выберите категорию для неразобранных строк. Суммы и НДС сохраняются.")
        change_note.setWordWrap(True)
        layout.insertWidget(3, change_note)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        save_button = QPushButton("Сохранить выбранные категории")
        save_button.setObjectName("saveCategoryReview")
        close_button = QPushButton("Закрыть")
        buttons.addWidget(save_button)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)
        close_button.clicked.connect(dialog.reject)

        def refresh_changes():
            changed = sum(
                row["checkbox"].checkState() == Qt.CheckState.Checked
                and row["category_combo"].currentData() != row["saved_category"]
                for row in review_rows
            )
            save_button.setEnabled(bool(changed))
            save_button.setText(f"Сохранить изменения ({changed})" if changed else "Сохранить изменения")
            change_note.setText(
                f"Изменений к сохранению: {changed}. Суммы, НДС и объекты останутся прежними."
                if changed else "Нет изменений. Галочка сама по себе не назначает категорию; выберите её в строке или сразу для всех неразобранных."
            )

        def category_changed(row):
            changed = row["category_combo"].currentData() != row["saved_category"]
            row["checkbox"].setCheckState(Qt.CheckState.Checked if changed else Qt.CheckState.Unchecked)
            row["status_item"].setText("Изменено · не сохранено" if changed else "Без изменений")
            refresh_changes()

        for row in review_rows:
            row["category_combo"].currentIndexChanged.connect(lambda _index, row=row: category_changed(row))
        table.itemChanged.connect(lambda _item: refresh_changes())
        bulk_category.currentIndexChanged.connect(lambda _index: bulk_apply.setEnabled(bulk_category.currentData() is not None))

        def apply_bulk_category():
            category = bulk_category.currentData()
            if category is None:
                return
            for row in review_rows:
                combo = row["category_combo"]
                if combo.currentData() == CATEGORY_UNCLASSIFIED:
                    combo.setCurrentIndex(combo.findData(category))
            refresh_changes()

        bulk_apply.clicked.connect(apply_bulk_category)
        refresh_changes()

        def select_all_suggestions():
            for row in review_rows:
                category = row["category_combo"].currentData()
                if category != CATEGORY_UNCLASSIFIED and category != row["saved_category"]:
                    row["checkbox"].setCheckState(Qt.CheckState.Checked)
                elif category == row["saved_category"]:
                    row["checkbox"].setCheckState(Qt.CheckState.Unchecked)

        def clear_selection():
            for row in review_rows:
                row["checkbox"].setCheckState(Qt.CheckState.Unchecked)

        select_all_button.setEnabled(bool(review_rows))
        clear_selection_button.setEnabled(bool(review_rows))
        select_all_button.clicked.connect(select_all_suggestions)
        clear_selection_button.clicked.connect(clear_selection)

        def find_categories():
            find_categories_button.setEnabled(False)
            try:
                from PyQt6.QtWidgets import QProgressDialog
                from expense_category_automation import propose_document_categories, category_review_amounts
                import tempfile
                pending_documents = {row["document"].get("server_document_id") or row["document"]["id"]: row["document"]
                                     for row in review_rows if row["category_combo"].currentData() == CATEGORY_UNCLASSIFIED}
                if not pending_documents:
                    return
                catalog, _online = self._expense_server_objects(include_inactive=True)

                def propose():
                    results = {}
                    amounts = {}
                    for document_id, document in pending_documents.items():
                        try:
                            details = request_expense_api("GET", f"/api/expense-documents/{document_id}")["document"]
                            if details.get("sync_version") != document.get("sync_version"):
                                raise ValueError("Документ изменился. Откройте разбор заново.")
                            proposals = propose_document_categories(details, catalog)
                            if any(item["category"] == CATEGORY_UNCLASSIFIED for item in proposals.values()):
                                with tempfile.TemporaryDirectory(prefix="smartreport-category-originals-") as directory:
                                    paths, errors = self._download_object_report_originals([details], directory, lambda _message: None)
                                    key = expense_document_key(details)
                                    if not errors.get(key):
                                        proposals = propose_document_categories(details, catalog, paths.get(key, []))
                                    amounts[document_id] = category_review_amounts(
                                        details, catalog, paths.get(key, []), errors.get(key))
                            results[document_id] = proposals
                        except Exception as error:
                            results[document_id] = str(error)
                    self.incoming_category_suggestions(results)
                    return results, amounts

                loop = QEventLoop()
                outcome = []
                task = ObjectOverviewTask(0, propose)
                task.signals.completed.connect(lambda _id, result, error: (outcome.append((result, error)), loop.quit()))
                progress = QProgressDialog("Читаем оригиналы и определяем категории всех долей…", "", 0, 0, dialog)
                progress.setCancelButton(None)
                progress.setWindowModality(Qt.WindowModality.WindowModal)
                progress.show()
                QThreadPool.globalInstance().start(task)
                loop.exec()
                progress.close()
                payload, error = outcome[0]
                if error:
                    raise RuntimeError(error)
                results, amounts = payload
                for row in review_rows:
                    combo = row["category_combo"]
                    document = row["document"]
                    if combo.currentData() != CATEGORY_UNCLASSIFIED:
                        continue
                    document_id = document.get("server_document_id") or document["id"]
                    amount = amounts.get(document_id, {}).get(row["allocation_index"])
                    if amount:
                        net = parse_decimal(amount.get("net_amount"))
                        currency = amount.get("currency_code") or "UNKNOWN"
                        row["amount_item"].setText(f"{net:,.2f} {currency}" if net is not None else "Неизвестно")
                        row["amount_item"].setToolTip(amount.get("explanation") or "")
                    proposals = results.get(document_id)
                    if isinstance(proposals, str):
                        row["status_item"].setText(proposals)
                        continue
                    proposal = (proposals or {}).get(row["allocation_index"])
                    if not proposal:
                        continue
                    category, evidence = proposal["category"], proposal["evidence"]
                    if proposal.get("content"):
                        row["content_item"].setText(proposal["content"][:500])
                    row.update(suggested=category, evidence=evidence)
                    evidence_item = row["evidence_item"]
                    evidence_item.setText(evidence)
                    evidence_item.setToolTip(evidence)
                    combo.setCurrentIndex(combo.findData(category))
                    row["status_item"].setText(
                        "Определено автоматически" if category != CATEGORY_UNCLASSIFIED
                        else "Требуется сверка оригинала"
                    )
            except Exception as error:
                QMessageBox.warning(dialog, "Авторазбор расходов", str(error))
            finally:
                select_all_suggestions()
                refresh_changes()
                table.resizeRowsToContents()
                find_categories_button.setEnabled(True)

        find_categories_button.clicked.connect(find_categories)

        def save_selected_categories():
            selected_rows = [
                row for row in review_rows
                if row["checkbox"].checkState() == Qt.CheckState.Checked
                and row["category_combo"].currentData() != row["saved_category"]
            ]
            if not selected_rows:
                QMessageBox.information(
                    dialog, "Категории расходов", "Отметьте доли с новыми или изменёнными категориями.",
                )
                return
            selected_documents = {
                row["document"].get("id") for row in selected_rows
            }
            confirmation = QMessageBox.question(
                dialog,
                "Подтверждение категорий",
                f"Сохранить категории для {len(selected_rows)} долей "
                f"в {len(selected_documents)} документах?\n\n"
                "Изменятся только категории и основание выбора. Суммы, НДС, "
                "округление, распределения, поставщик и статус документа сохраняются.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirmation != QMessageBox.StandardButton.Yes:
                return

            grouped = {}
            for row in selected_rows:
                document_id = row["document"].get("server_document_id") or row["document"].get("id")
                grouped.setdefault(int(document_id), []).append(row)
            try:
                capabilities = request_expense_api(
                    "GET", "/api/expense-documents/capabilities",
                )
                if "allocation_category_patch_v1" not in capabilities.get("features", []):
                    raise RuntimeError(
                        "Сервер не поддерживает категории долей. Записи не изменены."
                    )
            except Exception as error:
                logging.exception("Could not verify allocation category capability")
                for row in selected_rows:
                    row["status_item"].setText(f"Не сохранено: {error}")
                QMessageBox.warning(dialog, "Категории расходов", str(error))
                return

            saved_count = 0
            failed_count = 0
            for document_id, document_rows in grouped.items():
                try:
                    response = request_expense_api(
                        "GET", f"/api/expense-documents/{document_id}",
                    )
                    current = dict(response["document"])
                    expected_version = document_rows[0]["document"].get("sync_version")
                    if int(current.get("sync_version") or 0) != int(expected_version or 0):
                        raise RuntimeError(
                            "Конфликт версии: документ изменился после открытия списка. "
                            "Обновите данные и повторите выбор."
                        )
                    allocations = [
                        dict(part) for part in current.get("allocations") or []
                    ]
                    updates = {}
                    for row in document_rows:
                        index = row["allocation_index"]
                        if index >= len(allocations):
                            raise RuntimeError(
                                "Состав долей изменился; документ не обновлён."
                            )
                        current_part = allocations[index]
                        original_part = row["saved_share"]
                        if (
                            current_part.get("object_id") != original_part.get("object_id")
                            or parse_decimal(current_part.get("gross_amount"))
                            != parse_decimal(original_part.get("gross_amount"))
                            or parse_decimal(current_part.get("vat_amount"))
                            != parse_decimal(original_part.get("vat_amount"))
                        ):
                            raise RuntimeError(
                                "Назначение или суммы доли изменились; документ не обновлён."
                            )
                        category = row["category_combo"].currentData()
                        if category == CATEGORY_UNCLASSIFIED:
                            source = "unclassified"
                            evidence = "Пользователь оставил долю без разбивки."
                        else:
                            source = "user"
                            basis = (row["evidence"] if category == row["suggested"]
                                     else "Категория выбрана вручную после сверки оригинала.")
                            evidence = (
                                f"Пользователь подтвердил категорию. {basis}"
                            )
                        current_part["expense_category"] = category
                        current_part["expense_category_source"] = source
                        current_part["expense_category_evidence"] = evidence
                        updates[index] = row

                    payload = {"expected_version": int(current["sync_version"]), "allocations": [
                        {key: allocations[index][key] for key in ("allocation_id", "expense_category", "expense_category_evidence")}
                        for index in updates
                    ]}
                    result = request_expense_api(
                        "POST",
                        f"/api/expense-documents/{document_id}/allocation-categories",
                        json=payload,
                    )
                    saved_document = result["document"]
                    saved_version = int(saved_document["sync_version"])
                    for review_row in review_rows:
                        review_id = review_row["document"].get("server_document_id") or review_row["document"].get("id")
                        if review_id == document_id:
                            review_row["document"]["sync_version"] = saved_version
                            review_row["saved_share"] = dict(saved_document["allocations"][review_row["allocation_index"]])
                    saved_count += len(document_rows)
                    for index, row in updates.items():
                        row["saved_category"] = allocations[index]["expense_category"]
                        row["checkbox"].setCheckState(Qt.CheckState.Unchecked)
                        row["status_item"].setText(
                            f"Сохранено, новая версия {saved_version}"
                        )
                except Exception as error:
                    logging.exception(
                        "Could not save allocation categories for expense %s",
                        document_id,
                    )
                    failed_count += len(document_rows)
                    for row in document_rows:
                        row["status_item"].setText(f"Не сохранено: {error}")

            refresh_changes()

            if saved_count:
                self._invalidate_expense_reads()
                if getattr(self, "_async_expense_reads", False):
                    self._expense_read_cache.clear()
                    self._schedule_expense_read((date_from, date_to))
                else:
                    self.load_object_expense_overview()
            QMessageBox.information(
                dialog,
                "Результат категоризации",
                f"Сохранено долей: {saved_count}. Не сохранено: {failed_count}. "
                "Для несохранённых строк указан результат.",
            )

        save_button.clicked.connect(save_selected_categories)
        if automatic:
            QTimer.singleShot(0, find_categories)
        dialog.exec()

    def _store_expense_originals(self, paths, client_id):
        from expense_documents import document_storage_root

        sources = [Path(path) for path in paths or []]
        total_size = sum(path.stat().st_size for path in sources if path.is_file())
        if total_size > 25 * 1024 * 1024:
            raise ValueError("Общий размер оригиналов не должен превышать 25 МБ.")
        destination_root = document_storage_root() / "outbox" / safe_folder_name(client_id)
        destination_root.mkdir(parents=True, exist_ok=True)
        stored_paths = []
        try:
            for index, source in enumerate(sources):
                if not source.is_file():
                    raise FileNotFoundError(f"Файл не найден: {source.name}")
                safe_name = safe_folder_name(source.stem)
                target = destination_root / f"{index + 1:02d}_{safe_name}{source.suffix.casefold()}"
                temporary = target.with_suffix(target.suffix + ".part")
                shutil.copy2(source, temporary)
                if sha256_file(source) != sha256_file(temporary):
                    temporary.unlink(missing_ok=True)
                    raise OSError(f"Не удалось проверить копию {source.name}.")
                temporary.replace(target)
                stored_paths.append(str(target.resolve()))
            return stored_paths
        except Exception:
            for stored_path in stored_paths:
                Path(stored_path).unlink(missing_ok=True)
            raise

    def _expense_object_choices(self, combo, selected=None, show_archived=False, objects=None):
        if objects is None:
            objects = self._expense_assignment_objects()
        if isinstance(combo, ObjectPickerComboBox):
            combo.set_object_choices(
                objects, selected=selected, show_archived=show_archived,
                placeholder="Выберите назначение", include_company=True,
            )
            return
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("Выберите назначение", "unselected")
        combo.addItem("Общие расходы фирмы", "company")
        for item in objects:
            if not item.get("is_active", 1) and not show_archived and int(item["id"]) != selected:
                continue
            label = f"{item['name']} ({item.get('markning') or 'без маркировки'})"
            if not item.get("is_active", 1):
                label += " [Архив]"
            combo.addItem(label, int(item["id"]))
        index = combo.findData(selected)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)

    def _review_net_invoice(self, document, source_paths, parsed_fields, server_document=None, *, recognize_receipt=False):
        fields = {**parsed_fields, **document}
        highlight_pages = fields.pop("_highlight_pages", None)
        server_document = server_document or document
        preview_paths = list(source_paths or fields.get("local_attachment_paths") or [])
        if not preview_paths and fields.get("has_original"):
            preview_paths = self._expense_document_original_paths(server_document)
        recovered = {}
        if document and not server_document.get("local_conflict_payload") and not self._expense_has_assignment(document):
            from invoice_processing import recover_beijer_draft_fields
            recovered = recover_beijer_draft_fields(fields, preview_paths)
            fields.update(recovered)
        source_text = str(fields.get("raw_text") or fields.get("recognized_text") or "")
        non_invoice_type = fields.get("non_invoice_document_type") or non_invoice_document_type(source_text)
        context = invoice_context(source_text)
        context["prepaid"] = context["prepaid"] or fields.get("prepaid") is True
        context["reverse_charge"] = context["reverse_charge"] or fields.get("reverse_charge") is True
        receipt_total = None
        if (fields.get("document_type") == "receipt" and not non_invoice_type
                and not context["prepaid"] and not context["reverse_charge"]
                and fields.get("verification_status") != "confirmed"
                and not server_document.get("local_conflict_payload")):
            net = parse_invoice_money(fields.get("net_amount"))
            vat = parse_invoice_money(fields.get("vat_amount"))
            gross = parse_invoice_money(fields.get("gross_amount"))
            rounding = parse_invoice_money(fields.get("rounding_amount"))
            if (net is not None and vat is not None and gross is not None and net + vat == gross
                    and (fields.get("rounding_amount") in (None, "") or rounding == 0)
                    and (fields.get("amount_due") in (None, "") or parse_invoice_money(fields["amount_due"]) == gross)):
                receipt_total = gross
                fields["amount_due"] = decimal_text(gross)
                # Older OCR could read the same cell as both NETTO and MOMS.
                # Offer a local comparison on opening the draft, never save it automatically.
                if (fields.get("verification_status") == "draft" and net == vat and net > 0
                        and not fields.get("supplier_name") and not fields.get("document_date")
                        and len(preview_paths) == 1):
                    recognize_receipt = True
        client_id = str(fields.get("client_id") or uuid.uuid4())
        expense_documents = self._expense_document_snapshot()[0]
        currency_hint = None
        if (fields.get("verification_status") != "confirmed" and not server_document.get("local_conflict_payload")
                and not SmartReportApp._expense_has_assignment(document)):
            if fields.get("currency_code") in (None, "", "UNKNOWN") and preview_paths:
                apply_invoice_currency(fields, preview_paths)
            currency_hint = review_currency(fields, expense_documents)
        current_document_id = server_document.get("server_document_id")
        if current_document_id is None and isinstance(server_document.get("id"), int):
            current_document_id = server_document["id"]
        current_support_ids = {
            int(value) for value in server_document.get("supporting_document_ids", [])
            if str(value).isdigit()
        }
        source_fields = {**fields, **document}
        source_currency = str(source_fields.get("currency_code") or "UNKNOWN").upper()
        source_supplier = " ".join(str(source_fields.get("supplier_name") or "").casefold().split())
        source_invoice = "".join(str(source_fields.get("invoice_number") or "").casefold().split())
        source_gross = parse_invoice_money(source_fields.get("gross_amount"))
        if source_gross is None:
            source_net = parse_invoice_money(source_fields.get("net_amount"))
            source_vat = parse_invoice_money(source_fields.get("vat_amount"))
            if source_net is not None and source_vat is not None:
                source_gross = source_net + source_vat
        support_candidates = []
        for candidate in expense_documents:
            candidate_id = candidate.get("id")
            if (not isinstance(candidate_id, int) or candidate_id == current_document_id
                    or candidate.get("client_id") == client_id
                    or candidate.get("supporting_to_document_id")
                    or candidate.get("supporting_documents")):
                continue
            reasons = []
            candidate_invoice = "".join(
                str(candidate.get("invoice_number") or "").casefold().split()
            )
            if source_invoice and candidate_invoice == source_invoice:
                reasons.append("совпадает номер фактуры")
            candidate_supplier = " ".join(
                str(candidate.get("supplier_name") or "").casefold().split()
            )
            candidate_gross = parse_invoice_money(candidate.get("gross_amount"))
            if (source_supplier and source_supplier == candidate_supplier
                    and source_currency == str(candidate.get("currency_code") or "UNKNOWN").upper()
                    and source_gross is not None and source_gross == candidate_gross):
                reasons.append("совпадают поставщик, валюта и итог")
            if reasons:
                support_candidates.append((candidate, ", ".join(reasons)))
        for linked in server_document.get("supporting_documents") or []:
            if not any(item[0].get("id") == linked.get("id") for item in support_candidates):
                support_candidates.append((linked, "уже связано"))
        dialog = QDialog(self)
        dialog.setWindowTitle("Проверка фактуры и распределение расходов")
        dialog.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        dialog.resize(1040, 760)
        dialog.setMinimumSize(860, 650)
        layout = QVBoxLayout(dialog)
        if recovered:
            note = QLabel("Поля черновика заполнены по сохранённому PDF. Сверьте их перед сохранением.")
            note.setWordWrap(True)
            layout.addWidget(note)
        top = QSplitter(Qt.Orientation.Horizontal)
        top.setChildrenCollapsible(False)
        gallery = None
        if preview_paths:
            try:
                gallery = DocumentGalleryDialog(preview_paths, "Оригинал", dialog, compact=True)
                gallery.setWindowFlags(Qt.WindowType.Widget)
                top.addWidget(gallery)
                dialog.finished.connect(lambda _result: gallery.close())
            except Exception as error:
                top.addWidget(QLabel(f"Оригинал недоступен: {error}"))
        else:
            top.addWidget(QLabel("Оригинал не прикреплён"))
        details = QWidget()
        form = QFormLayout(details)
        if non_invoice_type:
            note = QLabel(
                "Подтверждение заказа нельзя подтвердить как расход. Загрузите фактуру или чек."
                if non_invoice_type == "order_confirmation"
                else "Решение о транспортном налоге нельзя подтвердить как фактуру."
            )
            note.setWordWrap(True)
            form.addRow("Тип документа:", note)
        inputs = {}
        for key, label in (
            ("supplier_name", "Поставщик"), ("invoice_number", "Номер фактуры"),
            ("document_date", "Дата (ГГГГ-ММ-ДД)"), ("due_date", "Срок оплаты (ГГГГ-ММ-ДД)"), ("currency_code", "Валюта"),
            ("net_amount", "Сумма без НДС"), ("vat_amount", "НДС фактуры"),
            ("rounding_amount", "Округление"), ("amount_due", "Итого по чеку" if receipt_total is not None else "К оплате"),
            ("payment_reference", "OCR / reference"),
        ):
            value = fields.get(key)
            if key == "currency_code":
                value = currency_hint[0] if currency_hint else (None if value == "UNKNOWN" else value)
            widget = QLineEdit(str(value) if value is not None else "")
            if key == "rounding_amount":
                widget.setPlaceholderText("Не указано в документе")
            elif key == "currency_code":
                widget.setPlaceholderText("Не указана: выберите валюту")
            elif key == "due_date":
                widget.setPlaceholderText("Не указан или требует проверки")
            widget.setObjectName("invoice_" + key)
            inputs[key] = widget
            form.addRow(("Остаток к оплате" if key == "amount_due" and context["prepaid"] else label) + ":", widget)
        if currency_hint:
            currency_note = QLabel(currency_hint[1])
            currency_note.setWordWrap(True)
            form.addRow("Валюта документа:", currency_note)
            inputs["currency_code"].textChanged.connect(
                lambda text: currency_note.setVisible(text == currency_hint[0]))
        if gallery is not None:
            from expense_highlight import AmountHighlight
            gallery.amount_highlight = AmountHighlight(
                gallery, inputs, preview_paths, highlight_pages, fields.get("field_sources"))
        original_due_text = inputs["due_date"].text().strip()
        due_origin = fields.get("due_date_kind") or ("manual" if original_due_text else "absent")
        due_origin_note = QLabel()
        due_origin_note.setObjectName("invoiceDueDateOrigin")
        due_origin_note.setWordWrap(True)
        form.addRow("Источник срока:", due_origin_note)
        due_reviewed = QCheckBox("Срок оплаты и его источник сверены")
        due_reviewed.setObjectName("invoiceDueDateReviewed")
        due_reviewed.setChecked(fields.get("due_date_reviewed") is True)
        due_reviewed.setVisible(bool(fields.get("due_date_review_required") or due_origin in {"calculated", "ambiguous"}))
        form.addRow(due_reviewed)
        document_total = QLabel()
        document_total.setObjectName("invoiceDocumentTotal")
        if context["prepaid"]:
            form.addRow("Сумма документа с НДС:", document_total)
            prepaid_note = QLabel("Предоплаченный документ: общий итог не равен остатку к оплате. Пока доступен только черновик.")
            prepaid_note.setWordWrap(True)
            form.addRow(prepaid_note)
        tax_reviewed = QCheckBox("Обратное начисление проверено по оригиналу")
        tax_reviewed.setObjectName("invoiceTaxReviewed")
        tax_reviewed.setChecked(fields.get("tax_reviewed") is True)
        if context["reverse_charge"]:
            form.addRow(tax_reviewed)
        top.addWidget(details)
        top.setSizes([500, 500])
        layout.addWidget(top, 3)
        from invoice_split_ui import InvoiceSplitView
        split_view = InvoiceSplitView()
        layout.addWidget(split_view)
        table = QTableWidget(0, 7)
        table.setObjectName("invoiceAllocations")
        table.setHorizontalHeaderLabels([
            "Заказ / пометка", "Без НДС", "Назначение", "Объект",
            "Категория", "Пояснение", "Источник",
        ])
        table.setMinimumHeight(155)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(table, 2)
        source_rows = []
        objects = list(self.incoming_allocation_objects())
        object_combos = []
        archive_toggle = QCheckBox("Показать архивные")
        archive_toggle.setObjectName("invoiceShowArchivedObjects")
        layout.addWidget(archive_toggle)

        def refresh_object_combos():
            for combo in object_combos:
                if sip.isdeleted(combo):
                    continue
                combo.set_object_choices(
                    objects, selected=combo.currentData(),
                    show_archived=archive_toggle.isChecked(),
                    placeholder="Выберите объект",
                )

        archive_toggle.toggled.connect(refresh_object_combos)
        distribution = QLabel()
        distribution.setObjectName("invoiceDistribution")
        issues_label = QLabel()
        issues_label.setObjectName("invoiceIssues")
        issues_label.setWordWrap(True)
        row_actions = QHBoxLayout()
        apply_proposal_button = QPushButton("Заполнить форму предложением")
        apply_proposal_button.setObjectName("invoiceApplyObjectProposal")
        apply_proposal_button.setToolTip(
            "Подставить объекты по маркировкам PDF и предложить категории по товарным строкам. "
            "Неоднозначные и неизвестные маркировки остаются для ручного выбора; ничего не сохраняется."
        )
        add_row_button = QPushButton("Добавить строку")
        add_row_button.setObjectName("invoiceAddAllocation")
        remove_row_button = QPushButton("Удалить строку")
        remove_row_button.setObjectName("invoiceRemoveAllocation")
        row_actions.addWidget(apply_proposal_button)
        row_actions.addWidget(add_row_button)
        row_actions.addWidget(remove_row_button)
        row_actions.addWidget(distribution, 1)
        layout.addLayout(row_actions)
        layout.addWidget(issues_label)
        ambiguity_reviewed = QCheckBox("Неоднозначные строки исправлены и сверены с оригиналом")
        ambiguity_reviewed.setObjectName("invoiceAmbiguityReviewed")
        ambiguity_reviewed.setVisible(any(item.get("ambiguous") for item in fields.get("order_proposals") or []))
        layout.addWidget(ambiguity_reviewed)
        support_note = QLabel(
            "Похожие документы — только предупреждение. Без выбора документ остаётся самостоятельным расходом. "
            "Отметьте оригинал как подтверждение только если его сумма уже включена в эту фактуру; "
            "тогда он не будет повторно включён в расходы объекта."
        )
        support_note.setWordWrap(True)
        support_note.setObjectName("expenseEvidenceNote")
        layout.addWidget(support_note)
        supporting_list = QListWidget()
        supporting_list.setObjectName("expenseSupportingDocuments")
        supporting_list.setMaximumHeight(105)
        for candidate, reason in support_candidates:
            item = QListWidgetItem(
                f"#{candidate['id']} · {candidate.get('supplier_name') or 'Поставщик не указан'} · "
                f"№ {candidate.get('invoice_number') or 'не указан'} · "
                f"{candidate.get('currency_code') or 'UNKNOWN'} "
                f"{candidate.get('gross_amount') or 'сумма неизвестна'} · {reason}"
            )
            item.setData(Qt.ItemDataRole.UserRole, int(candidate["id"]))
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked if int(candidate["id"]) in current_support_ids
                else Qt.CheckState.Unchecked
            )
            if candidate.get("has_original"):
                item.setToolTip("Оригинал сохранён; его можно открыть в реестре расходов.")
            supporting_list.addItem(item)
        if server_document.get("supporting_to_document_id"):
            support_note.setText(
                f"Этот документ уже связан как подтверждение к фактуре "
                f"#{server_document['supporting_to_document_id']}; редактируйте связь из карточки основной фактуры."
            )
            supporting_list.setEnabled(False)
        elif not support_candidates:
            supporting_list.addItem("Совпадения по поставщику, номеру и сумме не найдены.")
            supporting_list.item(0).setFlags(Qt.ItemFlag.NoItemFlags)
        layout.addWidget(supporting_list)
        open_support_original = QPushButton("Открыть оригинал выбранного документа")
        open_support_original.setEnabled(not bool(server_document.get("supporting_to_document_id")))
        layout.addWidget(open_support_original)
        support_documents_by_id = {
            int(candidate.get("id")): candidate
            for candidate, _reason in support_candidates
            if str(candidate.get("id", "")).isdigit()
        }

        def open_selected_support_original():
            item = supporting_list.currentItem()
            if item is None or item.data(Qt.ItemDataRole.UserRole) is None:
                QMessageBox.information(dialog, "Подтверждающий документ", "Выберите документ из списка.")
                return
            linked_document = support_documents_by_id.get(int(item.data(Qt.ItemDataRole.UserRole)))
            if linked_document is None:
                QMessageBox.information(dialog, "Оригинал", "Запись документа больше не доступна.")
                return
            paths = self._expense_document_original_paths(linked_document)
            if paths:
                DocumentGalleryDialog(
                    paths, linked_document.get("supplier_name") or "Подтверждающий документ", dialog
                ).exec()
            else:
                QMessageBox.information(dialog, "Оригинал", "У документа пока нет оригиналов.")

        open_support_original.clicked.connect(open_selected_support_original)
        extra_toggle = QPushButton("Дополнительно")
        extra_toggle.setCheckable(True)
        extra = QTextEdit()
        extra.setReadOnly(True)
        extra.setMaximumHeight(90)
        extra.setPlainText(str(fields.get("raw_text") or fields.get("recognized_text") or "")
                           + "\n\n" + "\n".join(fields.get("review_reasons") or []))
        extra.hide()
        extra_toggle.toggled.connect(extra.setVisible)
        layout.addWidget(extra_toggle)
        layout.addWidget(extra)
        actions = QHBoxLayout()
        draft = QPushButton("Сохранить черновик")
        draft.setObjectName("invoiceSaveDraft")
        confirm = QPushButton("Подтвердить распределение")
        confirm.setObjectName("invoiceConfirm")
        cancel = QPushButton("Отмена")
        actions.addWidget(draft)
        if fields.get("document_type") == "receipt" and fields.get("verification_status") != "confirmed":
            retry_receipt = QPushButton("Повторно распознать чек")
            retry_receipt.setObjectName("invoiceRecognizeReceipt")
            retry_receipt.setEnabled(bool(preview_paths) and not server_document.get("local_conflict_payload")
                                     and server_document.get("sync_state") != "conflict")
            retry_receipt.setToolTip("Сравнить поля с оригиналом перед сохранением."
                                     if retry_receipt.isEnabled() else
                                     "Для распознавания нужен доступный оригинал и черновик без конфликта.")
            actions.addWidget(retry_receipt)
            retry_receipt.clicked.connect(lambda: compare_receipt())
        if preview_paths:
            download = QPushButton("Скачать копию")
            download.setObjectName("invoiceDownloadOriginal")
            download.clicked.connect(lambda: self._save_expense_originals(
                [{**server_document, "local_attachment_paths": preview_paths}], archive=False))
            actions.addWidget(download)
        actions.addStretch()
        actions.addWidget(confirm)
        actions.addWidget(cancel)
        layout.addLayout(actions)

        def values():
            current = {key: widget.text().strip() for key, widget in inputs.items()}
            current.update({**context, "tax_reviewed": tax_reviewed.isChecked(), "recognized_text": source_text})
            current.update(due_date_edit(fields, current["due_date"], due_reviewed.isChecked()))
            rows = []
            for index, original in enumerate(source_rows):
                destination = table.cellWidget(index, 2).currentData()
                object_id = table.cellWidget(index, 3).currentData() if destination == "object" else None
                amount = table.item(index, 1).text().strip()
                unchanged = parse_invoice_money(amount) == parse_invoice_money(original.get("net_amount"))
                selected_category = table.cellWidget(index, 4).currentText()
                rows.append({
                    **original, "original_marker": table.item(index, 0).text().strip(),
                    "net_amount": amount or None, "destination": destination,
                    "object_id": object_id, "expense_category": selected_category,
                    "expense_category_source": (
                        "user" if selected_category != CATEGORY_UNCLASSIFIED else "unclassified"
                    ),
                    "expense_category_evidence": (
                        "Явный выбор пользователя" if selected_category != CATEGORY_UNCLASSIFIED else ""
                    ),
                    "note": table.cellWidget(index, 5).text().strip(),
                    "vat_amount": original.get("vat_amount") if unchanged else None,
                    "gross_amount": None,
                    "ambiguous": bool(original.get("ambiguous")) and not ambiguity_reviewed.isChecked(),
                })
            return current, rows

        def refresh(*_):
            current, rows = values()
            split_view.set_split([
                {**row, "object_name": table.cellWidget(i, 3).currentText()}
                for i, row in enumerate(rows)
            ], current)
            origin_names = {"explicit": "Явно указан в документе", "calculated": "Рассчитан по условиям оплаты — требуется сверка",
                            "manual": "Изменён вручную", "ambiguous": "Неоднозначный срок — укажите проверенную дату",
                            "absent": "Срок в документе не найден"}
            due_origin_note.setText(origin_names.get(current["due_date_kind"], "Источник требует проверки"))
            due_reviewed.setVisible(current["due_date_review_required"])
            net_value = parse_invoice_money(current["net_amount"])
            vat_value = parse_invoice_money(current["vat_amount"])
            document_total.setText(decimal_text(net_value + vat_value) if net_value is not None and vat_value is not None else "Неизвестно")
            allocated = sum((parse_invoice_money(row["net_amount"]) or Decimal(0) for row in rows
                             if row.get("destination") == "company"
                             or row.get("destination") == "object" and row.get("object_id") is not None), Decimal(0))
            total = parse_invoice_money(current["net_amount"])
            remaining = decimal_text(total - allocated) if total is not None else "неизвестно"
            distribution.setText(f"Без НДС: распределено {decimal_text(allocated)} / осталось {remaining}")
            issues = net_invoice_issues(current, rows)
            if not current["supplier_name"]:
                issues.append("Укажите поставщика.")
            if not current["invoice_number"] and fields.get("document_type") != "receipt":
                issues.append("Укажите номер фактуры.")
            try:
                datetime.strptime(current["document_date"], "%Y-%m-%d")
            except ValueError:
                issues.append("Укажите корректную дату фактуры.")
            if current["currency_code"].upper() not in {"SEK", "EUR", "NOK", "DKK", "USD", "GBP", "CHF", "PLN"}:
                issues.append("Выберите валюту.")
            issues_label.setText("Для подтверждения: " + " ".join(issues[:3]) if issues else "Суммы согласованы. Назначения выбраны.")
            confirm.setEnabled(not issues and non_invoice_type is None)

        def append_row(original=None):
            original = dict(original or {})
            row = table.rowCount()
            table.blockSignals(True)
            table.insertRow(row)
            marker = str(original.get("original_marker") or original.get("project_code") or "")
            table.setItem(row, 0, QTableWidgetItem(marker))
            table.item(row, 0).setToolTip("Заказ: " + str(original.get("order_id") or "не указан"))
            table.setItem(row, 1, QTableWidgetItem(str(original.get("net_amount") or "")))
            destination = QComboBox()
            for label, value in (("Выберите назначение", "unselected"), ("На объект", "object"), ("Общие расходы фирмы", "company")):
                destination.addItem(label, value)
            object_combo = ObjectPickerComboBox()
            selected = original.get("object_id")
            object_combo.set_object_choices(
                objects, selected=selected, show_archived=archive_toggle.isChecked(),
                placeholder="Выберите объект",
            )
            object_combos.append(object_combo)
            code = str(original.get("project_code") or original.get("original_marker") or "")
            options = [
                f"{item['name']} ({item.get('markning') or 'без маркировки'})"
                + (f" · {item.get('company')}" if item.get("company") else "")
                for item in objects if not is_service_category(item)
                and object_marking_matches(code, item.get("markning"))
            ]
            if options:
                object_combo.setToolTip(
                    "Предложение по маркировке; объект не выбран. Варианты: " + "; ".join(options)
                )
            selected_destination = original.get("destination") or ("object" if selected is not None else "unselected")
            destination.setCurrentIndex(max(0, destination.findData(selected_destination)))
            category_value = original.get("expense_category")
            if (original.get("expense_category_source") != "user"
                    or category_value not in EXPENSE_CATEGORIES[:-1]):
                category_value = CATEGORY_UNCLASSIFIED
            category = QComboBox()
            category.addItems(EXPENSE_CATEGORIES)
            category.setCurrentText(category_value)
            def update_category_tooltip(*_):
                selected_category = category.currentText()
                if selected_category != CATEGORY_UNCLASSIFIED:
                    old_category, old_source = confirmed_expense_category(
                        original.get("expense_category"),
                        original.get("expense_category_source"),
                    )
                    if old_source == "user" and selected_category == old_category:
                        category.setToolTip(
                            "Категория подтверждена пользователем; основание: "
                            + str(original.get("expense_category_evidence") or "явный выбор пользователя")
                        )
                    else:
                        category.setToolTip(
                            "После сохранения категория будет подтверждена вашим явным выбором."
                        )
                elif (original.get("expense_category_source") in {"suggested", "recognized"}
                        and str(original.get("expense_category") or "").strip() in EXPENSE_CATEGORIES[:-1]):
                    category.setToolTip(
                        "Предложение: " + str(original.get("expense_category"))
                        + "; основание: "
                        + str(original.get("expense_category_evidence") or "не указано")
                        + ". Выберите вручную для подтверждения."
                    )
                else:
                    category.setToolTip(
                        "Категория не подтверждена. Выберите значение по содержанию этой части."
                    )

            category.currentTextChanged.connect(update_category_tooltip)
            update_category_tooltip()
            note = QLineEdit(str(original.get("note") or ""))
            note.setPlaceholderText("Содержание или источник ручной разбивки")
            table.setCellWidget(row, 2, destination)
            table.setCellWidget(row, 3, object_combo)
            table.setCellWidget(row, 4, category)
            table.setCellWidget(row, 5, note)
            sources = original.get("sources") or []
            source_button = QPushButton("Стр. " + str(sources[0]["page"]) if sources else "Нет страницы")
            source_button.setEnabled(bool(gallery and sources))
            if gallery and sources:
                source_button.clicked.connect(lambda _checked=False, source=sources[0]: gallery.show_source(
                    int(source.get("attachment_index") or 0), int(source["page"])))
            table.setCellWidget(row, 6, source_button)
            source_rows.append(original)
            table.blockSignals(False)

            def destination_changed(*_):
                object_combo.setEnabled(destination.currentData() == "object")
                refresh()

            destination.currentIndexChanged.connect(destination_changed)
            object_combo.currentIndexChanged.connect(refresh)
            category.currentIndexChanged.connect(refresh)
            destination_changed()

        def remove_row():
            index = table.currentRow()
            if index >= 0:
                table.removeRow(index)
                source_rows.pop(index)
                refresh()

        initial_rows = list(fields.get("allocations") or [])
        if (fields.get("order_proposals")
                and not SmartReportApp._expense_has_assignment({"allocations": initial_rows})):
            # Сервер сводит строки без назначения в одну; предложения по заказам сохраняют
            # детализацию и маркировки, пока ни одно назначение не выбрано.
            initial_rows = list(fields["order_proposals"])
        initial_rows = initial_rows or [{"net_amount": fields.get("net_amount")}]
        if receipt_total is not None and len(initial_rows) == 1 and len(fields.get("order_proposals") or []) <= 1:
            row = initial_rows[0]
            if (not row.get("ambiguous")
                    and (row.get("net_amount") in (None, "") or parse_invoice_money(row["net_amount"]) == net)
                    and (row.get("vat_amount") in (None, "") or parse_invoice_money(row["vat_amount"]) == vat)
                    and (row.get("gross_amount") in (None, "") or parse_invoice_money(row["gross_amount"]) == receipt_total)):
                initial_rows = [{**row, "net_amount": decimal_text(net), "vat_amount": decimal_text(vat)}]
        for row in initial_rows:
            append_row(row)
        table.itemChanged.connect(refresh)
        for widget in inputs.values():
            widget.textChanged.connect(refresh)

        def compare_receipt():
            from offline_review_ui import recognize_review_originals
            nonlocal source_text

            result = recognize_review_originals(dialog, preview_paths, allow_ai=False)
            if not result or result.get("errors") or result.get("state") == "failed":
                QMessageBox.warning(dialog, "Распознавание чека", "Не удалось прочитать оригинал чека.")
                return
            recognized = result["fields"]
            if (recognized.get("document_type") != "receipt" or recognized.get("non_invoice_document_type")
                    or recognized.get("prepaid") or recognized.get("reverse_charge")
                    or non_invoice_type or context["prepaid"] or context["reverse_charge"]):
                QMessageBox.information(dialog, "Распознавание чека",
                                        "Тип или условия оплаты требуют отдельной проверки во входящих документах.")
                return
            changes = {}
            lines = []
            proposed = dict(recognized)
            gross = parse_invoice_money(proposed.get("gross_amount"))
            net = parse_invoice_money(proposed.get("net_amount"))
            vat = parse_invoice_money(proposed.get("vat_amount"))
            if (gross is not None and net is not None and vat is not None and gross == net + vat
                    and proposed.get("amount_due") in (None, "")
                    and (parse_invoice_money(proposed.get("rounding_amount")) or 0) == 0):
                proposed["amount_due"] = decimal_text(gross)
            for key in ("supplier_name", "invoice_number", "document_date", "currency_code",
                        "net_amount", "vat_amount", "rounding_amount", "amount_due"):
                new = proposed.get(key)
                old = inputs[key].text().strip()
                if new in (None, "", "UNKNOWN") or str(new) == old:
                    continue
                changes[key] = str(new)
                label = form.labelForField(inputs[key]).text().rstrip(":")
                lines.append(f"{label}: {old or '—'} → {new}")
            fill_share = (net is not None and vat is not None and net + vat == gross and len(source_rows) == 1
                          and not source_rows[0].get("ambiguous")
                          and not table.item(0, 1).text().strip()
                          and len(recognized.get("order_proposals") or []) <= 1)
            if fill_share:
                lines.append(f"Строка распределения, без НДС: — → {decimal_text(net)}")
            correct_share_vat = (
                "vat_amount" in changes and net is not None and vat is not None and gross == net + vat
                and len(source_rows) == 1 and not source_rows[0].get("ambiguous")
                and len(fields.get("order_proposals") or []) <= 1
                and len(recognized.get("order_proposals") or []) <= 1
                and parse_invoice_money(table.item(0, 1).text()) == net
                and parse_invoice_money(inputs["net_amount"].text()) == net
                and parse_invoice_money(source_rows[0].get("vat_amount")) == parse_invoice_money(inputs["vat_amount"].text())
                and source_rows[0].get("vat_amount") not in (None, "")
            )
            if correct_share_vat:
                lines.append(f"НДС единственной строки: {source_rows[0]['vat_amount']} → {decimal_text(vat)}")
            if not lines:
                QMessageBox.information(dialog, "Распознавание чека", "Новых значений для формы не найдено.")
                return
            if QMessageBox.question(dialog, "Сравнение с оригиналом",
                                    "\n".join(lines) + "\n\nПодставить эти значения в открытую форму?",
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            for key, value in changes.items():
                inputs[key].setText(value)
            if fill_share:
                source_rows[0].update(net_amount=decimal_text(net), vat_amount=decimal_text(vat))
                table.item(0, 1).setText(decimal_text(net))
            elif correct_share_vat:
                source_rows[0].update(vat_amount=decimal_text(vat), gross_amount=decimal_text(gross))
            if gross is not None and parse_invoice_money(inputs["amount_due"].text()) == gross:
                form.labelForField(inputs["amount_due"]).setText("Итого по чеку:")
            source_text = recognized.get("raw_text") or source_text
            fields["raw_text"] = source_text
            extra.setPlainText(source_text + "\n\n" + "\n".join(recognized.get("review_reasons") or []))
            refresh()
        ambiguity_reviewed.toggled.connect(refresh)
        tax_reviewed.toggled.connect(refresh)
        due_reviewed.toggled.connect(refresh)
        def apply_object_proposal():
            filled = left_manual = categorized = 0
            from expense_categories import suggest_expense_category
            for index, original in enumerate(source_rows):
                destination_combo = table.cellWidget(index, 2)
                object_combo = table.cellWidget(index, 3)
                if destination_combo is None or object_combo is None:
                    continue
                category_combo = table.cellWidget(index, 4)
                items = "\n".join(item.get("description") or "" for item in original.get("vat_items") or [])
                if items.strip() and category_combo.currentText() == CATEGORY_UNCLASSIFIED:
                    category, evidence = suggest_expense_category({}, {"note": items})
                    if category != CATEGORY_UNCLASSIFIED:
                        category_combo.setCurrentText(category)
                        category_combo.setToolTip("Предложено по оригиналу. " + evidence)
                        categorized += 1
                if destination_combo.currentData() != "unselected":
                    continue
                code = str(
                    original.get("project_code") or original.get("original_marker")
                    or (table.item(index, 0).text().strip() if table.item(index, 0) else "")
                )
                candidates = [
                    item for item in objects
                    if not is_service_category(item) and item.get("is_active")
                    and object_marking_matches(code, item.get("markning"))
                ]
                if len(candidates) != 1:
                    left_manual += 1
                    continue
                selected_index = object_combo.findData(int(candidates[0]["id"]))
                if selected_index < 0:
                    left_manual += 1
                    continue
                destination_combo.setCurrentIndex(max(0, destination_combo.findData("object")))
                object_combo.setCurrentIndex(selected_index)
                filled += 1
            refresh()
            QMessageBox.information(
                dialog, "Предложение по маркировкам",
                f"Объекты подставлены: {filled}. Оставлено для ручного выбора: {left_manual}. "
                f"Категории предложены для {categorized} строк. "
                "Проверьте строки; ничего не сохранено и не подтверждено.",
            )

        apply_proposal_button.clicked.connect(apply_object_proposal)
        add_row_button.clicked.connect(lambda: append_row())
        remove_row_button.clicked.connect(remove_row)

        def save(status):
            current, rows = values()
            if status == "confirmed" and non_invoice_type:
                QMessageBox.warning(
                    dialog, "Тип документа",
                    "Подтверждение заказа нельзя подтвердить как расход. Загрузите фактуру или чек."
                    if non_invoice_type == "order_confirmation"
                    else "Решение о транспортном налоге нельзя подтвердить как фактуру.",
                )
                return
            if current["due_date"]:
                date_errors = due_date_issues({"due_date": current["due_date"], "due_date_kind": "manual"})
                if date_errors:
                    QMessageBox.warning(dialog, "Срок оплаты", " ".join(date_errors))
                    return
            for key in ("net_amount", "vat_amount", "rounding_amount", "amount_due"):
                if current[key] and parse_invoice_money(current[key]) is None:
                    QMessageBox.warning(dialog, "Формат суммы", "Исправьте формат денежной суммы перед сохранением.")
                    return
            if any(row.get("net_amount") and parse_invoice_money(row["net_amount"]) is None for row in rows):
                QMessageBox.warning(dialog, "Распределение", "Исправьте формат суммы без НДС в строках.")
                return
            if status == "confirmed" and (net_invoice_issues(current, rows) or not confirm.isEnabled()):
                return
            selected_support_ids = {
                int(supporting_list.item(index).data(Qt.ItemDataRole.UserRole))
                for index in range(supporting_list.count())
                if supporting_list.item(index).checkState() == Qt.CheckState.Checked
                and supporting_list.item(index).data(Qt.ItemDataRole.UserRole) is not None
            }
            if selected_support_ids != current_support_ids:
                answer = QMessageBox.question(
                    dialog, "Подтверждающие документы",
                    "Выбранные подтверждающие документы будут связаны с этой фактурой и исключены "
                    "из самостоятельных расходов объекта. Продолжить?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            net = parse_invoice_money(current["net_amount"])
            vat = parse_invoice_money(current["vat_amount"])
            payload = {**current, "client_id": client_id, "allocation_basis": "net",
                       "currency_code": current["currency_code"].upper() or "UNKNOWN",
                       "gross_amount": decimal_text(net + vat) if net is not None and vat is not None else None,
                       "verification_status": status, "allocations": rows, "order_proposals": rows,
                       "document_type": fields.get("document_type") or non_invoice_type or "invoice",
                       "recognized_text": fields.get("raw_text") or fields.get("recognized_text") or "",
                       "document_comment": fields.get("document_comment") or "",
                       "expense_category": fields.get("expense_category") or "Прочие расходы"}
            if not server_document.get("supporting_to_document_id"):
                payload["supporting_document_ids"] = sorted(selected_support_ids)
            known_hashes = [item["sha256"] for item in fields.get("attachments") or [] if item.get("sha256")]
            if known_hashes:
                payload["required_attachment_sha256"] = known_hashes
            staged = []
            try:
                if source_paths:
                    staged = self._store_expense_originals(source_paths, client_id)
                server_id = server_document.get("server_document_id")
                if server_id is None and isinstance(server_document.get("id"), int):
                    server_id = server_document["id"]
                self.queue_expense_document_operation(
                    client_id, "upsert", payload, server_document_id=server_id,
                    server_version=server_document.get("server_version") or server_document.get("sync_version"),
                    attachment_paths=staged if source_paths else fields.get("local_attachment_paths"),
                )
            except Exception as error:
                for path in staged:
                    Path(path).unlink(missing_ok=True)
                QMessageBox.warning(dialog, "Не сохранено", str(error))
                return
            dialog.accept()
            self._selected_expense_identity = ("expense-client", str(client_id))
            self._selected_expense_document_snapshot = {
                **payload, "client_id": str(client_id),
            }
            self.load_expense_documents()
            self.background_sync_with_cloud()
            self._offer_hidden_expense_document(payload, "Документ сохранён и поставлен в очередь синхронизации.")

        draft.clicked.connect(lambda: save("draft"))
        confirm.clicked.connect(lambda: save("confirmed"))
        cancel.clicked.connect(dialog.reject)
        refresh()
        if recognize_receipt:
            button = dialog.findChild(QPushButton, "invoiceRecognizeReceipt")
            if button and button.isEnabled():
                timer = QTimer(dialog)
                timer.setSingleShot(True)
                timer.timeout.connect(button.click)
                timer.start(0)
        bcm_strip = SmartReportApp._bcm_review_strip(self, fields, {} if recovered or server_document.get("local_conflict_payload")
                                           else server_document, preview_paths, dialog)
        if bcm_strip is not None:
            layout.insertWidget(0, bcm_strip)
        return dialog.exec() == QDialog.DialogCode.Accepted

    def _expense_document_review_dialog(
        self, document=None, source_paths=None, parsed_fields=None, recognition_message="",
        assignment_only=False,
    ):
        document = dict(document or {})
        if document.get("usage") == "object_cost" and not document.get("local_conflict_payload"):
            self.open_incoming_documents()
            viewer = getattr(self, "_incoming_viewer", None)
            if viewer is not None:
                card = viewer.store.conn.execute(
                    "SELECT document_id FROM register WHERE client_id=?", (document.get("client_id"),)).fetchone()
                if card is not None:
                    self.open_incoming_documents(card["document_id"])
                    return True
        server_document = dict(document)
        local_conflict_payload = document.get("local_conflict_payload")
        if isinstance(local_conflict_payload, dict):
            document = dict(local_conflict_payload)
            document["local_attachment_paths"] = server_document.get("local_attachment_paths", [])
        parsed_fields = dict(parsed_fields or {})
        source_paths = list(source_paths or [])
        non_invoice_type = (
            document.get("non_invoice_document_type")
            or parsed_fields.get("non_invoice_document_type")
            or non_invoice_document_type(str(
                document.get("raw_text") or document.get("recognized_text")
                or parsed_fields.get("raw_text") or parsed_fields.get("recognized_text") or ""
            ))
        )
        self.load_expense_document_filters()
        object_cost = document.get("usage") == "object_cost"
        if not object_cost and (document.get("allocation_basis") == "net" or parsed_fields.get("allocation_basis") == "net"
                or document.get("order_proposals") or parsed_fields.get("order_proposals")):
            if document and document.get("allocation_basis") != "net":
                document = {**document, "allocation_basis": "net", "rounding_amount": "0.00",
                            "amount_due": document.get("gross_amount")}
            return self._review_net_invoice(document, source_paths, parsed_fields, server_document)
        client_id = str(document.get("client_id") or parsed_fields.get("client_id") or uuid.uuid4())
        existing_allocations = list(document.get("allocations") or [])
        dialog = QDialog(self)
        dialog.setWindowTitle("Документ расходов" if document.get("client_id") else "Новый расход")
        dialog.resize(900, 720)
        dialog.setMinimumWidth(820)
        form = QFormLayout(dialog)
        if non_invoice_type and not object_cost:
            note = QLabel(
                "Подтверждение заказа нельзя подтвердить как расход. Загрузите фактуру или чек."
                if non_invoice_type == "order_confirmation"
                else "Решение о транспортном налоге нельзя подтвердить как фактуру."
            )
            note.setWordWrap(True)
            form.addRow("Тип документа:", note)

        supplier = QLineEdit(str(document.get("supplier_name") or parsed_fields.get("supplier_name") or ""))
        supplier.setObjectName("expenseSupplier")
        date_value = document.get("document_date") or parsed_fields.get("document_date") or QDate.currentDate().toString("yyyy-MM-dd")
        document_date = create_date_field(str(date_value))
        document_date.setObjectName("expenseDocumentDate")
        due_fields = {**parsed_fields, **document}
        due_date_input = QLineEdit(str(due_fields.get("due_date") or ""))
        due_date_input.setObjectName("expenseDueDate")
        due_date_input.setPlaceholderText("ГГГГ-ММ-ДД; не указан — оставить пустым")
        due_date_reviewed = QCheckBox("Срок оплаты и источник сверены")
        due_date_reviewed.setChecked(due_fields.get("due_date_reviewed") is True)
        due_date_reviewed.setVisible(bool(due_fields.get("due_date_review_required") or due_fields.get("due_date_kind") in {"calculated", "ambiguous"}))
        gross_value = document.get("gross_amount") if document else parsed_fields.get("gross_amount")
        vat_value = document.get("vat_amount") if document else parsed_fields.get("vat_amount")
        gross_amount = QLineEdit(str(gross_value) if gross_value is not None else "")
        gross_amount.setObjectName("expenseGrossInput")
        gross_amount.setPlaceholderText("0.00")
        vat_amount = QLineEdit(str(vat_value) if vat_value is not None else "")
        vat_amount.setObjectName("expenseVatInput")
        vat_amount.setPlaceholderText("Неизвестно")
        net_preview = QLabel("Неизвестно")
        currency = QComboBox()
        currency.setObjectName("expenseCurrency")
        currency.addItems(["SEK", "EUR", "NOK", "DKK", "USD", "GBP", "CHF", "PLN"])
        currency.addItem(currency_label(None))
        currency_fields = {**parsed_fields, **document}
        currency_hint = None
        if (not document or (document.get("verification_status") != "confirmed"
                             and not existing_allocations and not local_conflict_payload)):
            if currency_fields.get("currency_code") in (None, "", "UNKNOWN") and source_paths:
                apply_invoice_currency(currency_fields, source_paths)
            currency_hint = review_currency(currency_fields, cached_invoices(self))
        code = currency_hint[0] if currency_hint else currency_fields.get("currency_code", "SEK")
        currency.setCurrentText(code if code and currency.findText(code) >= 0 else currency_label(None))
        single_object = ObjectPickerComboBox()
        single_object.setObjectName("expenseObject")
        selected_object = "unselected" if document else None
        if len(existing_allocations) == 1:
            selected_object = existing_allocations[0].get("object_id")
            if selected_object is None:
                selected_object = "company"
        objects = self._expense_assignment_objects()
        self._expense_object_choices(single_object, selected_object, objects=objects)
        object_combos = [single_object]
        archive_toggle = QCheckBox("Показать архивные")
        archive_toggle.setObjectName("expenseShowArchivedObjects")
        def refresh_object_combos():
            for combo in object_combos:
                if sip.isdeleted(combo):
                    continue
                self._expense_object_choices(
                    combo, combo.currentData(), archive_toggle.isChecked(), objects=objects,
                )
        archive_toggle.toggled.connect(refresh_object_combos)
        comment = QLineEdit(str(document.get("document_comment") or parsed_fields.get("document_comment") or ""))
        comment.setObjectName("expenseComment")
        status = QComboBox()
        status.setObjectName("expenseVerificationStatus")
        for label, value in (
            ("Черновик", "draft"),
            ("Требует проверки", "requires_review"),
            ("Подтверждён", "confirmed"),
        ):
            status.addItem(label, value)
        status_index = status.findData(str(document.get("verification_status") or "requires_review"))
        status.setCurrentIndex(max(0, status_index))
        if assignment_only:
            status.setEnabled(False)
            status.setToolTip("Изменение назначения не меняет состояние проверки или подтверждения.")

        form.addRow("Поставщик:", supplier)
        form.addRow("Дата:", document_date)
        if not object_cost:
            form.addRow("Срок оплаты:", due_date_input)
            form.addRow(due_date_reviewed)
        amount_row = QHBoxLayout()
        amount_row.addWidget(QLabel("Сумма с НДС:"))
        amount_row.addWidget(gross_amount)
        amount_row.addWidget(QLabel("Валюта:"))
        amount_row.addWidget(currency)
        form.addRow(amount_row)
        if currency_hint:
            currency_note = QLabel(currency_hint[1])
            currency_note.setWordWrap(True)
            form.addRow(currency_note)
            currency.currentTextChanged.connect(
                lambda text: currency_note.setVisible(text == currency_label(currency_hint[0])))
        form.addRow("НДС (moms):", vat_amount)
        form.addRow("Сумма без НДС:", net_preview)
        form.addRow("Объект:", single_object)
        single_category = QComboBox()
        single_category.setObjectName("expenseSingleCategory")
        single_category.addItems(EXPENSE_CATEGORIES)
        single_category.setCurrentText(CATEGORY_UNCLASSIFIED)
        single_note = QLineEdit()
        single_note.setObjectName("expenseSingleAllocationNote")
        category_context = existing_allocations[0] if len(existing_allocations) == 1 else parsed_fields
        suggested_category = str(category_context.get("expense_category") or "").strip()
        suggested_source = category_context.get("expense_category_source")
        category_evidence = str(category_context.get("expense_category_evidence") or "").strip()
        if len(existing_allocations) == 1:
            category_value, _category_source = confirmed_expense_category(
                existing_allocations[0].get("expense_category"),
                existing_allocations[0].get("expense_category_source"),
            )
            single_category.setCurrentText(category_value)
            single_note.setText(str(existing_allocations[0].get("note") or ""))
        single_category_evidence = QLabel()
        single_category_evidence.setObjectName("expenseCategoryEvidence")
        single_category_evidence.setWordWrap(True)

        def update_single_category_evidence(*_):
            current_category = single_category.currentText()
            if current_category != CATEGORY_UNCLASSIFIED:
                original_category, original_source = confirmed_expense_category(
                    category_context.get("expense_category"),
                    category_context.get("expense_category_source"),
                )
                if original_source == "user" and current_category == original_category:
                    single_category_evidence.setText(
                        "Категория подтверждена пользователем; основание: "
                        + (category_evidence or "явный выбор пользователя")
                    )
                else:
                    single_category_evidence.setText(
                        "После сохранения категория будет подтверждена вашим явным выбором."
                    )
                return
            if (suggested_category in EXPENSE_CATEGORIES[:-1]
                    and suggested_source in {"suggested", "recognized"}):
                single_category_evidence.setText(
                    f"Предложение: {suggested_category}; основание: "
                    f"{category_evidence or 'не указано'}. Выберите вручную для подтверждения."
                )
            else:
                single_category_evidence.setText(
                    "Не классифицировано. Выберите категорию по содержанию этой части."
                )

        single_category.currentTextChanged.connect(update_single_category_evidence)
        update_single_category_evidence()
        form.addRow("Категория части:", single_category)
        form.addRow("", single_category_evidence)
        form.addRow("Пояснение части:", single_note)
        form.addRow(archive_toggle)
        form.addRow("Комментарий:", comment)
        form.addRow("Статус:", status)
        recognition_label = QLabel(recognition_message or "Распознавание не запускалось; значения можно ввести вручную.")
        recognition_label.setWordWrap(True)
        form.addRow("Распознавание:", recognition_label)

        split_check = QCheckBox("Разделить по объектам")
        split_check.setObjectName("expenseSplitByObjects")
        split_table = QTableWidget(0, 5)
        split_table.setObjectName("expenseAllocations")
        split_table.setHorizontalHeaderLabels([
            "Объект / фирма", "Сумма с НДС", "НДС", "Категория", "Пояснение",
        ])
        split_table.setVisible(False)
        split_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        split_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        split_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        split_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        split_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        distribution_total = QLabel("Распределено: 0.00; осталось: —")
        distribution_note = QLabel(
            "НДС в частях указывается вручную. Неизвестный НДС не распределяется пропорционально."
        )
        distribution_note.setWordWrap(True)
        allocation_buttons = QHBoxLayout()
        add_allocation = QPushButton("Добавить строку")
        add_allocation.setObjectName("expenseAddAllocation")
        remove_allocation = QPushButton("Удалить строку")
        allocation_buttons.addWidget(add_allocation)
        allocation_buttons.addWidget(remove_allocation)
        form.addRow(split_check)
        form.addRow(split_table)
        form.addRow(distribution_total)
        form.addRow(distribution_note)
        form.addRow(allocation_buttons)

        additional_toggle = QPushButton("Дополнительно")
        additional_toggle.setCheckable(True)
        additional_fields = QFrame()
        additional_fields.setVisible(False)
        additional_layout = QFormLayout(additional_fields)
        invoice_number = QLineEdit(str(document.get("invoice_number") or parsed_fields.get("invoice_number") or ""))
        additional_layout.addRow("Номер документа:", invoice_number)
        additional_toggle.toggled.connect(additional_fields.setVisible)
        form.addRow(additional_toggle)
        form.addRow(additional_fields)
        if assignment_only:
            for widget in (
                supplier, document_date, due_date_input, due_date_reviewed,
                gross_amount, vat_amount, currency, comment, invoice_number,
                single_category, single_category_evidence, single_note, status, additional_toggle,
            ):
                widget.setEnabled(False)

        def append_allocation(object_id, allocated_gross, allocated_vat, original=None):
            original = dict(original or {})
            row = split_table.rowCount()
            split_table.insertRow(row)
            object_combo = ObjectPickerComboBox()
            self._expense_object_choices(
                object_combo, object_id, archive_toggle.isChecked(), objects=objects,
            )
            object_combos.append(object_combo)
            split_table.setCellWidget(row, 0, object_combo)
            split_table.setItem(row, 1, QTableWidgetItem(str(allocated_gross or "")))
            split_table.item(row, 1).setData(Qt.ItemDataRole.UserRole, original)
            split_table.setItem(row, 2, QTableWidgetItem(str(allocated_vat) if allocated_vat is not None else ""))
            category_value, category_source = confirmed_expense_category(
                original.get("expense_category"), original.get("expense_category_source"),
            )
            category_combo = QComboBox()
            category_combo.setObjectName("expenseAllocationCategory")
            category_combo.addItems(EXPENSE_CATEGORIES)
            category_combo.setCurrentText(CATEGORY_UNCLASSIFIED)
            category_combo.setCurrentText(category_value)
            category_combo.setEnabled(not assignment_only)
            if category_source == "user":
                category_combo.setToolTip(
                    "Категория подтверждена пользователем; основание: "
                    + (str(original.get("expense_category_evidence") or "явный выбор пользователя"))
                )
            else:
                suggested = str(original.get("expense_category") or "").strip()
                evidence = str(original.get("expense_category_evidence") or "").strip()
                if suggested and original.get("expense_category_source") in {"suggested", "recognized"}:
                    category_combo.setToolTip(
                        f"Предложение: {suggested}; основание: {evidence or 'не указано'}. "
                        "Выберите категорию вручную для подтверждения."
                    )
                else:
                    category_combo.setToolTip(
                        "Категория не подтверждена. Выберите значение по содержанию этой части."
                    )
            split_table.setCellWidget(row, 3, category_combo)
            note_input = QLineEdit(str(original.get("note") or ""))
            note_input.setObjectName("expenseAllocationNote")
            note_input.setEnabled(not assignment_only)
            split_table.setCellWidget(row, 4, note_input)

        def update_net_preview(*_):
            gross = parse_decimal(gross_amount.text())
            vat = parse_decimal(vat_amount.text())
            original_unchanged = (
                gross == parse_decimal(document.get("gross_amount"))
                and vat == parse_decimal(document.get("vat_amount")))
            known_net = parse_decimal(document.get("net_amount")) if original_unchanged else None
            net_preview.setText(
                f"{known_net if known_net is not None else gross - vat:,.2f} {currency.currentText()}"
                if gross is not None and vat is not None else "Неизвестно"
            )
            if not split_check.isChecked():
                allocated = (
                    gross if single_object.currentData() != "unselected" else Decimal(0)
                ) if gross is not None else Decimal(0)
            else:
                allocated = Decimal(0)
                for row in range(split_table.rowCount()):
                    allocated += parse_decimal(split_table.item(row, 1).text() if split_table.item(row, 1) else "") or Decimal(0)
            remaining = gross - allocated if gross is not None else None
            distribution_total.setText(
                f"Распределено: {allocated:,.2f} {currency.currentText()}; "
                f"осталось: {f'{remaining:,.2f} {currency.currentText()}' if remaining is not None else 'неизвестно'}"
            )

        def set_split(enabled):
            if not enabled and split_table.rowCount() > 1:
                split_check.blockSignals(True)
                split_check.setChecked(True)
                split_check.blockSignals(False)
                QMessageBox.warning(
                    dialog, "Распределение",
                    "Нельзя свернуть несколько частей в одну без потери распределения. "
                    "Удалите лишние строки вручную.",
                )
                return
            if enabled and split_table.rowCount() == 0:
                if existing_allocations:
                    for allocation in existing_allocations:
                        selected = allocation.get("object_id")
                        if selected is None and allocation.get("company_expense"):
                            selected = "company"
                        append_allocation(selected, allocation.get("gross_amount"), allocation.get("vat_amount"), allocation)
                else:
                    selected = single_object.currentData()
                    category_value = single_category.currentText()
                    append_allocation(selected, gross_amount.text(), vat_amount.text(), {
                        "expense_category": category_value,
                        "expense_category_source": (
                            "user" if category_value != CATEGORY_UNCLASSIFIED else "unclassified"
                        ),
                        "expense_category_evidence": (
                            "Явный выбор пользователя"
                            if category_value != CATEGORY_UNCLASSIFIED else ""
                        ),
                        "note": single_note.text().strip(),
                    })
            if not enabled and split_table.rowCount() == 1:
                category_combo = split_table.cellWidget(0, 3)
                note_input = split_table.cellWidget(0, 4)
                single_category.setCurrentText(category_combo.currentText())
                single_note.setText(note_input.text())
            split_table.setVisible(enabled)
            single_object.setVisible(not enabled)
            single_category.setVisible(not enabled)
            single_category_evidence.setVisible(not enabled)
            single_note.setVisible(not enabled)
            add_allocation.setVisible(enabled)
            remove_allocation.setVisible(enabled)
            update_net_preview()

        split_check.toggled.connect(set_split)
        add_allocation.clicked.connect(lambda: (append_allocation(None, "0.00", ""), update_net_preview()))
        remove_allocation.clicked.connect(lambda: (split_table.removeRow(split_table.currentRow()) if split_table.currentRow() >= 0 else None, update_net_preview()))
        split_table.itemChanged.connect(update_net_preview)
        for widget in (gross_amount, vat_amount):
            widget.textChanged.connect(update_net_preview)
        currency.currentTextChanged.connect(update_net_preview)

        if len(existing_allocations) > 1:
            split_check.setChecked(True)
        update_net_preview()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            "Сохранить назначение" if assignment_only else "Сохранить документ"
        )
        def accept_due_date():
            if object_cost:
                dialog.accept()
                return
            if non_invoice_type and not object_cost and status.currentData() == "confirmed":
                QMessageBox.warning(
                    dialog, "Тип документа",
                    "Подтверждение заказа нельзя подтвердить как расход. Загрузите фактуру или чек."
                    if non_invoice_type == "order_confirmation"
                    else "Решение о транспортном налоге нельзя подтвердить как фактуру.",
                )
                return
            candidate = due_date_edit(due_fields, due_date_input.text(), due_date_reviewed.isChecked())
            if candidate["due_date"]:
                format_errors = due_date_issues({"due_date": candidate["due_date"], "due_date_kind": "manual"})
                if format_errors:
                    QMessageBox.warning(dialog, "Срок оплаты", " ".join(format_errors))
                    return
            date_errors = due_date_issues(candidate)
            if status.currentData() == "confirmed" and date_errors and not object_cost:
                QMessageBox.warning(dialog, "Срок оплаты", " ".join(date_errors))
                return
            dialog.accept()

        buttons.accepted.connect(accept_due_date)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        bcm_strip = SmartReportApp._bcm_review_strip(self, {**parsed_fields, **document}, {} if local_conflict_payload else server_document,
                                           source_paths or document.get("local_attachment_paths") or [], dialog)
        if bcm_strip is not None:
            form.insertRow(0, bcm_strip)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False

        due_values = {} if object_cost else due_date_edit(due_fields, due_date_input.text(), due_date_reviewed.isChecked())
        date_errors = due_date_issues(due_values)
        format_errors = due_date_issues({"due_date": due_values.get("due_date"), "due_date_kind": "manual"})
        if not object_cost and (format_errors or status.currentData() == "confirmed" and date_errors):
            QMessageBox.warning(self, "Срок оплаты", " ".join(date_errors))
            return False
        gross = parse_decimal(gross_amount.text())
        vat = parse_decimal(vat_amount.text())
        if gross_amount.text().strip() and gross is None:
            QMessageBox.warning(self, "Расход", "Проверьте сумму с НДС.")
            return False
        if vat_amount.text().strip() and vat is None:
            QMessageBox.warning(self, "Расход", "Проверьте сумму НДС.")
            return False
        allocations = []
        def category_fields(category_combo, note_input, original=None):
            selected_category = category_combo.currentText()
            category_value, category_source = confirmed_expense_category(
                selected_category,
                "user" if selected_category != CATEGORY_UNCLASSIFIED else "unclassified",
            )
            original = original or {}
            old_category, old_source = confirmed_expense_category(
                original.get("expense_category"), original.get("expense_category_source"),
            )
            evidence = ""
            if category_source == "user":
                evidence = (
                    str(original.get("expense_category_evidence") or "").strip()
                    if category_value == old_category and old_source == category_source
                    else "Явный выбор пользователя"
                )
            return {
                "expense_category": category_value,
                "expense_category_source": category_source,
                "expense_category_evidence": evidence,
                "note": note_input.text().strip(),
            }

        if split_check.isChecked():
            for row in range(split_table.rowCount()):
                object_combo = split_table.cellWidget(row, 0)
                row_gross = parse_decimal(split_table.item(row, 1).text() if split_table.item(row, 1) else "")
                row_vat_text = split_table.item(row, 2).text() if split_table.item(row, 2) else ""
                row_vat = parse_decimal(row_vat_text)
                if row_gross is None or row_gross == 0:
                    continue
                if row_vat_text.strip() and row_vat is None:
                    QMessageBox.warning(self, "Распределение", f"Проверьте НДС в строке {row + 1}.")
                    return False
                selected = object_combo.currentData()
                if selected == "unselected":
                    QMessageBox.warning(self, "Распределение", f"Выберите объект в строке {row + 1}.")
                    return False
                allocations.append({
                    "object_id": None if selected == "company" else selected,
                    "gross_amount": decimal_text(row_gross),
                    "vat_amount": decimal_text(row_vat),
                    **category_fields(
                        split_table.cellWidget(row, 3),
                        split_table.cellWidget(row, 4),
                        split_table.item(row, 1).data(Qt.ItemDataRole.UserRole),
                    ),
                })
                old_part = split_table.item(row, 1).data(Qt.ItemDataRole.UserRole)
                if (old_part and row_gross == parse_decimal(old_part.get("gross_amount"))
                        and row_vat == parse_decimal(old_part.get("vat_amount"))):
                    for key in ("net_amount", "rounding_amount"):
                        if old_part.get(key) is not None:
                            allocations[-1][key] = old_part[key]
        elif gross is not None:
            selected = single_object.currentData()
            if selected != "unselected":
                allocations.append({
                    "object_id": None if selected == "company" else selected,
                    "gross_amount": decimal_text(gross),
                    "vat_amount": decimal_text(vat),
                    **category_fields(
                        single_category,
                        single_note,
                        existing_allocations[0] if len(existing_allocations) == 1 else None,
                    ),
                })

        legacy_category = str(
            document.get("expense_category") or parsed_fields.get("expense_category") or ""
        ).strip()
        if legacy_category.casefold() == "квитанция перевода":
            document_category = legacy_category
        elif len(allocations) == 1:
            document_category = allocations[0]["expense_category"]
        else:
            document_category = CATEGORY_UNCLASSIFIED
        payload = {
            "client_id": client_id,
            **due_values,
            "supplier_name": supplier.text().strip(),
            "document_date": document_date.text(),
            "currency_code": "UNKNOWN" if currency.currentText() == currency_label(None) else currency.currentText(),
            "net_amount": decimal_text(gross - vat) if gross is not None and vat is not None else None,
            "vat_amount": decimal_text(vat),
            "gross_amount": decimal_text(gross),
            "expense_category": document_category,
            "document_comment": comment.text().strip(),
            "invoice_number": invoice_number.text().strip(),
            "document_type": document.get("document_type") or parsed_fields.get("document_type") or "manual",
            "usage": document.get("usage"),
            "verification_status": (
                document.get("verification_status") or "requires_review"
                if assignment_only else status.currentData()
            ),
            "allocations": allocations,
        }
        if object_cost:
            payload["cost_operation_id"] = uuid.uuid4().hex
        if (gross == parse_decimal(document.get("gross_amount"))
                and vat == parse_decimal(document.get("vat_amount"))):
            for key in ("net_amount", "rounding_amount"):
                if document.get(key) is not None:
                    payload[key] = document[key]
            if len(allocations) == 1 and len(existing_allocations) == 1:
                old_part = existing_allocations[0]
                if (parse_decimal(allocations[0]["gross_amount"]) == parse_decimal(old_part.get("gross_amount"))
                        and parse_decimal(allocations[0]["vat_amount"]) == parse_decimal(old_part.get("vat_amount"))):
                    for key in ("net_amount", "rounding_amount"):
                        if old_part.get(key) is not None:
                            allocations[0][key] = old_part[key]
        known_hashes = [item["sha256"] for item in document.get("attachments") or [] if item.get("sha256")]
        if known_hashes:
            payload["required_attachment_sha256"] = known_hashes
        if "raw_text" in parsed_fields:
            payload["recognized_text"] = str(parsed_fields.get("raw_text") or "")
        elif "recognized_text" in document:
            payload["recognized_text"] = str(document.get("recognized_text") or "")
        staged_paths = []
        try:
            if source_paths:
                staged_paths = self._store_expense_originals(source_paths, client_id)
            existing_server_id = server_document.get("server_document_id") or document.get("server_document_id")
            if existing_server_id is None and isinstance(server_document.get("id"), int):
                existing_server_id = int(server_document["id"])
            self.queue_expense_document_operation(
                client_id,
                "upsert",
                payload,
                server_document_id=existing_server_id,
                server_version=server_document.get("server_version") or server_document.get("sync_version"),
                attachment_paths=staged_paths if source_paths else document.get("local_attachment_paths"),
            )
        except Exception as error:
            for path in staged_paths:
                Path(path).unlink(missing_ok=True)
            QMessageBox.warning(self, "Расход", f"Документ не поставлен в очередь: {error}")
            return False
        self._selected_expense_identity = ("expense-client", str(client_id))
        self._selected_expense_document_snapshot = {
            **payload, "client_id": str(client_id),
        }
        self.load_expense_documents()
        self.background_sync_with_cloud()
        if self._offer_hidden_expense_document(
            payload, "Документ сохранён и поставлен в очередь синхронизации.",
        ):
            QMessageBox.information(self, "Расход", "Документ сохранён и поставлен в очередь синхронизации.")
        return True

    def open_manual_document_dialog(self, *_):
        self.load_expense_document_filters()
        self._expense_document_review_dialog(
            document=None,
            parsed_fields={"currency_code": "SEK", "document_type": "manual"},
            recognition_message="Распознавание не запускалось; заполните поля вручную.",
        )

    def upload_expense_document(self, *_):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Добавить один или несколько файлов документа", "",
            "Документы и фотографии (*.pdf *.png *.jpg *.jpeg *.tif *.tiff *.bmp)",
        )
        if not paths:
            return
        groups = [[path] for path in paths]
        if len(paths) > 1:
            mode, accepted = QInputDialog.getItem(
                self, "Загрузка фактур", "Как обработать выбранные файлы?",
                ["Отдельная фактура для каждого файла", "Страницы одной фактуры"], 0, False,
            )
            if not accepted:
                return
            if mode == "Страницы одной фактуры":
                groups = [paths]
        for group in groups:
            self._upload_expense_document_paths(group)

    def _upload_expense_document_paths(self, paths):
        started = time.monotonic()
        try:
            incoming_hashes = [sha256_file(path) for path in paths]
            incoming_sizes = {Path(path).stat().st_size for path in paths}
            if len(set(incoming_hashes)) != len(incoming_hashes):
                QMessageBox.warning(self, "Повторный оригинал", "Один и тот же файл выбран несколько раз. Уберите повторные копии.")
                return
            documents, _online = self._expense_document_snapshot(fresh=True)
            for document in documents:
                known_hashes = {item.get("sha256") for item in document.get("attachments") or [] if item.get("sha256")}
                for local_path in document.get("local_attachment_paths") or []:
                    if Path(local_path).is_file() and Path(local_path).stat().st_size in incoming_sizes:
                        known_hashes.add(sha256_file(local_path))
                if known_hashes.intersection(incoming_hashes):
                    self._open_existing_expense_document(document)
                    return
        except OSError as error:
            QMessageBox.warning(self, "Оригинал недоступен", str(error))
            return
        from expense_documents import extract_local_document

        checked = time.monotonic()
        extractions = []
        errors = []
        for path in paths:
            try:
                extractions.append((path, extract_local_document(path)))
            except Exception as error:
                errors.append(f"{Path(path).name}: {error}")
        text_parts = [
            f"--- {Path(path).name} ---\n{extraction.text}"
            for path, extraction in extractions if extraction.text.strip()
        ]
        combined_text = "\n\n".join(text_parts)
        source_indices = {str(path): index for index, path in enumerate(paths)}
        structured_pages = [
            {"source": Path(path).name, "page": page + 1, "text": page_text,
             "attachment_index": source_indices[str(path)],
             "elements": extraction.page_elements[page] if extraction.page_elements else []}
            for path, extraction in extractions
            for page, page_text in enumerate(extraction.pages or (extraction.text,))
        ]
        extracted = time.monotonic()
        parsed = parse_invoice_pages(structured_pages) if combined_text else {
            "supplier_name": "", "document_date": None, "gross_amount": None,
            "vat_amount": None, "currency_code": "SEK", "document_type": "manual",
            "document_comment": "", "raw_text": "",
        }
        logging.info("Expense upload: duplicate check %.2fs, text/OCR %.2fs, fields %.2fs, files %d",
                     checked-started, extracted-checked, time.monotonic()-extracted, len(paths))
        if errors:
            recognition_message = "Распознавание выполнено не для всех файлов: " + "; ".join(errors)
            parsed["review_reasons"] = [*parsed.get("review_reasons", []), *errors]
        elif combined_text:
            methods = sorted({extraction.method for _, extraction in extractions})
            recognition_message = f"Распознавание выполнено: {', '.join(methods)}. Проверьте и при необходимости исправьте поля."
        else:
            recognition_message = "Распознавание не выполнено; оригинал будет сохранён, заполните поля вручную."
        parsed["raw_text"] = combined_text
        apply_invoice_currency(parsed, paths)
        from incoming_documents import enabled as incoming_enabled
        if (len(paths) == 1 and Path(paths[0]).suffix.casefold() == ".pdf"
                and parsed.get("document_type", "invoice") not in ("invoice", "receipt", "credit_note")
                and incoming_enabled()):
            self.open_incoming_documents()
            viewer = getattr(self, "_incoming_viewer", None)
            if viewer is None:
                return
            if not viewer.keep_unsaved():
                return
            try:
                content = Path(paths[0]).read_bytes()
                viewer.store.add_pdf(content, Path(paths[0]).name, {
                    "fields": parsed, "state": "requires_review",
                    "methods": [extraction.method for _, extraction in extractions], "errors": errors})
                document_id = viewer.store.conn.execute(
                    "SELECT id FROM documents WHERE sha256=?", (hashlib.sha256(content).hexdigest(),)).fetchone()[0]
                viewer.reload_documents()
                viewer.selector.setCurrentIndex(viewer.selector.findData(document_id))
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                QMessageBox.warning(self, "Документ не открыт", str(error))
            return
        from invoice_processing import reconcile_invoice_orders
        reconcile_invoice_orders(structured_pages, parsed)
        from expense_highlight import preview_pages
        parsed["_highlight_pages"] = [
            page for path, extraction in extractions
            for page in preview_pages(extraction, source_indices[str(path)])
        ]
        if parsed["order_proposal_warnings"]:
            recognition_message += " " + "; ".join(parsed["order_proposal_warnings"])
        self._expense_document_review_dialog(
            document=None, source_paths=paths, parsed_fields=parsed,
            recognition_message=recognition_message,
        )

    def calculate_allocation_vat(self, table):
        document = self._selected_expense_document(table)
        if not document:
            return
        identifier = document.get("server_document_id") or document.get("id")
        if not isinstance(identifier, int) or document.get("sync_state") in {"pending", "conflict"}:
            QMessageBox.information(self, "НДС частей", "Сначала завершите синхронизацию документа и разрешите конфликты.")
            return
        if QMessageBox.question(self, "НДС частей", "Рассчитать НДС по ставкам исходных позиций? Итоги будут сохранены только при полном совпадении с фактурой.") != QMessageBox.StandardButton.Yes:
            return
        try:
            request_expense_api("POST", f"/api/expense-documents/{identifier}/allocation-vat",
                                json={"expected_version": document.get("server_version") or document.get("sync_version")})
            self._invalidate_expense_reads()
            self.load_expense_documents()
            self.load_object_expense_overview()
            QMessageBox.information(self, "НДС частей", "НДС и суммы с НДС сохранены; сумма НДС частей совпадает с фактурой.")
        except Exception as error:
            QMessageBox.warning(self, "НДС частей", str(error))

    def reprocess_selected_document(self, *_):
        document = self._selected_expense_document(self.table_supplier_documents)
        if not document:
            return
        if (document.get("document_type") == "receipt" and document.get("allocation_basis") == "net"
                and document.get("usage") != "object_cost" and document.get("verification_status") != "confirmed"
                and not document.get("local_conflict_payload") and document.get("sync_state") != "conflict"):
            return self._review_net_invoice(document, [], {}, recognize_receipt=True)
        identifier = document.get("server_document_id") or document.get("id")
        if not isinstance(identifier, int):
            QMessageBox.information(self, "Распознавание", "Сначала синхронизируйте локальный черновик.")
            return
        if QMessageBox.question(self, "Распознавание", "Повторно определить поля из сохранённого оригинала? Проверьте результат перед подтверждением.") != QMessageBox.StandardButton.Yes:
            return
        try:
            version = document.get("server_version") or document.get("sync_version")
            if len(document.get("attachments") or []) > 1:
                result = request_expense_api("POST", f"/api/expense-documents/{identifier}/split",
                                             json={"expected_version": version})
                identifiers = result["children"]
            else:
                identifiers = [identifier]
            for selected_id in identifiers:
                expected_version = version
                if len(document.get("attachments") or []) > 1 or expected_version is None:
                    current = request_expense_api("GET", f"/api/expense-documents/{selected_id}")["document"]
                    expected_version = current["sync_version"]
                started = time.monotonic()
                request_expense_api("POST", f"/api/expense-documents/{selected_id}/recognize",
                                    json={"expected_version": expected_version, "replace_fields": True})
                logging.info("Expense recognition server request %.2fs", time.monotonic()-started)
            self._invalidate_expense_reads()
            self.load_expense_documents()
        except Exception as error:
            QMessageBox.warning(self, "Распознавание", str(error))

    def _selected_expense_document(self, table, notify=True):
        row = table.currentRow()
        item = table.item(row, 0) if row >= 0 else None
        document = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(document, dict):
            if notify:
                QMessageBox.information(self, "Расход", "Выберите документ.")
            return None
        return document

    @staticmethod
    def _expense_document_prefers_incoming_review(document):
        """Net-фактура общего реестра ведётся своей карточкой: перенос из входящих
        не умеет распределение без НДС, и сервер отклонит его подтверждение."""
        if document.get("incoming_document_id") is None:
            return False
        if document.get("usage") == "object_cost":
            return True
        return not (isinstance(document.get("id"), int)
                    and document.get("allocation_basis") == "net")

    def review_selected_document(self, *_):
        document = self._selected_expense_document(self.table_supplier_documents)
        if document:
            if SmartReportApp._expense_document_prefers_incoming_review(document):
                SmartReportApp._open_incoming_expense_review(self, document)
            else:
                self._expense_document_review_dialog(document=document)

    def _open_incoming_expense_review(self, document):
        if document.get("sync_state") == "conflict":
            try:
                self.refresh_incoming_register()
            except (OSError, ValueError, RuntimeError) as error:
                QMessageBox.warning(self, "Распределение не обновлено", str(error))
                return
        self.open_incoming_documents(document["incoming_document_id"])

    def review_selected_object_expense(self, *_):
        document = self._selected_expense_document(self.object_expenses_table)
        if document:
            self._expense_document_review_dialog(document=document)

    def _delete_expense_document(self, document):
        client_id = str(document.get("client_id") or "")
        if not client_id:
            QMessageBox.warning(self, "Расход", "У документа отсутствует постоянный client_id.")
            return False
        confirmation = QMessageBox.question(
            self, "Удаление расхода",
            "Пометить документ удалённым во всех клиентах? Его синхронизированное удаление нельзя отменить.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmation != QMessageBox.StandardButton.Yes:
            return False
        server_id = document.get("server_document_id")
        if server_id is None and isinstance(document.get("id"), int):
            server_id = int(document["id"])
        self.queue_expense_document_operation(
            client_id, "delete", {"client_id": client_id},
            server_document_id=server_id,
            server_version=document.get("server_version") or document.get("sync_version"),
            attachment_paths=None,
        )
        self.load_expense_documents()
        self.load_object_expense_overview()
        self.background_sync_with_cloud()
        return True

    def delete_selected_expense_document(self, *_):
        document = self._selected_expense_document(self.table_supplier_documents)
        if document:
            self._delete_expense_document(document)

    def delete_selected_object_expense(self, *_):
        document = self._selected_expense_document(self.object_expenses_table)
        if document:
            self._delete_expense_document(document)

    def open_selected_document_original(self, *_):
        document = self._selected_expense_document(self.table_supplier_documents)
        if document:
            incoming_id = document.get("incoming_document_id")
            if incoming_id is not None and self._expense_register_status_key(document) != "accounted":
                self.open_incoming_documents(incoming_id)
            else:
                self._open_expense_document_original(document)

    def open_selected_object_expense_original(self, *_):
        document = self._selected_expense_document(self.object_expenses_table)
        if document:
            self._open_expense_document_original(document)

    def _expense_original_archive_button(self, table):
        button = QPushButton("Скачать копии (ZIP)")
        button.setToolTip(
            "Оригиналы всех документов в текущей выборке. Файл может содержать позиции других объектов."
        )
        button.clicked.connect(lambda: self._save_visible_expense_originals(table))
        return button

    def _save_selected_expense_original(self, table):
        document = self._selected_expense_document(table)
        if document:
            self._save_expense_originals([document], archive=False)

    def _save_visible_expense_originals(self, table):
        documents = {}
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item is None or table.isRowHidden(row):
                continue
            document = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(document, dict):
                identity = self._expense_document_identity(document)
                if identity is not None:
                    documents.setdefault(identity, document)
        if not documents:
            QMessageBox.information(self, "Копии расходов", "В текущей выборке нет документов.")
            return
        self._save_expense_originals(list(documents.values()), archive=True)

    def _save_expense_originals(self, documents, *, archive):
        from PyQt6.QtCore import QStandardPaths
        from PyQt6.QtWidgets import QProgressDialog
        from expense_original_export import build_original_export, save_original_copy

        title = "Копии расходов"
        with tempfile.TemporaryDirectory(prefix="sr-expense-copies-") as directory:
            loop = QEventLoop()
            result = []
            progress = QProgressDialog("Готовим копии оригиналов…", "", 0, 0, self)
            progress.setWindowTitle(title)
            progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
            progress.setCancelButton(None)
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            task = ObjectPackageTask(
                0, lambda report: build_original_export(
                    documents, directory, self._download_object_report_originals,
                    archive=archive, progress=report,
                ),
            )

            def completed(_request_id, export, error):
                result.append((export, error))
                loop.quit()

            task.signals.progress.connect(lambda _request_id, message: progress.setLabelText(message))
            task.signals.completed.connect(completed)
            progress.show()
            QThreadPool.globalInstance().start(task)
            loop.exec()
            progress.close()
            progress.deleteLater()
            if not result:
                return
            export, error = result[0]
            if error:
                QMessageBox.warning(self, title, f"Подготовить копии не удалось.\n{error}")
                return
            source, filename, count, missing = export
            missing_text = ""
            if missing:
                missing_text = f"Недоступны все или часть оригиналов у {len(missing)} документов.\n"
                missing_text += "\n".join(missing[:8])
                if len(missing) > 8:
                    missing_text += f"\nЕщё документов: {len(missing) - 8}."
            if not count:
                QMessageBox.warning(self, title, missing_text or "В выборке нет доступных оригиналов.")
                return
            if missing_text:
                QMessageBox.warning(self, title, "Будут сохранены доступные копии.\n" + missing_text)
            downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
            extension = Path(filename).suffix
            filters = "Архив ZIP (*.zip)" if extension.lower() == ".zip" else "Все файлы (*)"
            filename, _ = QFileDialog.getSaveFileName(
                self, "Сохранить копии расходов" if extension == ".zip" else "Сохранить копию расхода",
                str(Path(downloads) / filename), filters,
            )
            if not filename:
                return
            target = Path(filename)
            if extension and not target.suffix:
                target = target.with_suffix(extension)
                if target.exists() and QMessageBox.question(
                    self, title, f"Заменить существующий файл «{target.name}»?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                ) != QMessageBox.StandardButton.Yes:
                    return
            try:
                save_original_copy(source, target)
            except (OSError, ValueError) as error:
                QMessageBox.warning(self, title, f"Сохранить копии не удалось.\n{error}")
                return
        self.statusBar().showMessage(f"Сохранено файлов: {count} · {target}", 12000)

    def _expense_document_original_paths(self, document):
        local_paths = document.get("local_attachment_paths") or []
        if local_paths:
            paths = [Path(path) for path in local_paths if Path(path).is_file()]
        else:
            paths = []
            attachments = document.get("attachments") or []
            if not attachments and document.get("has_original"):
                attachments = [{"id": None, "original_name": document.get("original_name")}]
            for index, attachment in enumerate(attachments):
                server_id = document.get("server_document_id") or document.get("id")
                if not isinstance(server_id, int):
                    continue
                attachment_id = attachment.get("id")
                endpoint = (
                    f"/api/expense-documents/{server_id}/attachments/{int(attachment_id)}/original"
                    if attachment_id is not None
                    else f"/api/expense-documents/{server_id}/original"
                )
                try:
                    response = requests.get(
                        f"{CLOUD_URL.rstrip('/')}{endpoint}",
                        headers=sync_headers(), timeout=30,
                    )
                    response.raise_for_status()
                    name = safe_folder_name(Path(attachment.get("original_name") or f"attachment-{index + 1}").stem)
                    suffix = Path(attachment.get("original_name") or "document.pdf").suffix or ".pdf"
                    path = Path(self._expense_temp_directory.name) / f"{document.get('client_id', server_id)}_{index + 1}_{name}{suffix}"
                    path.write_bytes(response.content)
                    paths.append(path)
                except Exception as error:
                    QMessageBox.warning(self, "Оригинал", f"Не удалось загрузить вложение: {error}")
                    return []
        return paths

    def _open_expense_document_original(self, document):
        paths = self._expense_document_original_paths(document)
        if not paths:
            QMessageBox.information(self, "Оригинал", "У документа пока нет оригиналов.")
            return
        DocumentGalleryDialog(paths, document.get("supplier_name") or "Расход", self).exec()

    def setup_invoice_tab(self):
        layout = QVBoxLayout(self.tab_invoice)
        card = QFrame()
        card.setObjectName("card")
        card_layout = QFormLayout(card)
        card_layout.setSpacing(8)

        month_start, month_end = stockholm_month_bounds(-1)
        self.inv_date_from = create_date_field(month_start)
        self.inv_date_to = create_date_field(month_end)
        
        self.inv_comp_cb = QComboBox()
        self.load_companies_into_combobox(self.inv_comp_cb)
        
        self.inv_obj_cb = QComboBox()
        self.inv_show_archived = QCheckBox("Показать архивные")
        self.inv_show_archived.setObjectName("invoice_show_archived")
        self.load_invoice_objects(self.inv_comp_cb.currentText())
        self.inv_comp_cb.currentTextChanged.connect(self.load_invoice_objects)
        self.inv_show_archived.toggled.connect(
            lambda _checked: self.load_invoice_objects(self.inv_comp_cb.currentText())
        )

        period_layout = QHBoxLayout()
        period_layout.setContentsMargins(0, 0, 0, 0)
        period_layout.addWidget(QLabel("с:"))
        period_layout.addWidget(self.inv_date_from)
        period_layout.addWidget(QLabel("по:"))
        period_layout.addWidget(self.inv_date_to)
        for offset, label, name in ((0, "Этот месяц", "invoiceThisMonth"),
                                    (-1, "Прошлый месяц", "invoiceLastMonth")):
            button = QPushButton(label)
            button.setObjectName(name)
            button.clicked.connect(lambda _checked=False, month=offset: self.set_invoice_period_month(month))
            period_layout.addWidget(button)
        project_period = QPushButton("За весь проект")
        project_period.setObjectName("invoiceWholeProject")
        project_period.clicked.connect(self.set_invoice_period_project)
        period_layout.addWidget(project_period)
        period_layout.addStretch(1)
        card_layout.addRow("Период:", period_layout)
        desktop_theme.adapt_box_layout(card, period_layout, compact_width=700)
        card_layout.addRow("Фирма:", self.inv_comp_cb)
        object_row = QHBoxLayout()
        object_row.addWidget(self.inv_obj_cb, stretch=1)
        object_row.addWidget(self.inv_show_archived)
        card_layout.addRow("Объект:", object_row)

        fast_pris_box = QHBoxLayout()
        self.fast_pris_check = QCheckBox("Фиксированная цена за объект (Fast pris)")
        desktop_theme.apply_style(self.fast_pris_check, "color: #63b3ed; font-weight: bold;")
        self.fast_pris_input = QLineEdit()
        self.fast_pris_input.setMaximumWidth(220)
        self.fast_pris_input.setPlaceholderText("Сумма без НДС (SEK)")
        self.fast_pris_input.setEnabled(False)
        self.fast_pris_check.toggled.connect(self.fast_pris_input.setEnabled)

        fast_pris_box.addWidget(self.fast_pris_check)
        fast_pris_box.addWidget(self.fast_pris_input)
        card_layout.addRow(fast_pris_box)
        self.fast_pris_saved_note = QLabel()
        self.fast_pris_saved_note.setWordWrap(True)
        card_layout.addRow(self.fast_pris_saved_note)
        self.inv_obj_cb.currentIndexChanged.connect(self._reset_fast_pris_draft)
        self.inv_date_from.dateChanged.connect(self._reset_fast_pris_draft)
        self.inv_date_to.dateChanged.connect(self._reset_fast_pris_draft)

        btn_layout = QHBoxLayout()
        gen_btn = QPushButton("Просмотр сводки и журнала")
        gen_btn.setObjectName("secondaryAction")
        gen_btn.clicked.connect(self.generate_activity_report)
        
        export_pdf_inv_btn = QPushButton("PDF по часам и поездкам")
        export_pdf_inv_btn.setObjectName("primaryAction")
        export_pdf_inv_btn.clicked.connect(self.export_invoice_to_pdf)
        next_invoice_btn = QPushButton("Документы бухгалтеру · часы, OB, поездки и расходы")
        next_invoice_btn.setObjectName("prepareNextCustomerInvoice")
        next_invoice_btn.clicked.connect(self.open_next_customer_invoice)
        invoice_actions = QHBoxLayout()
        invoice_actions.addWidget(next_invoice_btn)
        history_button = QPushButton("История выставленных счетов")
        history_button.clicked.connect(self.open_issued_invoice_history)
        invoice_actions.addWidget(history_button)
        card_layout.addRow(invoice_actions)

        confirm_hours_btn = QPushButton("Подтвердить часы")
        confirm_hours_btn.setObjectName("secondaryAction")
        confirm_hours_btn.setToolTip(
            "Зафиксировать проверенные фактические часы. Это не рассчитывает клиентскую стоимость "
            "и не отмечает счёт выставленным."
        )
        confirm_hours_btn.clicked.connect(self.confirm_period_hours)
        
        btn_layout.addWidget(gen_btn)
        btn_layout.addWidget(export_pdf_inv_btn)
        btn_layout.addWidget(confirm_hours_btn)
        card_layout.addRow(btn_layout)
        actions_menu = QMenu(card)
        for label, callback in (
            ("Сохранённые отчёты с компьютеров…", self.open_shared_reports),
            ("Разобрать архив…", self.manage_report_archive),
            ("Отметить «выставлено в счёт»", self.mark_period_as_invoiced),
            ("Снять статус «выставлено в счёт»", self.unmark_period_as_invoiced),
            ("Клиентские доплаты — отдельный отложенный разбор…",
             lambda: calculate_supplements(self)),
            ("Fast pris: работы и дополнения…", self.configure_fast_pris),
            ("Клиентские цены выбранного периода…", self.confirm_customer_prices),
            ("Применить цены справочника…", self.preview_catalog_prices),
            ("Прежние условия: предпросмотр…", self.preview_customer_terms),
            ("Прежние условия: расшифровка…", self.customer_interval_breakdown),
        ):
            action = actions_menu.addAction(label)
            action.triggered.connect(lambda _checked=False, handler=callback: handler())
        actions_button = QToolButton(card)
        actions_button.setText("Другие действия")
        actions_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        actions_button.setMenu(actions_menu)
        btn_layout.addWidget(actions_button)
        desktop_theme.adapt_box_layout(card, btn_layout, compact_width=1040)

        layout.addWidget(card)
        layout.addWidget(QLabel(
            "<b>Сводка отработанных часов за период (OB входит в общие часы):</b>"
        ))
        
        self.table_invoice = QTableWidget()
        self.table_invoice.setColumnCount(6)
        self.table_invoice.setHorizontalHeaderLabels([
            "Сотрудник", "Всего часов", "Из них OB1", "Из них OB2", "Другие OB", "Статус",
        ])
        invoice_header = self.table_invoice.horizontalHeader()
        invoice_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for column, width in {
            0: 180, 1: 100, 2: 100, 3: 100, 5: 120,
        }.items():
            self.table_invoice.setColumnWidth(column, width)
        invoice_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table_invoice.setWordWrap(True)
        self.table_invoice.setAlternatingRowColors(True)
        self.table_invoice.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table_invoice)
        self.invoice_status_note = QTextEdit()
        self.invoice_status_note.setReadOnly(True)
        self.invoice_status_note.setAcceptRichText(False)
        self.invoice_status_note.ensurePolished()
        self.invoice_status_note.setFixedHeight(
            self.invoice_status_note.fontMetrics().lineSpacing() * 6 + 24
        )
        layout.addWidget(self.invoice_status_note)

        self.invoice_summary_table = QTableWidget(8, 2)
        self.invoice_summary_table.setHorizontalHeaderLabels(["Sammanfattning", "Värde"])
        self.invoice_summary_table.verticalHeader().setVisible(False)
        self.invoice_summary_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.invoice_summary_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.invoice_summary_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.invoice_summary_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        layout.addWidget(self.invoice_summary_table)
        self.invoice_summary_note = QLabel(
            "OB-timmar ingår i arbetade timmar och läggs inte till utöver dessa."
        )
        self.invoice_summary_note.setWordWrap(True)
        layout.addWidget(self.invoice_summary_note)
        self.invoice_ob_rules_lbl = QLabel()
        self.invoice_ob_rules_lbl.setWordWrap(True)
        layout.addWidget(self.invoice_ob_rules_lbl)

    def load_invoice_objects(self, company):
        show_archived = self.inv_show_archived.isChecked()
        conn = get_db_connection()
        has_status = any(column[1] == "is_active" for column in conn.execute("PRAGMA table_info(objects)"))
        status_sql = "is_active" if has_status else "1"
        rows = conn.execute(
            f"SELECT id, name, markning, sync_id, {status_sql} AS is_active FROM objects "
            f"WHERE company = ? AND ({status_sql} = 1 OR ? = 1) ORDER BY name, id",
            (company, int(show_archived)),
        ).fetchall()
        conn.close()
        items = []
        for row in rows:
            display = f"{row['markning']} | {row['name']}" if row['markning'] else row['name']
            if not row['is_active']:
                display += " [Архив]"
            items.append((display, int(row['id']), row['sync_id']))
        if not desktop_ui.combo_items_need_refresh(self.inv_obj_cb, items):
            return
        selected_id = self.inv_obj_cb.currentData()
        blocked = self.inv_obj_cb.blockSignals(True)
        self.inv_obj_cb.clear()
        for display, object_id, sync_id in items:
            self.inv_obj_cb.addItem(display, object_id)
            self.inv_obj_cb.setItemData(self.inv_obj_cb.count() - 1, sync_id, Qt.ItemDataRole.UserRole + 1)
        selected_index = self.inv_obj_cb.findData(selected_id) if selected_id is not None else -1
        self.inv_obj_cb.setCurrentIndex(selected_index)
        self.inv_obj_cb.blockSignals(blocked)
        if selected_id is not None and selected_index < 0:
            self._clear_invoice_preview()

    def set_invoice_period_month(self, offset_months):
        if set_report_month_dates(self.inv_date_from, self.inv_date_to, offset_months):
            self._clear_invoice_preview()
            self.invoice_summary_note.setText("Период изменён. Нажмите «Просмотр сводки и журнала».")

    def set_invoice_period_project(self):
        object_id = self.inv_obj_cb.currentData()
        if object_id is None:
            QMessageBox.information(self, "Период отчёта", "Выберите объект.")
            return
        try:
            connection = get_db_connection()
            try:
                obj = connection.execute("SELECT * FROM objects WHERE id=?", (object_id,)).fetchone()
            finally:
                connection.close()
            if obj is None:
                raise ValueError("Выбранный объект больше не существует. Обновите справочник.")
            start, end = self._object_history_period(obj)
            if set_report_date_range(self.inv_date_from, self.inv_date_to, start, max(end, stockholm_today().isoformat())):
                self._clear_invoice_preview()
                self.invoice_summary_note.setText("Период изменён. Нажмите «Просмотр сводки и журнала».")
        except (sqlite3.Error, ValueError) as error:
            QMessageBox.warning(self, "Период отчёта", str(error))

    def _clear_invoice_preview(self):
        """Drop a preview that no longer matches the report filters."""
        if not hasattr(self, "invoice_summary_table"):
            return
        self._reset_fast_pris_draft()
        self.table_invoice.setRowCount(0)
        self.invoice_summary_table.clearContents()
        self.invoice_summary_note.setText("Выберите объект и нажмите «Просмотр сводки и журнала».")
        self.invoice_status_note.clear()
        self.invoice_ob_rules_lbl.clear()
        if hasattr(self, "table_dagbok"):
            self._render_dagbok_report({"journal_rows": [], "journal_segments": {}})
        self._invoice_report = None

    def setup_reporting_pages(self):
        layout = self.tab_invoice.layout()
        summary = QWidget()
        summary_layout = QVBoxLayout(summary)
        while layout.count() > 1:
            item = layout.takeAt(1)
            summary_layout.addWidget(item.widget())
        self.report_pages = QTabWidget()
        self.report_pages.setUsesScrollButtons(True)
        self.report_pages.setElideMode(Qt.TextElideMode.ElideNone)
        self.report_pages.addTab(summary, "Сводка и стоимость")
        self.report_pages.addTab(self.tab_dagbok, "Журнал работ")
        layout.addWidget(self.report_pages)

    def collect_invoice_report(self, *, selection=None, journal_only=False):
        if selection is None:
            d_from = self.inv_date_from.text().strip()
            d_to = self.inv_date_to.text().strip()
            comp = self.inv_comp_cb.currentText()
            object_id = self.inv_obj_cb.currentData()
            expected_sync_id = self.inv_obj_cb.currentData(Qt.ItemDataRole.UserRole + 1)
            is_fast_pris = self.fast_pris_check.isChecked()
            fast_pris_amount = parse_float(self.fast_pris_input.text(), 0.0) if is_fast_pris else 0.0
            allow_fast_pris_draft = True
        else:
            d_from = str(selection["date_from"]).strip()
            d_to = str(selection["date_to"]).strip()
            comp = str(selection["company"])
            object_id = int(selection["object_id"])
            expected_sync_id = selection["sync_id"]
            is_fast_pris = bool(selection.get("is_fast_pris", False))
            fast_pris_amount = float(selection.get("fast_pris_amount", 0.0)) if is_fast_pris else 0.0
            allow_fast_pris_draft = bool(selection.get("allow_fast_pris_draft", False))
        if not comp or object_id is None:
            raise ValueError("Выберите фирму и объект. Если объект исчез из справочника, выберите его заново.")
        datetime.strptime(d_from, "%Y-%m-%d")
        datetime.strptime(d_to, "%Y-%m-%d")
        if d_from > d_to:
            raise ValueError("Начало периода должно быть не позже окончания.")
        conn = get_db_connection()
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            cursor = conn.cursor()
            obj_row = cursor.execute(
                "SELECT * FROM objects WHERE id = ? AND company = ?", (object_id, comp)
            ).fetchone()
            if obj_row is None or obj_row['sync_id'] != expected_sync_id:
                raise ValueError("Выбранный объект изменился или больше не существует. Обновите справочник.")
            obj = obj_row['name']
            object_names = invoice_object_names(cursor, obj_row)
            object_placeholders = ','.join('?' for _name in object_names)
            has_ob_schema = invoice_ob_schema_present(cursor)
            journal_rows = [dict(row) for row in cursor.execute(f"""
                SELECT * FROM shifts
                WHERE company = ? AND object_name IN ({object_placeholders})
                    AND date >= ? AND date <= ?
                ORDER BY date, employee, id
            """, (comp, *object_names, d_from, d_to)).fetchall()]
            journal_segments = {
                row["sync_id"]: [dict(segment) for segment in get_ob_segments(cursor, row["sync_id"])]
                for row in journal_rows if has_ob_schema and row["entry_type"] == RECORD_TYPE_OB
            }
            if journal_only:
                return dict(object_id=object_id, sync_id=expected_sync_id, company=comp, object=obj,
                            date_from=d_from, date_to=d_to, journal_rows=journal_rows,
                            journal_segments=journal_segments)
            payroll = collect_invoice_payroll(cursor, comp, object_names, d_from, d_to, has_ob_schema)
            ob_category_hours, ob_premium_hours = (
                _collect_invoice_ob_hours(cursor, comp, object_names, d_from, d_to)
                if has_ob_schema else ({}, {})
            )
            ob_rule_descriptions = describe_category_time_ranges(
                d_from,
                d_to,
                {
                    "weekday_early_evening": "OB1",
                    "weekday_late_evening_night": "OB2",
                },
            )
            ob_join = """
                LEFT JOIN (SELECT shift_id, SUM(amount) AS segment_amount,
                                  SUM(hours) AS segment_hours, COUNT(*) AS segment_count
                           FROM ob_segments GROUP BY shift_id) ob_segment
                ON ob_segment.shift_id = shifts.sync_id
            """ if has_ob_schema else ""
            ob_amount_sql = "COALESCE(ob_segment.segment_amount, 0)" if has_ob_schema else "0"
            missing_segments_sql = (
                "COALESCE(ob_segment.segment_count, 0) = 0 "
                "OR ABS(COALESCE(ob_segment.segment_hours, 0) - shifts.hours) > 0.000001"
                if has_ob_schema else "1"
            )
            rows = cursor.execute(f'''
                SELECT employee,
                    SUM(hours),
                    SUM(CASE WHEN entry_type IN ('work', 'ob') THEN transport ELSE 0 END),
                    MAX(COALESCE(invoiced, 0)),
                    SUM(CASE WHEN entry_type = 'ob' THEN hours ELSE 0 END),
                    SUM(CASE WHEN entry_type = 'ob' THEN {ob_amount_sql} ELSE 0 END),
                    MIN(COALESCE(invoiced, 0)),
                    SUM(CASE WHEN entry_type = 'ob' AND ({missing_segments_sql}) THEN 1 ELSE 0 END)
                FROM shifts {ob_join}
                WHERE company = ? AND object_name IN ({object_placeholders}) AND date >= ? AND date <= ?
                    AND entry_type IN ('work', 'ob')
                GROUP BY employee ORDER BY employee
            ''', (comp, *object_names, d_from, d_to)).fetchall()
            warnings = []
            for row in rows:
                employee = row[0]
                categories = ob_category_hours.get(employee, {})
                premium_hours = ob_premium_hours.get(employee, 0.0)
                if (
                    row[7]
                    or sum(categories.values()) > premium_hours + 0.000001
                    or premium_hours > row[1] + 0.000001
                ):
                    ob_category_hours[employee] = None
                    warnings.append(
                        f"{employee}: OB-timmarnas fördelning kan inte verifieras; "
                        "sparade segment saknas eller är inkonsekventa."
                    )
            rows = [tuple(row[:3]) + (2 if row[3] and not row[6] else row[3],) + tuple(row[4:6]) for row in rows]
            if is_fast_pris and (not math.isfinite(fast_pris_amount) or fast_pris_amount <= 0):
                raise ValueError("Укажите положительную фиксированную цену; стоимость не рассчитана.")
            report = {
                'object_id': object_id, 'sync_id': obj_row['sync_id'], 'company': comp, 'object': obj,
                'object_names': object_names,
                'date_from': d_from, 'date_to': d_to, 'rows': rows,
                'ob_category_hours': ob_category_hours,
                'ob_premium_hours': ob_premium_hours,
                'ob_rule_descriptions': ob_rule_descriptions,
                'rate': obj_row['rate'], 'transport_rate': obj_row['transport_rate'],
                'is_fast_pris': is_fast_pris,
                'fast_pris_amount': fast_pris_amount,
                'warnings': warnings,
                'payroll': payroll,
                'journal_rows': journal_rows,
                'journal_segments': journal_segments,
            }
            scope = self._fixed_scope(report)
            draft = getattr(self, "_fast_pris_draft", {})
            report["fast_pris_extras"] = (
                draft.get("extras", {})
                if allow_fast_pris_draft and draft.get("scope") == scope else {}
            )
            return report
        finally:
            conn.close()

    @staticmethod
    def _fixed_scope(report):
        return (
            report["company"], report["sync_id"], report["date_from"], report["date_to"],
            tuple((row["sync_id"], json.dumps(signature(row), sort_keys=True))
                  for row in report["journal_rows"] if row["entry_type"] in ("work", "ob")),
        )

    def _reset_fast_pris_draft(self, *_args):
        self._fast_pris_draft = {}
        self.fast_pris_check.setChecked(False)
        self.fast_pris_input.clear()
        self.fast_pris_saved_note.clear()

    def configure_fast_pris(self):
        try:
            report = self.collect_invoice_report()
            rows = [row for row in report["journal_rows"] if row["entry_type"] in ("work", "ob")]
            if not rows:
                raise ValueError("За выбранный период нет рабочих записей.")
            if any(row["invoiced"] for row in rows):
                raise ValueError("Закрытые записи защищены. Их цены и состав Fast pris не изменены.")
            if not report["is_fast_pris"]:
                raise ValueError("Включите Fast pris и укажите фиксированную сумму.")
            dialog = QDialog(self)
            dialog.setWindowTitle("Fast pris — включённые работы и дополнения")
            dialog.resize(1000, 540)
            layout = QVBoxLayout(dialog)
            note = QLabel(
                "Без отметки — входит в фиксированную сумму. Отметка — оплачивается сверх неё "
                "по подтверждённой клиентской цене. OB — часть часов, не дополнительные часы.\n"
                "Зарплата не меняется. Выбор и сумма сохраняются при закрытии периода."
            )
            note.setWordWrap(True)
            layout.addWidget(note)
            table = QTableWidget(len(rows), 4)
            table.setHorizontalHeaderLabels(["Запись", "Работа — доп.", "OB — доп.", "Транспорт — доп."])
            table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            fields = {}
            for index, row in enumerate(rows):
                table.setItem(index, 0, QTableWidgetItem(
                    f"№{row['id']} · {row['date']} · {row['employee']} · {row['hours']:g} ч"
                ))
                fields[row["sync_id"]] = {}
                for column, key in enumerate(("base", "ob", "travel"), 1):
                    box = QCheckBox("Включено")
                    box.setObjectName(f"fixed_extra_{row['sync_id']}_{key}")
                    box.setMaximumWidth(170)
                    desktop_theme.apply_style(box,
                        "QCheckBox::indicator { width: 18px; height: 18px; border: 1px solid #a0aec0; }"
                        "QCheckBox::indicator:checked { background-color: #38a169; border: 2px solid #c6f6d5; }"
                    )
                    box.toggled.connect(lambda checked, field=box: field.setText(
                        "Дополнительно" if checked else "Включено"
                    ))
                    box.setChecked(report["fast_pris_extras"].get(row["sync_id"], {}).get(key, False))
                    box.setEnabled(key == "base" or (key == "ob" and row["entry_type"] == "ob")
                                   or (key == "travel" and bool(row["transport"])))
                    fields[row["sync_id"]][key] = box
                    table.setCellWidget(index, column, box)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            layout.addWidget(table)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            self._fast_pris_draft = {
                "scope": self._fixed_scope(report),
                "extras": {identifier: {key: box.isChecked() for key, box in boxes.items()}
                           for identifier, boxes in fields.items()},
            }
            self.generate_invoice()
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Fast pris", str(error))

    def _prepare_invoice_view(self, report):
        prepared_rows = []
        totals = {
            "hours": 0.0, "ob_categories": {},
            "work_amount": 0.0, "transport_amount": 0.0, "ob_amount": 0.0,
            "without_ob_hours": 0.0, "invoice_total": 0.0,
        }
        warnings = report.setdefault("warnings", [])

        def positive_rate(value):
            if value is None:
                return None
            value = float(value)
            return value if math.isfinite(value) and value > 0 else None

        def amount(hours, rate):
            if not hours:
                return 0.0
            if rate is None:
                return None
            return float((Decimal(str(hours)) * Decimal(str(rate))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            ))

        for row in report["rows"]:
            employee = row[0]
            hours = float(row[1] or 0.0)
            trips = float(row[2] or 0.0)
            status_code = row[3]
            categories = report["ob_category_hours"].get(employee, {})
            premium_hours = report["ob_premium_hours"].get(employee, 0.0)
            without_ob_hours = hours - premium_hours if categories is not None else None
            ob_amount = None if categories is None or premium_hours > 0 else 0.0
            other_categories = {
                category: category_hours for category, category_hours in (categories or {}).items()
                if category not in {"weekday_early_evening", "weekday_late_evening_night"}
            }
            rate = 0.0 if report["is_fast_pris"] else positive_rate(report["rate"])
            work_amount = 0.0 if report["is_fast_pris"] else amount(hours, rate)
            transport_amount = amount(trips, positive_rate(report["transport_rate"]))
            row_total = (
                work_amount + transport_amount + ob_amount
                if all(value is not None for value in (work_amount, transport_amount, ob_amount))
                else None
            )
            matching = [
                shift for shift in report.get("journal_rows", [])
                if shift["employee"] == employee and shift["entry_type"] in ("work", "ob")
            ]
            if matching:
                invoiced = [shift for shift in matching if shift["invoiced"]]
                confirmed = [shift for shift in matching
                             if shift_hours_confirmed(shift) and not shift["invoiced"]]
                if len(invoiced) == len(matching):
                    status = "Выставлен в счёт"
                elif len(invoiced) + len(confirmed) == len(matching) and confirmed:
                    status = "Часы подтверждены"
                elif invoiced or confirmed:
                    status = "Частично зафиксирован"
                else:
                    status = "В работе"
                status += (
                    f" · счёт {len(invoiced)}/{len(matching)}; "
                    f"часы {len(invoiced) + len(confirmed)}/{len(matching)} подтверждены"
                )
            else:
                status = (
                    "Частично закрыт" if status_code == 2
                    else "Выставлен" if status_code == 1
                    else "В работе"
                )
            prepared_rows.append({
                "employee": employee, "hours": hours, "rate": rate,
                "work_amount": work_amount, "transport_amount": transport_amount,
                "row_total": row_total, "status": status,
                "without_ob_hours": without_ob_hours,
                "ob1_hours": float(categories.get("weekday_early_evening", 0.0)) if categories is not None else None,
                "ob2_hours": float(categories.get("weekday_late_evening_night", 0.0)) if categories is not None else None,
                "other_ob_categories": other_categories,
                "ob_amount": ob_amount,
            })
            totals["hours"] += hours
            for key, value in (
                ("work_amount", work_amount), ("transport_amount", transport_amount),
                ("ob_amount", ob_amount), ("without_ob_hours", without_ob_hours),
            ):
                totals[key] = totals[key] + value if totals[key] is not None and value is not None else None
            for category, category_hours in (categories or {}).items():
                totals["ob_categories"][category] = (
                    totals["ob_categories"].get(category, 0.0) + category_hours
                )

        if report["is_fast_pris"]:
            totals["work_amount"] = report["fast_pris_amount"]
            totals["transport_amount"] = 0.0
            totals["invoice_total"] = report["fast_pris_amount"]
        else:
            components = (totals["work_amount"], totals["transport_amount"], totals["ob_amount"])
            totals["invoice_total"] = sum(components) if all(value is not None for value in components) else None
        totals["known_subtotal"] = (
            totals["work_amount"] + totals["transport_amount"]
            if totals["work_amount"] is not None and totals["transport_amount"] is not None else None
        )
        report["warnings"] = list(dict.fromkeys(warnings))
        report["prepared_rows"] = prepared_rows
        report["totals"] = totals
        if "journal_rows" in report:
            prepare_customer_costs(report)
            for row in prepared_rows:
                employee_shifts = [
                    shift for shift in report["journal_rows"]
                    if shift["employee"] == row["employee"] and shift["entry_type"] in ("work", "ob")
                ]
                rates = [row_prices(shift)["base"] for shift in employee_shifts]
                amounts = [money(shift["hours"], rate) for shift, rate in zip(employee_shifts, rates)]
                row["rate"] = rates[0] if rates and all(rate == rates[0] for rate in rates) else None
                row["work_amount"] = (
                    0.0 if report["is_fast_pris"] else
                    sum(amounts) if all(value is not None for value in amounts) else None
                )
                personal = dict(report, journal_rows=employee_shifts, totals={
                    "without_ob_hours": row["without_ob_hours"],
                    "ob_categories": report["ob_category_hours"].get(row["employee"]) or {},
                }, warnings=[])
                prepare_customer_costs(personal)
                row["transport_amount"] = personal["totals"]["transport_amount"]
                row["ob_amount"] = personal["totals"]["ob_amount"]
                components = (row["work_amount"], row["transport_amount"], row["ob_amount"])
                row["row_total"] = sum(components) if all(value is not None for value in components) else None
        report["warnings"] = list(dict.fromkeys(report["warnings"]))
        return report

    @classmethod
    def _invoice_summary_items(cls, report):
        totals = report["totals"]
        rule_descriptions = report.get("ob_rule_descriptions", {})
        split_known = totals["without_ob_hours"] is not None
        ob1_hours = totals["ob_categories"].get("weekday_early_evening", 0.0) if split_known else None
        ob2_hours = totals["ob_categories"].get("weekday_late_evening_night", 0.0) if split_known else None
        items = [
            ("Fakturaunderlag — timmar", ""),
            ("Arbetade timmar totalt", cls._invoice_value(totals["hours"], ".1f", " tim")),
            ("Varav utan OB", cls._invoice_value(totals["without_ob_hours"], ".1f", " tim")),
            (
                f"Varav {cls._invoice_ob_rule_short_caption('OB1', rule_descriptions.get('OB1', ''))}",
                cls._invoice_value(ob1_hours, ".1f", " tim"),
            ),
            (
                f"Varav {cls._invoice_ob_rule_short_caption('OB2', rule_descriptions.get('OB2', ''))}",
                cls._invoice_value(ob2_hours, ".1f", " tim"),
            ),
        ]
        for category in sorted(totals["ob_categories"]):
            if category in {"weekday_early_evening", "weekday_late_evening_night"}:
                continue
            label = INVOICE_OB_CATEGORY_LABELS.get(category, category)
            items.append((f"Varav {label}", cls._invoice_value(totals["ob_categories"][category], ".1f", " tim")))
        items.append(("Kundfakturering", ""))
        for line in report.get("cost_lines", []):
            items.append((
                f"{line['label']} — {cls._invoice_value(line['quantity'], '.1f')} {line['unit']}"
                f" × {cls._invoice_value(line['rate'])} SEK",
                cls._invoice_value(line["amount"], ",.2f", " SEK"),
            ))
        items.append((
            "Preliminärt totalbelopp" if totals["invoice_total"] is None else "Totalt belopp",
            cls._invoice_value(totals["known_subtotal"], ",.2f", " SEK"),
        ))
        return items

    @staticmethod
    def _invoice_value(value, spec=".2f", suffix=""):
        if value is not None and spec == ".1f":
            return format_quantity(value, ".") + suffix
        return "Ej fastställbart" if value is None else f"{value:{spec}}{suffix}"

    @staticmethod
    def _invoice_summary_note(report):
        note = "OB-timmar ingår i arbetade timmar och läggs inte till."
        if report["totals"]["invoice_total"] is None:
            note += (
                " PRELIMINÄRT: Endast kända belopp ingår, utan ej fastställda priser "
                "eller OB-tillägg. Slutbeloppet kan inte fastställas."
            )
        if report["is_fast_pris"]:
            note += (
                " Fast pris: inkluderade poster debiteras inte igen; endast uttryckligen "
                "markerade extraposter tillkommer."
            )
        return note

    def _render_invoice_summary(self, report):
        for column in range(self.table_invoice.columnCount()):
            self.table_invoice.setColumnHidden(column, False)
        self.table_invoice.setHorizontalHeaderLabels([
            "Сотрудник", "Всего часов", "Из них OB1", "Из них OB2", "Другие OB", "Статус",
        ])
        items = self._invoice_summary_items(report)
        self.invoice_summary_table.setRowCount(len(items))
        for row_index, (label, value) in enumerate(items):
            self.invoice_summary_table.setItem(row_index, 0, QTableWidgetItem(label))
            self.invoice_summary_table.setItem(row_index, 1, QTableWidgetItem(value))
            if label in ("Arbetade timmar totalt", "Totalt belopp", "Preliminärt totalbelopp") or label.startswith("Varav "):
                for column in range(2):
                    item = self.invoice_summary_table.item(row_index, column)
                    strongest = label in ("Totalt belopp", "Preliminärt totalbelopp")
                    item.setBackground(QColor("#c8ded4" if strongest else "#dbe7ef"))
                    item.setForeground(QColor("#152a38"))
                    font = item.font()
                    font.setBold(True)
                    font.setPointSize(12 if strongest else 11)
                    item.setFont(font)
        self.invoice_summary_note.setText(self._invoice_summary_note(report))
        rule_descriptions = report.get("ob_rule_descriptions", {})
        self.invoice_ob_rules_lbl.setText(
            f"{self._invoice_ob_rule_caption('OB1', rule_descriptions.get('OB1', ''))}; "
            f"{self._invoice_ob_rule_caption('OB2', rule_descriptions.get('OB2', ''))}"
        )

    @staticmethod
    def _invoice_ob_rule_short_caption(label, description):
        if not description:
            return f"{label} (kan inte fastställas)"
        if description.startswith("Ej tillämpligt"):
            return f"{label} (ej tillämpligt)"
        intervals = list(dict.fromkeys(
            part.rsplit(" ", 1)[-1]
            for part in description.split("; ")
            if "–" in part.rsplit(" ", 1)[-1]
        ))
        if not intervals:
            return f"{label} (kan inte fastställas)"
        return f"{label} ({', '.join(intervals)})"

    @staticmethod
    def _invoice_ob_rule_caption(label, description):
        caption = SmartReportApp._invoice_ob_rule_short_caption(label, description)
        if not description or description.startswith("Ej tillämpligt"):
            return caption
        return f"{caption} — {description}"

    def generate_invoice(self):
        try:
            report = self.collect_invoice_report()
            report = self._prepare_invoice_view(report)
        except ValueError as error:
            self.table_invoice.setRowCount(0)
            if hasattr(self, "table_dagbok"):
                self._render_dagbok_report({"journal_rows": [], "journal_segments": {}})
            empty_report = {
                "is_fast_pris": False,
                "totals": {
                    "hours": 0.0, "ob_categories": {},
                    "work_amount": 0.0, "transport_amount": 0.0,
                    "ob_amount": None, "invoice_total": None,
                    "without_ob_hours": None, "known_subtotal": None,
                },
                "ob_rule_descriptions": {},
                "warnings": [str(error)],
            }
            self._render_invoice_summary(empty_report)
            self.invoice_summary_note.setText(str(error))
            self._invoice_report = None
            self.invoice_status_note.clear()
            QMessageBox.warning(self, "Счёт для бухгалтера", str(error))
            return None
        self.table_invoice.setRowCount(len(report["prepared_rows"]))
        for row_idx, row in enumerate(report["prepared_rows"]):
            other_ob = ", ".join(
                f"{INVOICE_OB_CATEGORY_LABELS.get(category, category)} {hours:g}"
                for category, hours in sorted(row["other_ob_categories"].items())
            )
            row_values = [
                row["employee"], self._invoice_value(row["hours"], ".1f"),
                self._invoice_value(row["ob1_hours"], ".1f"),
                self._invoice_value(row["ob2_hours"], ".1f"), other_ob, row["status"],
            ]
            for col_idx, val in enumerate(row_values):
                it = QTableWidgetItem(str(val))
                if row["status"].startswith("Выставлен"):
                    desktop_theme.item_color(it, "#1c4532")
                related = [shift for shift in report["journal_rows"] if shift["employee"] == row["employee"]
                           and shift["entry_type"] in ("work", "ob")]
                it.setToolTip("\n".join(
                    f"№{shift['id']} · {shift['date']} · {shift['hours']:g} ч · "
                    + ("выставлена в счёт" if shift["invoiced"] else
                       "часы подтверждены — клиентская стоимость не рассчитана"
                       if shift_hours_confirmed(shift) else "в работе")
                    for shift in related
                ))
                self.table_invoice.setItem(row_idx, col_idx, it)
        desktop_theme.refresh_table_item_colors(self.table_invoice)
        work_rows = [shift for shift in report["journal_rows"] if shift["entry_type"] in ("work", "ob")]
        invoiced_rows = [shift for shift in work_rows if shift["invoiced"]]
        confirmed_rows = [shift for shift in work_rows
                          if shift_hours_confirmed(shift) and not shift["invoiced"]]
        open_rows = [shift for shift in work_rows
                     if not shift["invoiced"] and not shift_hours_confirmed(shift)]
        issues = []
        for shift in work_rows:
            try:
                require_final_prices(shift, report["journal_segments"].get(shift["sync_id"], []))
            except ValueError as error:
                issues.append(f"№{shift['id']} · {shift['date']}: {error}")
        detail = (
            f"Счёт: выставлен по {len(invoiced_rows)} из {len(work_rows)} записей. "
            f"Часы подтверждены без выставления счёта: {len(confirmed_rows)} записей, "
            f"{sum(row['hours'] for row in confirmed_rows):g} ч. "
            f"Открыто: {len(open_rows)} записей, {sum(row['hours'] for row in open_rows):g} ч. "
            "Клиентская стоимость для подтверждённых только по часам записей не рассчитана; "
            "это не означает оплату. Состояние синхронизации проверяется отдельно."
        )
        if issues:
            detail += "\nДля отдельного действия «Выставить счёт» нужно подтвердить клиентские цены "
            "(зарплатные ставки не используются):\n"
            detail += "\n".join(issues)
        if report.get("fixed_allocations"):
            detail += "\nFast pris: без отметки «доп.» позиция включена в сумму."
            for shift in work_rows:
                fixed = report["fixed_allocations"].get(shift["sync_id"])
                if fixed:
                    extra = fixed["members"][shift["sync_id"]]["extra"]
                    detail += (
                        f"\n№{shift['id']} · {shift['date']}: "
                        + "; ".join(
                            label + (" — доп." if extra[key] else " — включено")
                            for key, label in (("base", "работа"), ("ob", "OB"), ("travel", "транспорт"))
                        )
                    )
        saved_fixed = any(row_prices(row).get("fixed") for row in work_rows)
        self.fast_pris_saved_note.setText(
            f"Применяется сохранённый Fast pris: {report['fast_pris_amount']:,.2f} SEK "
            "(плюс явно выбранные дополнения). Поля выше не заменяют подтверждённую сумму."
            if saved_fixed else ""
        )
        self.invoice_status_note.setPlainText(detail)
        self._render_invoice_summary(report)
        self._invoice_report = report
        if hasattr(self, "table_dagbok"):
            self._render_dagbok_report(report)
        return report

    def collect_activity_report(self):
        d_from = self.inv_date_from.text().strip()
        d_to = self.inv_date_to.text().strip()
        company = self.inv_comp_cb.currentText()
        object_id = self.inv_obj_cb.currentData()
        if not company or object_id is None:
            raise ValueError("Выберите фирму и объект.")
        datetime.strptime(d_from, "%Y-%m-%d")
        datetime.strptime(d_to, "%Y-%m-%d")
        if d_from > d_to:
            raise ValueError("Начало периода должно быть не позже окончания.")
        conn = get_db_connection()
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            cursor = conn.cursor()
            obj_row = cursor.execute(
                "SELECT * FROM objects WHERE id=? AND company=?", (object_id, company),
            ).fetchone()
            if obj_row is None or obj_row["sync_id"] != self.inv_obj_cb.currentData(Qt.ItemDataRole.UserRole + 1):
                raise ValueError("Выбранный объект изменился. Обновите список и выберите его заново.")
            object_names = invoice_object_names(cursor, obj_row)
            placeholders = ",".join("?" for _ in object_names)
            shift_columns = {
                column["name"] for column in cursor.execute("PRAGMA table_info(shifts)")
            }
            report_columns = [
                "id", "date", "employee", "object_name", "entry_type", "hours", "transport", "sync_id",
                "start_time", "end_time", "comment",
            ]
            report_columns.extend(
                name for name in ("time_facts", "invoiced", "hours_confirmed") if name in shift_columns
            )
            rows = [dict(row) for row in cursor.execute(
                f"SELECT {', '.join(report_columns)} FROM shifts WHERE company=? AND object_name IN ({placeholders}) "
                "AND date>=? AND date<=? ORDER BY date,employee,id",
                (company, *object_names, d_from, d_to),
            ).fetchall()]
            work_rows = [row for row in rows if row["entry_type"] in WORK_TYPES]
            breakdown = project_hour_breakdown(
                cursor, work_rows, d_from, d_to, payroll_ui.read_auto_settings(sys.modules[__name__]),
            )
        finally:
            conn.close()
        return {
            "object_id": object_id,
            "sync_id": obj_row["sync_id"],
            "company": company,
            "object": obj_row["name"],
            "date_from": d_from,
            "date_to": d_to,
            "journal_rows": rows,
            "journal_segments": {},
            "activity_hours": breakdown,
            "totals": {"hours": sum(float(row["hours"] or 0) for row in work_rows)},
        }

    def generate_activity_report(self, *, notify=True):
        try:
            report = self.collect_activity_report()
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
            self.table_invoice.setRowCount(0)
            self._render_dagbok_report({"journal_rows": [], "journal_segments": {}}, activity_only=True)
            self.invoice_summary_table.setRowCount(0)
            self.invoice_summary_note.setText(str(error))
            self.invoice_status_note.clear()
            self._invoice_report = None
            if notify:
                QMessageBox.warning(self, "Отчёты и фактурирование", str(error))
            return None

        employees = {}
        trips = 0.0
        for row in report["journal_rows"]:
            if row["entry_type"] not in ("work", "ob"):
                continue
            employee = employees.setdefault(row["employee"], {"hours": 0.0, "records": 0})
            employee["hours"] += float(row["hours"] or 0)
            employee["records"] += 1
            trips += float(row.get("transport") or 0)

        self.table_invoice.setHorizontalHeaderLabels([
            "Сотрудник", "Фактические часы", "", "", "", "",
        ])
        for column in range(2, self.table_invoice.columnCount()):
            self.table_invoice.setColumnHidden(column, True)
        self.table_invoice.setRowCount(len(employees))
        for row_index, (employee, values) in enumerate(sorted(employees.items())):
            self.table_invoice.setItem(row_index, 0, QTableWidgetItem(employee))
            self.table_invoice.setItem(
                row_index, 1, QTableWidgetItem(format_quantity(values["hours"], ".")),
            )

        summary = [
            ("Фактически отработано", f"{report['totals']['hours']:g} ч"),
            ("Записано выездов", format_quantity(trips, ".")),
        ]
        self.invoice_summary_table.setRowCount(len(summary))
        for row_index, (label, value) in enumerate(summary):
            self.invoice_summary_table.setItem(row_index, 0, QTableWidgetItem(label))
            self.invoice_summary_table.setItem(row_index, 1, QTableWidgetItem(value))
        self.invoice_summary_note.setText(
            "В этой сводке показаны только сохранённые часы и выезды; клиентские цены и доплаты не рассчитываются."
        )
        self.invoice_ob_rules_lbl.clear()
        self.fast_pris_saved_note.clear()
        self.invoice_status_note.setPlainText(
            f"Записей в журнале: {len(report['journal_rows'])}. "
            "Клиентские доплаты в отчёт не включены."
        )
        self._render_dagbok_report(report, activity_only=True)
        self._invoice_report = report
        return report

    def export_invoice_to_pdf(self):
        report = self.generate_activity_report()
        if report is not None:
            self._export_customer_report_pdf(report=report)

    def _export_customer_report_pdf(self, *, journal_only=False, report=None):
        report = report or self.generate_activity_report()
        if report is None:
            return
        if not report["journal_rows"]:
            QMessageBox.warning(
                self, "Отчёты и фактурирование",
                f"{report['company']} / {report['object']}: за выбранный период нет записей. "
                "Закрытые и незакрытые записи включены.",
            )
            return
        try:
            translations = self._collect_journal_translations(report)
            if translations is None:
                self.statusBar().showMessage("Экспорт PDF отменён. Исходные описания не изменены.", 8000)
                return
            report = {**report, "journal_translations": translations}
            filename = (
                ("Arbetsjournal" if journal_only else "Arbetstidsrapport")
                + f"_{report['company']}_{report['object']}_{report['date_from']}_till_{report['date_to']}.pdf"
            )
            filename = "".join("_" if character in '<>:"/\\|?*' else character for character in filename)
            os.makedirs(REPORTS_DIR, exist_ok=True)
            filepath = os.path.join(REPORTS_DIR, filename)
            write_customer_pdf(
                report, filepath, DEFAULT_FONT, DEFAULT_FONT_BOLD,
                self._journal_description_swedish, journal_only=journal_only,
                activity_only=True,
            )
            QMessageBox.information(self, "Отчёты и фактурирование", f"PDF sparad:\n{filepath}")
        except Exception as error:
            logging.exception("Customer report PDF export failed")
            QMessageBox.critical(self, "Ошибка PDF", f"Не удалось создать PDF: {error}")
            return
        def send_report(parent, name, pdf):
            from customer_report_mail import compose_report
            kind = "Arbetsjournal" if journal_only else "Arbetstidsrapport"
            period = f"{report['date_from']} – {report['date_to']}"
            subject = f"{kind} · {report['object']} · {period}"
            body = f"Hej!\n\nHär kommer rapporten för {report['object']} för perioden {period}.\n"
            compose_report(parent, name, pdf, subject, body, ObjectPackageTask)

        open_saved_pdf(filepath, self, title="Журнал работ" if journal_only else "Отчёт по часам и поездкам",
                       send_report=send_report)

    @staticmethod
    def _journal_description_swedish(text):
        import re
        # Other descriptions are translated as whole phrases and reviewed per record.
        translated = text
        known_swedish = set((
            "av och i på med till för från utan samt vid efter före mellan under över "
            "arbete arbeten elarbete eldragning montering demontering rivning installation "
            "målning målade färg isolering spackling städning städade renovering byte "
            "gips kartong glas ventilation ventilationskanaler vägguttag väggar vägg tak "
            "golv fönster dörrar dörr kakel avjämningsmassa avfall leverans "
            "invändiga utvändiga inre yttre rum rummen köksfläktar vattenrör "
            "skruvar lister socklar kök badrum hall trappa trappor "
            "förberedelse förberedelser inför rengöring borttagning transport material "
            "verktyg bygg byggarbete betong trä metall rör kanaler el "
            "nya nytt gammal gamla befintlig befintliga färdig klart"
        ).split())
        words = re.findall(r"[^\W\d_]+", translated.casefold())
        if (re.search(r"[\u0400-\u04ff]", translated)
                or any(len(word) > 1 and word not in known_swedish for word in words)):
            raise ValueError(
                "Arbetsbeskrivningen kunde inte säkert översättas eller verifieras som svenska. "
                "Originaltexten är oförändrad; granska beskrivningen före export."
            )
        return translated

    def _collect_journal_translations(self, report, *, allow_draft=False, parent=None, preview=False):
        import swedish_translation
        parent = self if parent is None else parent
        journal_rows = [
            row for row in report["journal_rows"]
            if row.get("entry_type") in WORK_TYPES
            and (not allow_draft or str(row.get("comment") or "").strip())
        ]
        translations = {}
        if journal_rows:
            connection = None
            try:
                connection = get_db_connection()
                translations = swedish_translation.load_confirmed_translations(
                    connection, journal_rows,
                )
            except sqlite3.Error as error:
                QMessageBox.warning(
                    parent, "Сохранённые переводы недоступны",
                    f"Не удалось прочитать подтверждённые переводы. "
                    f"Проверьте описания в этом отчёте.\n\n{error}",
                )
            finally:
                if connection is not None:
                    connection.close()
        pending = []
        for row in journal_rows:
            if row.get("sync_id") in translations:
                continue
            text = row["comment"] or ""
            try:
                translations[row["sync_id"]] = SmartReportApp._journal_description_swedish(text)
            except ValueError:
                pending.append(row)
        if pending:
            if allow_draft:
                entries = []
                for row in pending:
                    suggestion = swedish_translation.suggest_journal_phrase(row["comment"])
                    status = "Проверьте предложенный перевод" if suggestion else "Введите перевод на шведский"
                    entries.append((row, suggestion, status, not suggestion))
                dialog = JournalTranslationDialog(entries, parent, allow_draft=True)
            else:
                entries = SmartReportApp._machine_translate_rows(self, pending, parent)
                dialog = JournalTranslationDialog(
                    entries, parent, preview=preview,
                    retry=lambda rows: SmartReportApp._machine_translate_rows(self, rows, dialog),
                )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return None
            translations.update(dialog.translations)
            if allow_draft or (preview and len(dialog.translations) < len(pending)):
                return translations
            connection = None
            try:
                connection = get_db_connection()
                swedish_translation.save_confirmed_translations(
                    connection, pending, dialog.translations,
                )
            except (sqlite3.Error, ValueError) as error:
                QMessageBox.warning(
                    parent, "Переводы не сохранены",
                    "Подтверждённые переводы используются в этом PDF, но не были "
                    f"сохранены для следующих отчётов.\n\n{error}",
                )
            finally:
                if connection is not None:
                    connection.close()
        return translations

    def _machine_translate_rows(self, rows, parent=None):
        import swedish_translation
        sources = dict.fromkeys((row["comment"] or "").strip() for row in rows)
        local = {text: swedish_translation.suggest_journal_phrase(text) for text in sources}
        pending = [text for text in sources if text and not local[text]]
        errors = {}
        results = {}
        if pending:
            progress = QProgressDialog(f"Переводим описания на шведский ({len(pending)})…", "", 0, 0, parent or self)
            progress.setCancelButton(None)
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            loop = QEventLoop()
            def finished(_, translated, error):
                if error:
                    errors.update(dict.fromkeys(pending, "Не удалось получить перевод."))
                else:
                    results.update(translated)
                loop.quit()
            task = ObjectPackageTask(0, lambda _: swedish_translation.translate_texts(pending, DB_FILE, errors=errors))
            task.signals.completed.connect(finished, Qt.ConnectionType.QueuedConnection)
            progress.show()
            QThreadPool.globalInstance().start(task)
            loop.exec()
            progress.close()
            progress.deleteLater()
        entries = []
        for row in rows:
            source = (row["comment"] or "").strip()
            if local[source]:
                entries.append((row, local[source], "Локальный словарь. Проверьте смысл.", False))
                continue
            if source not in results:
                reason = errors.get(source, "Нет исходного описания.")
                entries.append((row, "", "Ошибка перевода: " + reason, True))
                continue
            swedish, cached = results[source]
            problems = swedish_translation.translation_problems(source, swedish)
            if problems:
                status = "Требует проверки: " + "; ".join(problems) + "."
            else:
                status = "Перевод ИИ" + (" (из этого сеанса)" if cached else "") + ": проверьте смысл."
            entries.append((row, swedish, status, bool(problems)))
        return entries

    def _apply_catalog_prices(self, report, selected_ids, *, replace_confirmed=False):
        selected = [row for row in report["journal_rows"] if row["sync_id"] in selected_ids]
        if not selected or len(selected) != len(set(selected_ids)):
            raise ValueError("Выберите записи из предварительного просмотра.")
        conn = get_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            obj = cursor.execute("SELECT * FROM objects WHERE id=?", (report["object_id"],)).fetchone()
            if obj is None or any(obj[key] != report[report_key] for key, report_key in (
                ("company", "company"), ("name", "object"), ("sync_id", "sync_id"),
                ("rate", "rate"), ("transport_rate", "transport_rate"),
            )):
                raise ValueError("Цены или объект справочника изменились. Откройте просмотр заново.")
            changed = []
            for old in selected:
                current = cursor.execute("SELECT * FROM shifts WHERE sync_id=?", (old["sync_id"],)).fetchone()
                if current is None or dict(current) != old:
                    raise ValueError("Записи изменились. Откройте предварительный просмотр заново.")
                if current["entry_type"] not in ("work", "ob"):
                    raise ValueError("Цены применяются только к рабочим записям.")
                if apply_catalog_price(cursor, dict(current), report["rate"], report["transport_rate"],
                                       replace_confirmed=replace_confirmed):
                    changed.append(current["id"])
            if changed:
                marks = ",".join("?" for _ in changed)
                enqueue_matching_shifts(cursor, f"id IN ({marks})", tuple(changed))
            conn.commit()
            return len(changed)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def preview_catalog_prices(self):
        try:
            report = self.collect_invoice_report()
            proposals = catalog_price_preview(report["journal_rows"], report["rate"], report["transport_rate"])
            if not any(item["eligible"] for item in proposals):
                raise ValueError("Нет доступных изменений. Закрытые записи и Fast pris защищены.")
            dialog = QDialog(self)
            dialog.setObjectName("catalog_prices_preview")
            dialog.setWindowTitle("Применить клиентские цены справочника")
            dialog.resize(1180, 580)
            layout = QVBoxLayout(dialog)
            note = QLabel(
                f"{report['object']} · {report['date_from']} — {report['date_to']}\n"
                "Отметьте записи для изменения. Обновляются ОБА поля: клиентская ставка (SEK/ч) "
                "и цена транспорта (SEK/выезд).\n"
                "Количество выездов не меняется. Ручные / сохранённые цены требуют подтверждения замены.\n"
                "Клиентские доплаты OB, зарплаты, «Баланс», закрытые записи и Fast pris не изменяются."
            )
            note.setWordWrap(True)
            layout.addWidget(note)
            table = QTableWidget(len(proposals), 9)
            table.setObjectName("catalog_prices_table")
            table.setHorizontalHeaderLabels([
                "Выбрать", "№ · дата", "Сотрудник", "Часы / выезды", "Ставка была",
                "Ставка станет", "Транспорт был", "Транспорт станет", "Источник / защита",
            ])
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            for index, item in enumerate(proposals):
                row = item["row"]
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
                               if item["eligible"] else Qt.ItemFlag.NoItemFlags)
                check.setCheckState(Qt.CheckState.Checked if item["eligible"] else Qt.CheckState.Unchecked)
                table.setItem(index, 0, check)
                def price(value):
                    return "Не задана" if value is None else f"{value:.2f}"
                for column, text in enumerate([
                    f"№{row['id']} · {row['date']}", row["employee"],
                    f"{row['hours']:g} ч / {row['transport'] or 0:g} выезд.",
                    price(item["before"]["base"]), price(item["base"]),
                    price(item["before"]["travel"]), price(item["travel"]), item["reason"],
                ], 1):
                    cell = QTableWidgetItem(text)
                    cell.setToolTip(item["before"].get("source") or item["origin"])
                    table.setItem(index, column, cell)
            table.resizeColumnsToContents()
            table.horizontalHeader().setStretchLastSection(True)
            layout.addWidget(table)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
            buttons.button(QDialogButtonBox.StandardButton.Save).setText("Применить к отмеченным записям")
            buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            selected = [item for index, item in enumerate(proposals) if item["eligible"]
                        and table.item(index, 0).checkState() == Qt.CheckState.Checked]
            if not selected:
                raise ValueError("Не выбраны записи для применения цен.")
            protected = [item for item in selected if item["replace_confirmation"]]
            if protected and QMessageBox.question(
                self, "Подтвердите замену ручных / сохранённых цен",
                "Заменить цены в отмеченных записях ценами справочника?\n"
                + "\n".join(f"№{item['row']['id']} · {item['row']['date']} · {item['origin']}" for item in protected)
                + "\nПредыдущие цены сохранятся в журнале изменений.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            changed = self._apply_catalog_prices(
                report, {item["row"]["sync_id"] for item in selected}, replace_confirmed=bool(protected)
            )
            self.generate_invoice()
            if hasattr(self, "table_shifts"):
                self.load_shifts_history()
            if changed:
                self.background_sync_with_cloud()
            QMessageBox.information(self, "Цены справочника",
                                    f"Обновлены обе клиентские цены: {changed} записей.\n"
                                    "Зарплаты, «Баланс» и закрытые записи не изменены.")
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Цены не применены", str(error))

    def confirm_customer_prices(self):
        try:
            report = self.collect_invoice_report()
            candidates = [row for row in report["journal_rows"]
                          if row["entry_type"] in ("work", "ob") and not row["invoiced"]]
            if not candidates:
                raise ValueError("Нет открытых рабочих записей. Закрытые цены не изменяются.")
            categories = sorted({
                segment["category"] for row in candidates
                for segment in report["journal_segments"].get(row["sync_id"], [])
                if float(segment["premium_percent"] or 0) > 0
            })
            historical = {row["sync_id"]: row_prices(row) for row in candidates}
            dialog = QDialog(self)
            dialog.setWindowTitle("Подтверждение исторических клиентских цен")
            dialog.setMinimumWidth(600)
            form = QFormLayout(dialog)
            note = QLabel(
                f"{report['object']}: {report['date_from']} — {report['date_to']}.\n"
                f"Открытых записей: {len(candidates)}. Закрытые записи не затрагиваются.\n"
                "Введите подтверждённые вами клиентские цены, не зарплатные ставки.\n"
                "При сохранении подтверждение и дата записываются автоматически.\n"
                "Работа — базовая цена каждого часа, включая часы OB. OB1 — доплата сверх базы.\n"
                "Пусто — неизвестно; 0 — подтверждённая нулевая цена.\n"
                "Заполняются только неизвестные цены; индивидуальные цены сохраняются.\n"
                "Индивидуальную цену можно изменить в записи смены.\n"
                "Для разных цен выберите отдельные периоды. Транспорт — цена за записанную единицу."
            )
            note.setWordWrap(True)
            form.addRow(note)
            missing = []
            for row in candidates:
                try:
                    require_final_prices(row, report["journal_segments"].get(row["sync_id"], []))
                except ValueError as error:
                    missing.append(f"№{row['id']} · {row['date']} · {row['employee']}: {error}")
            missing_label = QLabel("\n".join(missing) if missing else "Все необходимые исторические цены заполнены.")
            missing_label.setObjectName("customer_price_missing")
            missing_label.setWordWrap(True)
            form.addRow(missing_label)
            fields = {}
            for key, label in [("base", "Работа, SEK/ч"), ("travel", "Транспорт, SEK/ед.")] + [
                (category, f"{INVOICE_OB_CATEGORY_LABELS.get(category, category)}, доплата SEK/ч") for category in categories
            ]:
                field = QLineEdit()
                field.setObjectName("customer_price_" + key)
                field.setPlaceholderText("Не задана")
                prices = [
                    historical[row["sync_id"]].get(key) if key in ("base", "travel")
                    else historical[row["sync_id"]]["ob"].get(key)
                    for row in candidates
                    if key in ("base", "travel") or any(
                        segment["category"] == key
                        for segment in report["journal_segments"].get(row["sync_id"], [])
                    )
                ]
                known = {value for value in prices if value is not None}
                if len(known) == 1:
                    field.setText(f"{next(iter(known)):.2f}")
                elif known:
                    field.setPlaceholderText("Разные сохранённые цены — будут сохранены")
                fields[key] = field
                form.addRow(label, field)
            hour_preview = QLabel()
            hour_preview.setObjectName("customer_price_hour_preview")
            hour_preview.setWordWrap(True)
            form.addRow(hour_preview)

            def preview_hour_prices():
                lines = []
                for category in categories:
                    combinations = set()
                    unknown = False
                    for row in candidates:
                        if not any(segment["category"] == category for segment in
                                   report["journal_segments"].get(row["sync_id"], [])):
                            continue
                        saved = historical[row["sync_id"]]
                        try:
                            base = saved["base"] if saved["base"] is not None else checked_rate(
                                fields["base"].text().strip().replace(",", "."))
                            premium = saved["ob"].get(category)
                            if premium is None:
                                premium = checked_rate(fields[category].text().strip().replace(",", "."))
                        except ValueError:
                            unknown = True
                            continue
                        if base is None or premium is None:
                            unknown = True
                        else:
                            combinations.add((base, premium))
                    label = INVOICE_OB_CATEGORY_LABELS.get(category, category)
                    lines.extend(f"{label}: {base:.2f} + {premium:.2f} = {base + premium:.2f} SEK/ч"
                                 for base, premium in sorted(combinations))
                    if unknown:
                        lines.append(f"{label}: итог часа неизвестен — заполните базу и доплату.")
                hour_preview.setText("\n".join(lines))

            for field in fields.values():
                field.textChanged.connect(preview_hour_prices)
            preview_hour_prices()
            source = QLineEdit()
            source.setObjectName("customer_price_comment")
            source.setPlaceholderText("Необязательно")
            form.addRow("Комментарий к ценам:", source)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
            buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить цены")
            buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            form.addRow(buttons)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            quote = {
                "version": 1, "company": report["company"], "object_name": report["object"],
                "date_from": report["date_from"], "date_to": report["date_to"],
                "source": source.text(),
                "confirmed": True, "confirmed_at": datetime.now(timezone.utc).isoformat(),
                "base": fields["base"].text().strip().replace(",", ".") or None,
                "travel": fields["travel"].text().strip().replace(",", ".") or None,
                "ob": {category: fields[category].text().strip().replace(",", ".") or None for category in categories},
            }
            # Object aliases share the selected contract but retain their original identity.
            conn = get_db_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.cursor()
                ensure_pricing_schema(cursor, "shifts")
                changed = []
                retained = []
                for old in candidates:
                    current = cursor.execute("SELECT * FROM shifts WHERE id=?", (old["id"],)).fetchone()
                    if current is None or dict(current) != old:
                        raise ValueError("Записи изменились. Обновите отчёт перед подтверждением цен.")
                    row_quote, protected = fill_missing_prices(
                        dict(current), dict(quote, object_name=current["object_name"])
                    )
                    if protected:
                        retained.append(f"№{current['id']}")
                    if store_pricing(cursor, "shifts", current["sync_id"], row_quote):
                        changed.append(current["id"])
                if changed:
                    marks = ",".join("?" for _ in changed)
                    enqueue_matching_shifts(cursor, f"id IN ({marks})", tuple(changed))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            message = f"Сохранены цены: {len(changed)} записей. Зарплатные ставки не изменены."
            if retained:
                message += "\nИндивидуальные цены сохранены без замены: " + ", ".join(retained)
            QMessageBox.information(self, "Клиентские цены", message)
            self.generate_invoice()
            if hasattr(self, "table_shifts"):
                self.load_shifts_history()
            if changed:
                self.background_sync_with_cloud()
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Клиентские цены не сохранены", str(error))

    def _set_period_invoiced(self, report, closed):
        selected = [row for row in report["journal_rows"] if row["entry_type"] in ("work", "ob")]
        groups, allocations = report_agreements(report)
        if groups and not report["fixed_complete"]:
            raise ValueError("Выберите весь подтверждённый состав Fast pris; часть записей отсутствует.")
        if groups and not closed:
            member_ids = {key for fixed in groups.values() for key in fixed["members"]}
            if not member_ids <= {row["sync_id"] for row in selected}:
                raise ValueError("Fast pris возвращается в работу только целиком.")
        changed = [row for row in selected if bool(row["invoiced"]) != closed]
        if not changed:
            return 0, 0.0
        new_fixed = groups and not any(row_prices(row).get("fixed") for row in selected)
        if new_fixed and any(row["invoiced"] for row in selected):
            raise ValueError("Нельзя включать уже закрытые записи в новый Fast pris. Закрытые цены сохранены.")
        if closed:
            for row in changed:
                checked = dict(row)
                if row["sync_id"] in allocations:
                    checked["customer_pricing"] = fixed_quote(row, allocations[row["sync_id"]])
                try:
                    require_final_prices(checked, report["journal_segments"].get(row["sync_id"], []))
                except ValueError as error:
                    raise ValueError(
                        f"№{row['id']} · {row['date']} · {row['employee']}: {error}\n"
                        "Закрытие не выполнено. Просмотр и предварительный PDF доступны."
                    ) from error
            split_ok = all(
                row["entry_type"] != "ob" or abs(
                    sum(float(segment["hours"]) for segment in report["journal_segments"].get(row["sync_id"], []))
                    - row["hours"]
                ) < 0.000001
                for row in changed
            )
            check = dict(report, journal_rows=selected if groups else changed, warnings=[], totals={
                "without_ob_hours": 0.0 if split_ok else None, "ob_categories": {},
            })
            prepare_customer_costs(check)
            if check["totals"]["invoice_total"] is None:
                unknown = ", ".join(sorted({line["label"] for line in check["cost_lines"] if line["amount"] is None}))
                ids = ", ".join(f"№{row['id']} ({row['date']})" for row in changed)
                raise ValueError(
                    f"Закрытие не выполнено: не подтверждены клиентские цены — {unknown}.\n"
                    f"Записи: {ids}.\nПросмотр и предварительный PDF доступны. "
                    "Уточните цены через «Клиентские цены выбранного периода»."
                )
        conn = get_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            marks_scope = ",".join("?" for _ in report["object_names"])
            actual_ids = {row[0] for row in cursor.execute(
                f"SELECT id FROM shifts WHERE company=? AND object_name IN ({marks_scope}) "
                "AND date>=? AND date<=? AND entry_type IN ('work','ob')",
                (report["company"], *report["object_names"], report["date_from"], report["date_to"]),
            )}
            if actual_ids != {row["id"] for row in selected}:
                raise ValueError("Состав периода изменился. Обновите отчёт; статус не изменён.")
            for row in selected:
                actual = cursor.execute("SELECT * FROM shifts WHERE id=?", (row["id"],)).fetchone()
                if actual is None or dict(actual) != row:
                    raise ValueError("Записи изменились после просмотра. Обновите отчёт; статус не изменён.")
                if cursor.execute(
                    "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? AND operation='delete' "
                    "AND state IN ('pending','blocked')", (row["sync_id"],),
                ).fetchone():
                    raise ValueError("Сначала дождитесь ответа сервера на запрос удаления записи.")
            for row in changed:
                fixed = allocations.get(row["sync_id"])
                if closed:
                    quote = fixed_quote(row, fixed) if fixed else row_prices(row)
                    if quote.get("interval_terms"):
                        quote["interval_calculation"] = customer_intervals.calculated_row(row, quote)
                    if fixed or quote.get("interval_terms"):
                        store_pricing(cursor, "shifts", row["sync_id"], quote)
            if not closed:
                reopen_invoiced_shifts(cursor, "shifts", selected)
            ids = tuple(row["id"] for row in changed)
            marks = ",".join("?" for _ in ids)
            cursor.execute(f"UPDATE shifts SET invoiced=? WHERE id IN ({marks})", (int(closed), *ids))
            enqueue_matching_shifts(cursor, f"id IN ({marks})", ids)
            conn.commit()
            return len(changed), sum(row["hours"] for row in changed)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _set_period_hours_confirmed(self, report):
        selected = [row for row in report["journal_rows"] if row["entry_type"] in ("work", "ob")]
        changed = [row for row in selected
                   if not shift_hours_confirmed(row) and not row["invoiced"]]
        if not changed:
            return 0, 0.0
        conn = get_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            marks_scope = ",".join("?" for _ in report["object_names"])
            actual_ids = {row[0] for row in cursor.execute(
                f"SELECT id FROM shifts WHERE company=? AND object_name IN ({marks_scope}) "
                "AND date>=? AND date<=? AND entry_type IN ('work','ob')",
                (report["company"], *report["object_names"], report["date_from"], report["date_to"]),
            )}
            if actual_ids != {row["id"] for row in selected}:
                raise ValueError("Состав периода изменился. Обновите отчёт; часы не подтверждены.")
            for row in selected:
                actual = cursor.execute("SELECT * FROM shifts WHERE id=?", (row["id"],)).fetchone()
                if actual is None or dict(actual) != row:
                    raise ValueError("Записи изменились после просмотра. Обновите отчёт; часы не подтверждены.")
                if cursor.execute(
                    "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? AND operation='delete' "
                    "AND state IN ('pending','blocked')", (row["sync_id"],),
                ).fetchone():
                    raise ValueError("Сначала дождитесь ответа сервера на запрос удаления записи.")
            ids = tuple(row["id"] for row in changed)
            marks = ",".join("?" for _ in ids)
            cursor.execute(f"UPDATE shifts SET hours_confirmed=1 WHERE id IN ({marks})", ids)
            enqueue_matching_shifts(cursor, f"id IN ({marks})", ids)
            conn.commit()
            return len(changed), sum(row["hours"] for row in changed)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def confirm_period_hours(self):
        try:
            report = self.collect_invoice_report()
        except ValueError as error:
            QMessageBox.warning(self, "Фактические часы", str(error))
            return
        rows = [row for row in report["journal_rows"] if row["entry_type"] in ("work", "ob")]
        if not rows:
            QMessageBox.information(self, "Фактические часы", "В выбранном периоде нет рабочих записей.")
            return
        reply = QMessageBox.question(
            self, "Подтвердить фактические часы",
            f"Проверить часы и журнал по объекту <b>{report['object']}</b> за "
            f"<b>{report['date_from']} — {report['date_to']}</b> и заблокировать рабочие записи от изменений?"
            "<br><br>Это не рассчитывает клиентскую стоимость, не означает оплату "
            "и не отмечает счёт выставленным.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if (self.inv_obj_cb.currentData() != report["object_id"]
                or self.inv_comp_cb.currentText() != report["company"]
                or self.inv_date_from.text() != report["date_from"]
                or self.inv_date_to.text() != report["date_to"]):
            QMessageBox.warning(self, "Параметры изменились", "Сформируйте отчёт заново; часы не подтверждены.")
            return
        try:
            count, hours = self._set_period_hours_confirmed(report)
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Часы не подтверждены", str(error))
            return
        QMessageBox.information(
            self, "Подтверждение часов",
            (f"Подтверждены и защищены от изменений: {count} записей, {hours:g} ч. "
             "Клиентская стоимость не рассчитана; счёт не выставлен.")
            if count else
            "Все рабочие записи уже подтверждены или выставлены в счёт. Изменений и новых операций нет.",
        )
        self.generate_invoice()
        self.load_shifts_history()
        if count:
            self.background_sync_with_cloud()

    def open_next_customer_invoice(self):
        from next_customer_invoice import open_next_invoice
        try:
            open_next_invoice(self)
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Следующий счёт", str(error))

    def open_issued_invoice_history(self):
        from issued_invoice_history import open_history
        open_history(self)

    def mark_period_as_invoiced(self):
        try:
            report = self._prepare_invoice_view(self.collect_invoice_report())
        except ValueError as error:
            QMessageBox.warning(self, "Счёт для бухгалтера", str(error))
            return
        d_from, d_to = report['date_from'], report['date_to']
        comp, obj = report['company'], report['object']

        reply = QMessageBox.question(
            self, "Отметка счёта",
            f"Отметить рабочие записи по объекту <b>{obj}</b> за период "
            f"<b>{d_from} — {d_to}</b> как уже выставленные в счёт?"
            + (
                f"<br>Fast pris: {report['fast_pris_amount']:,.2f} SEK; "
                f"итог с явно выбранными дополнениями: {self._invoice_value(report['totals']['invoice_total'])} SEK."
                "<br>Включённые работа, OB и транспорт повторно не начисляются."
                if report["is_fast_pris"] else ""
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )

        if reply == QMessageBox.StandardButton.Yes:
            if (self.inv_obj_cb.currentData() != report['object_id']
                    or self.inv_comp_cb.currentText() != comp
                    or self.inv_date_from.text() != d_from or self.inv_date_to.text() != d_to):
                QMessageBox.warning(self, "Параметры изменились", "Сформируйте отчёт заново; период не закрыт.")
                return
            try:
                count, hours = self._set_period_invoiced(report, True)
            except (ValueError, sqlite3.Error) as error:
                QMessageBox.warning(self, "Период не закрыт", str(error))
                return
            QMessageBox.information(self, "Отметка счёта",
                                    f"Отмечено как выставленные в счёт: {count} записей, {hours:g} ч. "
                                    "Это не означает оплату; синхронизация — отдельно."
                                    if count else "Все рабочие записи уже закрыты. Изменений и новых операций нет.")
            self.generate_invoice()
            self.load_shifts_history()
            if count:
                self.background_sync_with_cloud()

    def _reopen_invoice_period_on_server(self, report):
        selected = {row["sync_id"]: row for row in report["journal_rows"]
                    if row["entry_type"] in ("work", "ob") and row["invoiced"]}
        versions = {key: row["sync_version"] for key, row in selected.items()}
        if any(not key or version < 1 for key, version in versions.items()):
            raise ValueError("Дождитесь синхронизации выставленных смен и обновите период.")
        payload = {key: report[key] for key in ("company", "date_from", "date_to")}
        payload.update(object_names=sorted(report["object_names"]), members=versions)
        operation = str(uuid.uuid5(uuid.NAMESPACE_URL, "smartreport:reopen-invoice-period:" +
                                   json.dumps(payload, sort_keys=True)))
        payload["operation_id"] = operation

        def verify_local(db, key):
            current = db.execute("SELECT * FROM shifts WHERE sync_id=?", (key,)).fetchone()
            if current is None or db.execute(
                "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? AND "
                "(state IN ('pending','blocked') OR operation<>'delete')", (key,)
            ).fetchone():
                raise ValueError("Есть несверенные изменения смены. Синхронизируйте данные и обновите период.")
            return dict(current)

        db = get_db_connection()
        try:
            for key, snapshot in selected.items():
                if verify_local(db, key) != snapshot:
                    raise ValueError("Состав смен изменился. Обновите период.")
        finally:
            db.close()
        token = desktop_auth.current_token()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        reply = request_expense_api("POST", "/api/admin/shifts/reopen-invoice-period",
                                    headers=headers, json=payload)
        rows = reply.get("shifts") if isinstance(reply, dict) and reply.get("ok") else None
        if (not isinstance(rows, list) or len(rows) != len(selected)
                or not all(isinstance(row, dict) and row.get("sync_id") in selected
                           and row.get("invoiced") == 0 and not row.get("deleted")
                           and row.get("last_operation_id") == operation
                           and row.get("version") == versions[row["sync_id"]] + 1 for row in rows)
                or {row["sync_id"] for row in rows} != selected.keys()):
            raise ValueError("Ответ сервера не подтверждает состав периода. Обновите данные.")

        db = get_db_connection()
        try:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.cursor()
            for row in rows:
                key = row["sync_id"]
                current = verify_local(db, key)
                if current != selected[key] and not (
                        current["sync_version"] == row["version"] and not current["invoiced"]):
                    raise ValueError("После ответа сервера локальная смена изменилась. Обновите данные.")
                cursor.execute("DELETE FROM shift_sync_outbox WHERE sync_id=? AND operation='delete' "
                               "AND state='conflict'", (key,))
                self.apply_remote_shift(cursor, row)
            db.commit()
        finally:
            db.close()
        return len(rows), sum(row["hours"] for row in rows)

    def unmark_period_as_invoiced(self):
        if not self.can_request_shift_reopen():
            QMessageBox.warning(self, "Доступ запрещён", "Снять статус счёта может только администратор.")
            return
        try:
            report = self.collect_invoice_report()
        except ValueError as error:
            QMessageBox.warning(self, "Счёт для бухгалтера", str(error))
            return
        d_from, d_to = report['date_from'], report['date_to']
        comp, obj = report['company'], report['object']

        reply = QMessageBox.question(
            self, "Снять статус выставления счёта",
            f"Снять статус «выставлено в счёт» со смен по объекту <b>{obj}</b> за "
            f"период <b>{d_from} — {d_to}</b>? Отдельно подтверждённые часы останутся защищены.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )

        if reply == QMessageBox.StandardButton.Yes:
            if (self.inv_obj_cb.currentData() != report['object_id']
                    or self.inv_comp_cb.currentText() != comp
                    or self.inv_date_from.text() != d_from or self.inv_date_to.text() != d_to):
                QMessageBox.warning(self, "Параметры изменились", "Сформируйте отчёт заново; статус периода не изменён.")
                return
            try:
                count, hours = self._reopen_invoice_period_on_server(report)
            except requests.RequestException:
                QMessageBox.warning(self, "Нет подтверждения сервера",
                                    "Связь прервана. Обновите данные, чтобы проверить статус периода.")
                return
            except (ValueError, RuntimeError, sqlite3.Error) as error:
                QMessageBox.warning(self, "Проверьте статус периода", str(error))
                return
            QMessageBox.information(
                self, "Статус счёта снят",
                f"Снят статус выставления счёта: {count} записей, {hours:g} ч. "
                "Отдельно подтверждённые часы остаются защищены; исторические цены сохранены."
                if count else "В выбранном периоде нет записей со статусом «выставлено в счёт».",
            )
            self.generate_invoice()
            self.load_shifts_history()
            if count:
                self.background_sync_with_cloud()

    def load_objects_for_company(self, comp_name, obj_cb, record_type=None, archived_object_name=None):
        selected_name = obj_cb.currentData() or archived_object_name
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT name, COALESCE(markning, '') AS markning,
                       COALESCE(rate, 0.0) AS rate,
                       COALESCE(transport_rate, 0.0) AS transport_rate,
                       is_active, service_type, sync_id
                FROM objects
                WHERE company = ? AND (is_active = 1 OR (? = 1 AND name = ?))
                ORDER BY name
            """, (comp_name or "", int(archived_object_name is not None), archived_object_name or ""))
            rows = cursor.fetchall()
            if record_type in SPECIAL_OBJECTS:
                rows = [
                    row for row in rows
                    if row["service_type"] == record_type
                    or (row["service_type"] is None
                        and legacy_service_type(row["name"], row["markning"]) == record_type)
                ]
                if archived_object_name and not any(row["name"] == archived_object_name for row in rows):
                    aliases = cursor.execute("""
                        SELECT o.name, a.name AS alias_name, COALESCE(o.markning, '') AS markning,
                               COALESCE(o.rate, 0.0) AS rate, COALESCE(o.transport_rate, 0.0) AS transport_rate,
                               o.is_active, o.service_type, o.sync_id
                        FROM service_category_aliases a JOIN objects o
                          ON o.sync_id = a.sync_id AND o.company = a.company
                        WHERE a.company = ? AND a.name = ? AND o.service_type = ?
                    """, (comp_name or "", archived_object_name, record_type)).fetchall()
                    rows.extend(aliases)
            elif record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
                rows = [
                    row for row in rows
                    if (row["service_type"] is None
                        and legacy_service_type(row["name"], row["markning"]) is None)
                    or (record_type == RECORD_TYPE_OB
                        and archived_object_name is not None
                        and row["name"] == archived_object_name)
                ]
        finally:
            conn.close()
        items = []
        for row in rows:
            name = row["alias_name"] if "alias_name" in row.keys() else row["name"]
            mark, rate, tr_rate = row["markning"], row["rate"], row["transport_rate"]
            is_active = bool(row["is_active"])
            display = f"{mark} | {name}" if mark else str(name)
            if "alias_name" in row.keys():
                display += f" — историческое название ({row['name']})"
            elif record_type == RECORD_TYPE_WORK:
                display += f" ({rate} kr/ч, тр: {tr_rate})" if mark else f" ({rate} kr/ч)"
            if not is_active:
                display += " — В архиве"
            items.append((display, name))
        if not desktop_ui.combo_items_need_refresh(obj_cb, items):
            return bool(rows)
        obj_cb.clear()
        for display, name in items:
            obj_cb.addItem(display, userData=name)
        if selected_name:
            selected_index = obj_cb.findData(selected_name)
            if selected_index >= 0:
                obj_cb.setCurrentIndex(selected_index)
        return bool(rows)

    def setup_dagbok_tab(self):
        layout = QVBoxLayout(self.tab_dagbok)
        journal_pdf = QPushButton("PDF только журнала (SV)")
        journal_pdf.clicked.connect(self.export_dagbok_to_pdf)
        layout.addWidget(journal_pdf)
        layout.addWidget(QLabel("<b>Журнал выполненных работ (Dagbok):</b>"))
        
        self.table_dagbok = QTableWidget(column_widths={0: 105, 3: 80, 6: 175})
        self.table_dagbok.setColumnCount(7)
        self.table_dagbok.setHorizontalHeaderLabels([
            "Дата", "Сотрудник", "Тип", "Часы", "Детализация / OB", "Описание", "Статус часов / счёта",
        ])
        self.table_dagbok.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table_dagbok)

        dag_summary_box = QHBoxLayout()
        self.dag_total_hours_lbl = QLabel("<b>Работа: 0.0 ч</b>")
        self.dag_total_atf_lbl = QLabel("<b>АТФ: 0.0 ч</b>")
        self.dag_total_sick_lbl = QLabel("<b>Больничный: 0.0 ч</b>")
        self.dag_total_vacation_lbl = QLabel("<b>Отпуск: 0.0 ч</b>")
        self.dag_total_holiday_lbl = QLabel("<b>Красные дни: 0.0 ч</b>")
        self.dag_total_ob_lbl = QLabel("<b>В том числе записи OB: 0.0 ч</b>")
        dag_summary_box.addWidget(self.dag_total_hours_lbl)
        dag_summary_box.addWidget(self.dag_total_atf_lbl)
        dag_summary_box.addWidget(self.dag_total_sick_lbl)
        dag_summary_box.addWidget(self.dag_total_vacation_lbl)
        dag_summary_box.addWidget(self.dag_total_holiday_lbl)
        dag_summary_box.addWidget(self.dag_total_ob_lbl)
        dag_summary_box.addStretch()
        layout.addLayout(dag_summary_box)

    def generate_dagbok(self):
        return self.generate_activity_report()

    def _render_dagbok_report(self, report, *, activity_only=False):
        rows = report['journal_rows']
        ob_segments_by_id = report['journal_segments']
        if activity_only:
            self.table_dagbok.setHorizontalHeaderLabels([
                "Дата", "Сотрудник", "Фактическое время", "Часы", "Описание", "", "Статус часов / счёта",
            ])
            self.table_dagbok.setColumnHidden(5, True)
            for label in (
                self.dag_total_atf_lbl, self.dag_total_sick_lbl, self.dag_total_vacation_lbl,
                self.dag_total_holiday_lbl, self.dag_total_ob_lbl,
            ):
                label.hide()
        else:
            self.table_dagbok.setHorizontalHeaderLabels([
                "Дата", "Сотрудник", "Тип", "Часы", "Детализация / OB", "Описание", "Статус часов / счёта",
            ])
            self.table_dagbok.setColumnHidden(5, False)
            for label in (
                self.dag_total_atf_lbl, self.dag_total_sick_lbl, self.dag_total_vacation_lbl,
                self.dag_total_holiday_lbl, self.dag_total_ob_lbl,
            ):
                label.show()
        self.table_dagbok.setRowCount(len(rows))
        totals = {
            RECORD_TYPE_WORK: 0.0, RECORD_TYPE_ATF: 0.0, RECORD_TYPE_SICK: 0.0,
            RECORD_TYPE_VACATION: 0.0, RECORD_TYPE_HOLIDAY: 0.0, RECORD_TYPE_OB: 0.0,
        }

        for row_idx, row in enumerate(rows):
            date = row["date"]
            emp = row["employee"]
            record_type = row["entry_type"]
            hrs = float(row["hours"] or 0.0)
            comment = row["comment"] or ""
            if record_type in totals:
                totals[record_type] += hrs
            
            detalization = ""
            detail_tooltip = ""
            if activity_only:
                facts = row.get("time_facts")
                invalid_facts = False
                if isinstance(facts, str):
                    try:
                        facts = json.loads(facts)
                    except (TypeError, ValueError):
                        invalid_facts = True
                if facts is not None and not isinstance(facts, dict):
                    invalid_facts = True
                if invalid_facts:
                    detalization = "Проверьте сохранённое время"
                else:
                    facts = facts if isinstance(facts, dict) else {}
                    start_t = facts.get("start") or row.get("start_time")
                    end_t = facts.get("end") or row.get("end_time")
                    detalization = f"{start_t}–{end_t}" if start_t and end_t else "Время не указано"
            elif record_type == RECORD_TYPE_OB:
                segments = ob_segments_by_id.get(row["sync_id"], [])
                start_t = row["start_time"] if "start_time" in row.keys() else None
                end_t = row["end_time"] if "end_time" in row.keys() else None
                detalization = format_ob_detail(start_t, end_t, hrs, segments)
                if not detalization and segments:
                    detalization = f"{segments[0]['start_time']}–{segments[-1]['end_time']} ({format_quantity(hrs, '.')} ч)"
                detail_tooltip = "; ".join(
                    f"{segment['segment_date']} {segment['start_time']}–{segment['end_time']} "
                    f"{segment['hours']:.2f} ч, +{segment['premium_percent']:.0f}%, "
                    f"×{segment['multiplier']:.2f}, {segment['amount']:.2f} kr"
                    for segment in segments
                )
            elif record_type == RECORD_TYPE_ATF:
                detalization = "АТФ (p1000)"
            elif record_type == RECORD_TYPE_SICK:
                detalization = "Больничный (p1001)"
            elif record_type == RECORD_TYPE_VACATION:
                detalization = "Отпуск / Semestertimmar (p1002)"
            elif record_type == RECORD_TYPE_HOLIDAY:
                detalization = "Красные дни / Röda dagar (p1004)"
            
            it_date = QTableWidgetItem(str(date))
            it_date.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            it_emp = QTableWidgetItem(str(emp))
            it_type = QTableWidgetItem(record_type_short_label(record_type))
            it_type.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            it_hrs = QTableWidgetItem(format_quantity(hrs, ".") + " ч")
            it_hrs.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            it_det = QTableWidgetItem(str(detalization))
            if detail_tooltip:
                it_det.setToolTip(detail_tooltip)
            it_comm = QTableWidgetItem(str(comment))
            it_comm.setToolTip(str(comment))

            status, colors = shift_billing_status(row) if record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB) else ("—", None)
            status_item = QTableWidgetItem(status)
            details = (it_det, it_hrs, it_comm, QTableWidgetItem("")) if activity_only else (it_type, it_hrs, it_det, it_comm)
            for column, item in enumerate((it_date, it_emp, *details, status_item)):
                if colors:
                    desktop_theme.item_color(item, colors[0])
                    desktop_theme.item_color(item, colors[1], foreground=True)
                self.table_dagbok.setItem(row_idx, column, item)

        desktop_theme.refresh_table_item_colors(self.table_dagbok)
        worked_hours = totals[RECORD_TYPE_WORK] + totals[RECORD_TYPE_OB]
        self.dag_total_hours_lbl.setText(f"<b>Работа: {format_quantity(worked_hours, '.')} ч</b>")
        self.dag_total_atf_lbl.setText(f"<b>АТФ: {totals[RECORD_TYPE_ATF]:.1f} ч</b>")
        self.dag_total_sick_lbl.setText(f"<b>Больничный: {totals[RECORD_TYPE_SICK]:.1f} ч</b>")
        self.dag_total_vacation_lbl.setText(f"<b>Отпуск: {totals[RECORD_TYPE_VACATION]:.1f} ч</b>")
        self.dag_total_holiday_lbl.setText(f"<b>Красные дни: {totals[RECORD_TYPE_HOLIDAY]:.1f} ч</b>")
        self.dag_total_ob_lbl.setText(f"<b>В том числе записи OB: {totals[RECORD_TYPE_OB]:.2f} ч</b>")

    def export_dagbok_to_pdf(self):
        self._export_customer_report_pdf(journal_only=True)

    def setup_objects_tab(self):
        layout = QVBoxLayout(self.tab_objects)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        controls = QFrame()
        controls.setObjectName("card")
        controls_layout = QVBoxLayout(controls)
        filter_row = QHBoxLayout()
        self.object_search = QLineEdit()
        self.object_search.setPlaceholderText("Поиск по названию или маркировке")
        self.object_search.textChanged.connect(self.load_objects_table)
        self.object_filter_company = QComboBox()
        self.object_filter_company.addItem("Все фирмы", None)
        self.object_filter_company.currentIndexChanged.connect(self.load_objects_table)
        self.show_archived_objects_check = QCheckBox("Показать архивные")
        self.show_archived_objects_check.toggled.connect(self.load_objects_table)
        self.object_counts_label = QLabel()
        filter_row.addWidget(self.object_search, 2)
        filter_row.addWidget(self.object_filter_company, 1)
        filter_row.addWidget(self.show_archived_objects_check)
        filter_row.addWidget(self.object_counts_label)
        controls_layout.addLayout(filter_row)

        add_row = QHBoxLayout()
        self.new_obj_comp_cb = QComboBox()
        self.load_companies_into_combobox(self.new_obj_comp_cb)
        self.new_obj_name_input = QLineEdit()
        self.new_obj_name_input.setPlaceholderText("Объект / адрес")
        self.new_obj_mark_input = QLineEdit()
        self.new_obj_mark_input.setPlaceholderText("Markning")
        self.new_obj_mark_input.setMaximumWidth(130)
        self.new_obj_rate_input = QLineEdit()
        self.new_obj_rate_input.setPlaceholderText("SEK/ч")
        self.new_obj_rate_input.setMaximumWidth(110)
        self.new_obj_trans_input = QLineEdit()
        self.new_obj_trans_input.setPlaceholderText("Транспорт, SEK")
        self.new_obj_trans_input.setMaximumWidth(135)
        add_obj_btn = QPushButton("Добавить объект")
        add_obj_btn.clicked.connect(self.add_object)
        add_row.addWidget(self.new_obj_comp_cb, 1)
        add_row.addWidget(self.new_obj_name_input, 2)
        add_row.addWidget(self.new_obj_mark_input)
        add_row.addWidget(self.new_obj_rate_input)
        add_row.addWidget(self.new_obj_trans_input)
        add_row.addWidget(add_obj_btn)
        controls_layout.addLayout(add_row)
        desktop_theme.adapt_box_layout(controls, filter_row, compact_width=980)
        desktop_theme.adapt_box_layout(controls, add_row, compact_width=1050)
        layout.addWidget(controls)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.objects_splitter = splitter
        object_list = QFrame()
        object_list.setObjectName("card")
        object_list_layout = QVBoxLayout(object_list)
        object_list_layout.setContentsMargins(8, 8, 8, 8)
        object_list_layout.addWidget(QLabel("<b>Строительные объекты</b>"))
        self.table_objects = QTableWidget()
        self.table_objects.setColumnCount(6)
        self.table_objects.setHorizontalHeaderLabels([
            "Фирма", "Объект / адрес", "Markning", "Ставка, SEK/ч",
            "Транспорт, SEK/выезд", "Состояние",
        ])
        obj_header = self.table_objects.horizontalHeader()
        for column in range(6):
            obj_header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
        obj_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column, width in ((0, 130), (2, 90), (3, 110), (4, 125), (5, 110)):
            self.table_objects.setColumnWidth(column, width)
        self.table_objects.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_objects.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table_objects.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        self.table_objects.setAlternatingRowColors(True)
        self.table_objects.setMinimumHeight(230)
        self.table_objects.cellChanged.connect(self.on_object_cell_changed)
        self.table_objects.itemSelectionChanged.connect(self.update_object_archive_action)
        self.table_objects.itemSelectionChanged.connect(self.load_object_overview)
        object_list_layout.addWidget(self.table_objects)
        self.object_archive_button = QPushButton("Выберите объект")
        self.object_archive_button.setObjectName("secondaryAction")
        self.object_archive_button.setEnabled(False)
        self.object_archive_button.clicked.connect(self.toggle_object_archive)
        object_list_layout.addWidget(self.object_archive_button)
        splitter.addWidget(object_list)

        detail = QFrame()
        detail.setObjectName("card")
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(16, 16, 16, 16)
        detail_layout.setSpacing(10)
        heading = QHBoxLayout()
        heading.setSpacing(12)
        self.object_detail_title = QLabel("Выберите объект слева")
        self.object_detail_title.setTextFormat(Qt.TextFormat.PlainText)
        self.object_detail_title.setStyleSheet("font-size: 24px; font-weight: 700")
        self.object_detail_title.setWordWrap(True)
        self.object_detail_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.object_detail_mark = QLabel()
        self.object_detail_mark.setTextFormat(Qt.TextFormat.PlainText)
        self.object_detail_mark.setWordWrap(True)
        self.object_detail_mark.setMaximumWidth(140)
        desktop_theme.apply_style(
            self.object_detail_mark,
            "background-color: #313c4e; color: #63b3ed; border: 1px solid #3f4c60; "
            "border-radius: 6px; padding: 4px 8px; font-weight: 600;",
        )
        self.object_detail_mark.hide()
        heading.addWidget(self.object_detail_title, 1)
        heading.addWidget(self.object_detail_mark, 0, Qt.AlignmentFlag.AlignTop)
        detail_layout.addLayout(heading)
        self.object_detail_company = QLabel()
        self.object_detail_company.setTextFormat(Qt.TextFormat.PlainText)
        self.object_detail_company.setWordWrap(True)
        self.object_detail_company.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        desktop_theme.apply_style(
            self.object_detail_company, "color: #a0aec0; font-size: 13px; font-weight: 600;",
        )
        detail_layout.addWidget(self.object_detail_company)
        self.object_detail_meta = QLabel()
        self.object_detail_meta.setWordWrap(True)
        self.object_section_tabs = QTabWidget()
        self.object_section_tabs.setUsesScrollButtons(True)
        self.object_section_tabs.setElideMode(Qt.TextElideMode.ElideNone)
        overview_page = QWidget()
        overview_layout = QVBoxLayout(overview_page)
        overview_layout.setContentsMargins(4, 12, 4, 4)
        overview_layout.setSpacing(10)

        period_row = QHBoxLayout()
        self.object_all_period = QCheckBox("За весь объект")
        self.object_all_period.setChecked(True)
        self.object_date_from = create_date_field(QDate.currentDate().toString("yyyy-MM-dd"))
        self.object_date_to = create_date_field(QDate.currentDate().toString("yyyy-MM-dd"))
        self.object_all_period.toggled.connect(self._object_period_changed)
        self.object_date_from.dateChanged.connect(self.load_object_overview)
        self.object_date_to.dateChanged.connect(self.load_object_overview)
        self.object_date_from.setEnabled(False)
        self.object_date_to.setEnabled(False)
        period_row.addWidget(self.object_all_period)
        date_range = QWidget()
        date_range_layout = QHBoxLayout(date_range)
        date_range_layout.setContentsMargins(0, 0, 0, 0)
        date_range_layout.addWidget(QLabel("с"))
        date_range_layout.addWidget(self.object_date_from)
        date_range_layout.addWidget(QLabel("по"))
        date_range_layout.addWidget(self.object_date_to)
        period_row.addWidget(date_range)
        desktop_theme.adapt_box_layout(overview_page, period_row, compact_width=650)
        overview_layout.addLayout(period_row)
        self.object_period_caption = QLabel("Период: за весь объект")
        self.object_period_caption.setWordWrap(True)
        self.object_period_caption.setStyleSheet("font-weight: 600")
        overview_layout.addWidget(self.object_period_caption)

        self.object_overview_status = QLabel("Выберите объект слева")
        self.object_overview_status.setWordWrap(True)
        overview_layout.addWidget(self.object_overview_status)
        from offer_overview_ui import OfferOverview
        from issued_invoice_history import open_history
        self.offer_overview = OfferOverview()
        self.offer_overview.changed.connect(self.load_object_overview)
        self.offer_overview.history_requested.connect(lambda local_id: open_history(self, local_id))
        overview_layout.addWidget(self.offer_overview)
        metrics = QHBoxLayout()
        metrics.setSpacing(10)
        self.object_hours_value = QLabel("—")
        self.object_employees_value = QLabel("—")
        self.object_work_cost_value = QLabel("—")
        self.object_expense_gross_value = QLabel("—")
        self.object_expense_net_value = QLabel("—")
        self.object_expense_vat_value = QLabel("—")
        for label, value, note, detail_label, detail_value, extra_label, extra_value in (
            ("Рабочие часы", self.object_hours_value, "Часы работы и OB, без повторного учёта.",
             "Сотрудников за период", self.object_employees_value, "", None),
            ("Расчёт клиенту", self.object_work_cost_value,
             "SEK · без НДС\nРабота / фиксированная цена и OB. Транспорт в этот показатель не входит.",
             "", None, "", None),
            ("Подтверждённые расходы", self.object_expense_gross_value,
             "С НДС · только подтверждённые доли объекта.\nВалюты показаны раздельно.",
             "Нетто доли объекта", self.object_expense_net_value,
             "НДС доли объекта", self.object_expense_vat_value),
        ):
            metric = QFrame()
            metric.setObjectName("objectMetric")
            desktop_theme.apply_style(
                metric, "QFrame#objectMetric { background-color: #252d38; "
                "border: 1px solid #3f4c60; border-radius: 10px; }",
            )
            metric_layout = QVBoxLayout(metric)
            metric_layout.setContentsMargins(14, 12, 14, 12)
            metric_layout.setSpacing(6)
            caption = QLabel(label)
            caption.setWordWrap(True)
            desktop_theme.apply_style(caption, "color: #a0aec0; font-weight: 600;")
            value.setWordWrap(True)
            value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            desktop_theme.apply_style(value, "color: #63b3ed; font-size: 23px; font-weight: 700;")
            explanation = QLabel(note)
            explanation.setWordWrap(True)
            desktop_theme.apply_style(explanation, "color: #a0aec0;")
            metric_layout.addWidget(caption)
            metric_layout.addWidget(value)
            metric_layout.addWidget(explanation)
            for sublabel, subvalue in (
                (detail_label, detail_value), (extra_label, extra_value),
            ):
                if subvalue is None:
                    continue
                subcaption = QLabel(sublabel)
                subcaption.setWordWrap(True)
                desktop_theme.apply_style(subcaption, "color: #a0aec0;")
                subvalue.setWordWrap(True)
                subvalue.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                metric_layout.addWidget(subcaption)
                metric_layout.addWidget(subvalue)
            metric_layout.addStretch(1)
            metrics.addWidget(metric, 1)
        desktop_theme.adapt_box_layout(overview_page, metrics, compact_width=760)
        overview_layout.addLayout(metrics)
        self.object_expense_status = QLabel(
            "Расходы учитываются только по подтверждённым долям распределения."
        )
        self.object_expense_status.setWordWrap(True)

        actions = QHBoxLayout()
        self.object_shifts_button = QPushButton("Смены")
        self.object_expenses_button = QPushButton("Расходы")
        self.object_report_button = QPushButton("Отчёт")
        self.object_full_report_button = QPushButton("Полный отчёт по объекту")
        self.object_shifts_button.clicked.connect(self.open_selected_object_shifts)
        self.object_expenses_button.clicked.connect(self.open_selected_object_expenses)
        self.object_report_button.clicked.connect(self.open_selected_object_report)
        self.object_full_report_button.clicked.connect(self.open_full_object_report_dialog)
        self.object_full_report_button.setObjectName("primaryAction")
        for button in (
            self.object_shifts_button, self.object_expenses_button, self.object_report_button,
            self.object_full_report_button,
        ):
            if button is not self.object_full_report_button:
                button.setObjectName("secondaryAction")
            actions.addWidget(button)
        desktop_theme.adapt_box_layout(overview_page, actions, compact_width=520)
        overview_layout.addLayout(actions)
        overview_layout.addWidget(self.object_expense_status)
        overview_layout.addWidget(self.object_detail_meta)
        customer_terms_button = QPushButton("Прежние клиентские условия…")
        customer_terms_button.setObjectName("customerTermsButton")
        customer_terms_button.clicked.connect(self.customer_terms_dialog)
        overview_layout.addWidget(customer_terms_button)
        overview_layout.addStretch(1)
        overview_scroll = QScrollArea()
        overview_scroll.setWidgetResizable(True)
        overview_scroll.setFrameShape(QFrame.Shape.NoFrame)
        overview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        overview_scroll.setWidget(overview_page)
        self.object_section_tabs.addTab(overview_scroll, "Обзор")
        from object_card_ui import ObjectAgreementsPage, ObjectDocumentsPage
        from object_photos_ui import ObjectPhotosPage
        from object_records import ObjectRecordStore

        self.object_record_store = ObjectRecordStore(
            desktop_auth.app_data_dir() / "object_documents",
            fetch_missing=lambda path, digest: self._profile_client().fetch_object(path, digest)
        )
        self.object_documents_page = ObjectDocumentsPage(self.object_record_store)
        self.offer_overview.documents_requested.connect(
            lambda: self.object_section_tabs.setCurrentWidget(self.object_documents_page))
        self.object_agreements_page = ObjectAgreementsPage(self.object_record_store)
        self.object_agreements_page.material_terms_button.clicked.connect(self.edit_object_material_terms)
        self.object_section_tabs.addTab(self.object_documents_page, "Документы")
        self.object_section_tabs.addTab(self.object_agreements_page, "Договорённости")
        def photo_headers():
            token = None if ISOLATED_CANDIDATE else desktop_auth.current_token()
            return dict(sync_headers(), Authorization=f"Bearer {token}") if token else {}

        self.object_photos_page = ObjectPhotosPage(CLOUD_URL, photo_headers)
        self.object_section_tabs.addTab(self.object_photos_page, "Фото объекта")
        self.object_section_tabs.currentChanged.connect(
            lambda index: self.load_object_overview() if index == 0 else None)
        detail_layout.addWidget(self.object_section_tabs, 1)
        splitter.addWidget(detail)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([650, 540])
        desktop_theme.adapt_splitter(
            self, splitter, compact_width=1080,
            wide_sizes=(650, 540), compact_sizes=(420, 420),
        )
        layout.addWidget(splitter, 1)

    def _object_period_changed(self, checked):
        self.object_date_from.setEnabled(not checked)
        self.object_date_to.setEnabled(not checked)
        self.load_object_overview()

    def setup_sprav_tab(self):
        layout = QVBoxLayout(self.tab_sprav)
        layout.setSpacing(10)
        layout.setContentsMargins(10, 10, 10, 10)

        top_layout = QHBoxLayout()
        top_layout.setSpacing(12)

        # Секция 1: Фирмы
        comp_card = QFrame()
        comp_card.setObjectName("card")
        comp_card_layout = QVBoxLayout(comp_card)
        comp_card_layout.setSpacing(6)
        comp_card_layout.addWidget(QLabel("<b>Фирмы (Заказчики):</b>"))
        
        comp_add_layout = QHBoxLayout()
        self.new_comp_input = QLineEdit()
        self.new_comp_input.setPlaceholderText("Название фирмы...")
        add_comp_btn = QPushButton("Добавить")
        add_comp_btn.clicked.connect(self.add_company)
        comp_add_layout.addWidget(self.new_comp_input, stretch=3)
        comp_add_layout.addWidget(add_comp_btn, stretch=1)
        comp_card_layout.addLayout(comp_add_layout)

        self.table_companies = QTableWidget()
        self.table_companies.setColumnCount(1)
        self.table_companies.setHorizontalHeaderLabels(["Фирма"])
        self.table_companies.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        comp_card_layout.addWidget(self.table_companies, stretch=1)

        del_comp_btn = QPushButton("Удалить фирму")
        del_comp_btn.setObjectName("danger")
        del_comp_btn.clicked.connect(self.delete_company)
        comp_card_layout.addWidget(del_comp_btn)
        top_layout.addWidget(comp_card, stretch=1)

        # Секция 2: Сотрудники
        emp_card = QFrame()
        emp_card.setObjectName("card")
        emp_card_layout = QVBoxLayout(emp_card)
        emp_card_layout.setSpacing(6)
        emp_card_layout.addWidget(QLabel("<b>Сотрудники:</b>"))
        
        emp_add_layout = QHBoxLayout()
        self.new_emp_input = QLineEdit()
        self.new_emp_input.setPlaceholderText("ФИО...")
        self.new_emp_rate_input = QLineEdit()
        self.new_emp_rate_input.setPlaceholderText("kr/ч...")
        self.new_emp_rate_input.setMinimumWidth(90)
        self.new_emp_rate_input.setMaximumWidth(130)
        add_emp_btn = QPushButton("Добавить")
        add_emp_btn.clicked.connect(self.add_or_update_employee)
        emp_add_layout.addWidget(self.new_emp_input, stretch=2)
        emp_add_layout.addWidget(self.new_emp_rate_input, stretch=1)
        emp_add_layout.addWidget(add_emp_btn)
        emp_card_layout.addLayout(emp_add_layout)
        desktop_theme.adapt_box_layout(emp_card, emp_add_layout, compact_width=520)

        employee_view_layout = QHBoxLayout()
        archive_filter_style = (
            "QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #718096; "
            "border-radius: 3px; background-color: #1A202C; } "
            "QCheckBox::indicator:checked { background-color: #3182CE; border-color: #90CDF4; }"
        )
        self.show_inactive_employees_check = QCheckBox("Показать неактивных")
        desktop_theme.apply_style(self.show_inactive_employees_check, archive_filter_style)
        self.show_inactive_employees_check.setChecked(False)
        self.show_inactive_employees_check.toggled.connect(
            lambda _checked: self.load_employees_table(refresh_status=False)
        )
        self.employee_counts_label = QLabel()
        employee_view_layout.addWidget(self.show_inactive_employees_check)
        employee_view_layout.addStretch()
        employee_view_layout.addWidget(self.employee_counts_label)
        emp_card_layout.addLayout(employee_view_layout)

        self.table_employees = QTableWidget()
        self.table_employees.setColumnCount(5)
        self.table_employees.setHorizontalHeaderLabels(["ФИО", "kr/ч", "Статус", "ПИН", "Карточка"])
        self.table_employees.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_employees.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table_employees.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_employees.itemSelectionChanged.connect(self.update_employee_status_action)
        from employee_cards_client import CardClient
        from employee_document_preview import EmployeePortraitPopup
        self._employee_portrait_ids = {}
        self.employee_portrait = EmployeePortraitPopup(
            self.table_employees, CardClient(get_db_connection),
            lambda item: self._employee_portrait_ids.get(item.data(Qt.ItemDataRole.UserRole)),
        )
        self.table_employees.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        emp_card_layout.addWidget(self.table_employees, stretch=1)

        emp_btn_layout = QHBoxLayout()
        self.employee_status_button = QPushButton("Деактивировать сотрудника")
        self.employee_status_button.setObjectName("danger")
        self.employee_status_button.setEnabled(False)
        self.employee_status_button.clicked.connect(self.toggle_employee_active)
        
        set_pin_btn = QPushButton("Задать ПИН")
        set_pin_btn.clicked.connect(self.reset_employee_pin_desktop)

        emp_btn_layout.addWidget(self.employee_status_button)
        emp_btn_layout.addWidget(set_pin_btn)
        emp_card_layout.addLayout(emp_btn_layout)
        from employee_cards_ui import open_employee_card, accountant_export, accountant_access
        card_actions = QHBoxLayout()
        open_card = QPushButton("Открыть карточку")
        open_card.setObjectName("open_employee_card")
        open_card.clicked.connect(lambda: open_employee_card(self))
        export_cards = QPushButton("Данные для бухгалтера")
        export_cards.setObjectName("export_employee_cards")
        export_cards.clicked.connect(lambda: accountant_export(self))
        card_actions.addWidget(open_card)
        card_actions.addWidget(export_cards)
        emp_card_layout.addLayout(card_actions)
        desktop_theme.adapt_box_layout(emp_card, card_actions, compact_width=520)
        card_access = QPushButton("Доступ бухгалтера…")
        card_access.clicked.connect(lambda: accountant_access(self))
        emp_card_layout.addWidget(card_access)
        top_layout.addWidget(emp_card, stretch=2)

        layout.addLayout(top_layout, stretch=1)
        desktop_theme.adapt_box_layout(self.tab_sprav, top_layout, compact_width=1040)

        service_card = QFrame()
        service_card.setObjectName("card")
        service_layout = QVBoxLayout(service_card)
        service_layout.addWidget(QLabel("<b>Служебные категории</b>"))
        service_layout.addWidget(QLabel(
            "Категории доступны при вводе времени отдельно от строительных объектов. "
            "Тип расчёта определяет учёт часов и не меняет формулы программы."
        ))
        service_actions = QHBoxLayout()
        self.service_category_add_button = QPushButton("Добавить категорию")
        self.service_category_add_button.clicked.connect(self.add_service_category)
        self.service_category_edit_button = QPushButton("Изменить категорию")
        self.service_category_edit_button.setEnabled(False)
        self.service_category_edit_button.clicked.connect(self.edit_service_category)
        self.service_category_archive_button = QPushButton("В архив")
        self.service_category_archive_button.setEnabled(False)
        self.service_category_archive_button.clicked.connect(self.toggle_service_category_archive)
        self.service_category_delete_button = QPushButton("Удалить")
        self.service_category_delete_button.setEnabled(False)
        self.service_category_delete_button.setToolTip(
            "Удаление не поддерживается общим протоколом синхронизации. "
            "Архивирование сохраняет ID и историю."
        )
        service_actions.addWidget(self.service_category_add_button)
        service_actions.addWidget(self.service_category_edit_button)
        service_actions.addWidget(self.service_category_archive_button)
        service_actions.addWidget(self.service_category_delete_button)
        service_actions.addStretch()
        service_layout.addLayout(service_actions)
        service_layout.addWidget(QLabel("<b>Встроенные расчётные категории</b>"))
        self.table_service_categories = QTableWidget()
        self.table_service_categories.setColumnCount(6)
        self.table_service_categories.setHorizontalHeaderLabels(
            ["Тип", "Фирма", "Название", "Маркировка", "Записей", "Состояние"]
        )
        self.table_service_categories.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_service_categories.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_service_categories.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table_service_categories.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.table_service_categories.horizontalHeader().setStretchLastSection(True)
        self.table_service_categories.itemSelectionChanged.connect(
            lambda: self._service_category_selection_changed(self.table_service_categories)
        )
        service_layout.addWidget(self.table_service_categories)
        service_layout.addWidget(QLabel("<b>Пользовательские категории</b>"))
        self.table_custom_service_categories = QTableWidget()
        self.table_custom_service_categories.setColumnCount(6)
        self.table_custom_service_categories.setHorizontalHeaderLabels(
            ["Тип расчёта", "Фирма", "Название", "Маркировка", "Записей", "Состояние"]
        )
        self.table_custom_service_categories.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_custom_service_categories.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_custom_service_categories.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table_custom_service_categories.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.table_custom_service_categories.horizontalHeader().setStretchLastSection(True)
        self.table_custom_service_categories.itemSelectionChanged.connect(
            lambda: self._service_category_selection_changed(self.table_custom_service_categories)
        )
        service_layout.addWidget(self.table_custom_service_categories)
        service_layout.addWidget(QLabel(
            "Удаление недоступно из-за общего каталога синхронизации; архивирование сохраняет "
            "ссылки и историю. Категорию без устойчивой связи сначала нужно синхронизировать."
        ))
        layout.addWidget(service_card)

    def load_companies_into_combobox(self, cb):
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM companies ORDER BY name")
        rows = cursor.fetchall()
        conn.close()
        if not desktop_ui.combo_items_need_refresh(cb, [(row[0],) for row in rows]):
            return
        current_val = cb.currentText()
        signals_blocked = cb.blockSignals(True)
        cb.clear()
        for row in rows:
            cb.addItem(row[0])
        if current_val:
            idx = cb.findText(current_val)
            cb.setCurrentIndex(idx)
        cb.blockSignals(signals_blocked)

    def add_company(self):
        comp_name = self.new_comp_input.text().strip()
        if not comp_name:
            return
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("INSERT INTO companies (name) VALUES (?)", (comp_name,))
            conn.commit()
        except sqlite3.IntegrityError:
            pass
        conn.close()
        self.new_comp_input.clear()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def load_companies_table(self):
        if hasattr(self, 'table_companies'):
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM companies ORDER BY name")
            rows = cursor.fetchall()
            conn.close()
            expected_rows = {
                str(row[0]): ((str(row[0]),), (), ("",))
                for row in rows
            }
            if self._catalog_table_matches(self.table_companies, expected_rows):
                return
            view_state = self._capture_catalog_table_view(self.table_companies)
            table = self.table_companies
            was_blocked = table.blockSignals(True)
            was_enabled = table.updatesEnabled()
            table.setUpdatesEnabled(False)
            was_sorting = table.isSortingEnabled()
            sort_column = table.horizontalHeader().sortIndicatorSection()
            sort_order = table.horizontalHeader().sortIndicatorOrder()
            table.setSortingEnabled(False)
            try:
                table.setRowCount(len(rows))
                for row_idx, row in enumerate(rows):
                    item = QTableWidgetItem(row[0])
                    item.setData(Qt.ItemDataRole.UserRole, str(row[0]))
                    table.setItem(row_idx, 0, item)
            finally:
                table.setSortingEnabled(was_sorting)
                if was_sorting and sort_column >= 0:
                    table.sortItems(sort_column, sort_order)
                table.blockSignals(was_blocked)
                table.setUpdatesEnabled(was_enabled)
            self._restore_catalog_table_view(table, view_state)

    @staticmethod
    def _catalog_table_matches(table, expected_rows):
        if table.rowCount() != len(expected_rows):
            return False
        actual_rows = {}
        for row_index in range(table.rowCount()):
            identity_item = table.item(row_index, 0)
            if identity_item is None:
                return False
            identity = identity_item.data(Qt.ItemDataRole.UserRole)
            expected = expected_rows.get(identity)
            if identity is None or expected is None:
                return False
            values = []
            tooltips = []
            for column in range(table.columnCount()):
                item = table.item(row_index, column)
                if item is None:
                    return False
                values.append(item.text())
                tooltips.append(item.toolTip())
            metadata = tuple(
                identity_item.data(Qt.ItemDataRole.UserRole + role_index + 1)
                for role_index in range(len(expected[1]))
            )
            actual_rows[identity] = (tuple(values), metadata, tuple(tooltips))
        return actual_rows == expected_rows

    @staticmethod
    def _capture_catalog_table_view(table):
        selected_ids = []
        for index in table.selectionModel().selectedRows():
            item = table.item(index.row(), 0)
            identity = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
            if identity is not None:
                selected_ids.append(identity)
        current_index = table.selectionModel().currentIndex()
        current_item = table.item(current_index.row(), 0) if current_index.isValid() else None
        current_id = current_item.data(Qt.ItemDataRole.UserRole) if current_item is not None else None
        return {
            "selected_ids": selected_ids,
            "current_id": current_id,
            "current_column": current_index.column() if current_index.isValid() else 0,
            "vertical_scroll": table.verticalScrollBar().value(),
            "horizontal_scroll": table.horizontalScrollBar().value(),
            "sorting": table.isSortingEnabled(),
            "sort_column": table.horizontalHeader().sortIndicatorSection(),
            "sort_order": table.horizontalHeader().sortIndicatorOrder(),
        }

    @staticmethod
    def _restore_catalog_table_view(table, state):
        if state["sorting"]:
            table.setSortingEnabled(True)
            if state["sort_column"] >= 0:
                table.sortItems(state["sort_column"], state["sort_order"])
        rows_by_id = {}
        for row_index in range(table.rowCount()):
            item = table.item(row_index, 0)
            identity = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
            if identity is not None:
                rows_by_id[identity] = row_index

        selection_model = table.selectionModel()
        selection_model.clearSelection()
        selection_model.clearCurrentIndex()
        current_row = rows_by_id.get(state["current_id"])
        if current_row is not None:
            current_column = min(state["current_column"], max(0, table.columnCount() - 1))
            selection_model.setCurrentIndex(
                table.model().index(current_row, current_column),
                QItemSelectionModel.SelectionFlag.NoUpdate,
            )
        for identity in state["selected_ids"]:
            row_index = rows_by_id.get(identity)
            if row_index is not None:
                selection_model.select(
                    table.model().index(row_index, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
                )

        def restore_scroll_position():
            if sip.isdeleted(table):
                return
            vertical = table.verticalScrollBar()
            horizontal = table.horizontalScrollBar()
            vertical.setValue(min(state["vertical_scroll"], vertical.maximum()))
            horizontal.setValue(min(state["horizontal_scroll"], horizontal.maximum()))

        QTimer.singleShot(0, restore_scroll_position)

    def delete_company(self):
        selected = self.table_companies.currentRow()
        if selected < 0:
            return
        comp_name = self.table_companies.item(selected, 0).text()
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('DELETE FROM companies WHERE name = ?', (comp_name,))
        conn.commit()
        conn.close()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def add_object(self):
        comp = self.new_obj_comp_cb.currentText().strip()
        name = self.new_obj_name_input.text().strip()
        mark = self.new_obj_mark_input.text().strip()
        rate_val = parse_float(self.new_obj_rate_input.text(), 0.0)
        trans_rate_val = parse_float(self.new_obj_trans_input.text(), 0.0)
        
        if not name or not comp:
            QMessageBox.warning(self, "Ошибка", "Выберите фирму и укажите название объекта!")
            return
        if any(matches_special_object(name, mark, reference) for reference in SPECIAL_OBJECTS.values()):
            QMessageBox.warning(
                self, "Служебная категория",
                "Эта маркировка относится к служебной категории и не может быть создана как объект.",
            )
            return
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            existing = cursor.execute(
                "SELECT id, sync_id, is_active FROM objects WHERE name = ? AND company = ?",
                (name, comp),
            ).fetchone()
            if existing and not existing["sync_id"]:
                raise ValueError("Эта legacy-запись ещё не связана с сервером. Сначала выполните явное сопоставление.")
            if existing:
                cursor.execute(
                    "UPDATE objects SET markning = ?, rate = ?, transport_rate = ?, is_active = 1 WHERE id = ?",
                    (mark, rate_val, trans_rate_val, int(existing["id"])),
                )
                operation = "activate" if not existing["is_active"] else "upsert"
                enqueue_object_sync_event(cursor, int(existing["id"]), operation)
            else:
                cursor.execute("""
                    INSERT INTO objects (name, markning, company, rate, transport_rate, sync_id, is_active)
                    VALUES (?, ?, ?, ?, ?, ?, 1)
                """, (name, mark, comp, rate_val, trans_rate_val, str(uuid.uuid4())))
                enqueue_object_sync_event(cursor, int(cursor.lastrowid), "upsert")
            conn.commit()
        except Exception as e:
            conn.rollback()
            QMessageBox.critical(self, "Ошибка", f"Не удалось добавить объект: {e}")
            conn.close()
            return
        conn.close()
        self.new_obj_name_input.clear()
        self.new_obj_mark_input.clear()
        self.new_obj_rate_input.clear()
        self.new_obj_trans_input.clear()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def on_object_cell_changed(self, row, col):
        if col in [1, 2, 3, 4]:
            conn = None
            try:
                name_item = self.table_objects.item(row, 1)
                mark_item = self.table_objects.item(row, 2)
                if not name_item or not mark_item:
                    return
                rate_item = self.table_objects.item(row, 3)
                trans_item = self.table_objects.item(row, 4)
                if not rate_item or not trans_item:
                    return
                object_item = self.table_objects.item(row, 0)
                object_id = int(object_item.data(Qt.ItemDataRole.UserRole))
                name = name_item.text().strip()
                mark = mark_item.text().strip()
                if not name or len(name) > 200 or len(mark) > 50:
                    raise ValueError("Название должно содержать до 200 символов, markning — до 50.")
                if any(matches_special_object(name, mark, reference) for reference in SPECIAL_OBJECTS.values()):
                    raise ValueError("Служебные категории нельзя редактировать как строительные объекты.")
                new_rate = parse_float(rate_item.text(), 0.0)
                new_trans = parse_float(trans_item.text(), 0.0)
                if not 0 <= new_rate <= 100000 or not 0 <= new_trans <= 100000:
                    raise ValueError("Ставки должны быть в диапазоне от 0 до 100000.")

                conn = get_db_connection()
                cursor = conn.cursor()
                cursor.execute("BEGIN IMMEDIATE")
                object_state = cursor.execute(
                    "SELECT sync_id, is_active, sync_version FROM objects WHERE id = ?", (object_id,)
                ).fetchone()
                if object_state is None:
                    raise ValueError("Объект больше не существует. Обновите список.")
                if not object_state["sync_id"]:
                    raise ValueError("Объект ещё не связан с сервером; дождитесь синхронизации.")
                if not object_state["is_active"]:
                    raise ValueError("Объект находится в архиве. Сначала восстановите его.")
                expected_revision = object_item.data(Qt.ItemDataRole.UserRole + 1)
                expected_sync_id = object_item.data(Qt.ItemDataRole.UserRole + 2)
                if (expected_revision != object_state["sync_version"]
                        or expected_sync_id != object_state["sync_id"]):
                    raise ValueError(
                        f"Объект изменился после загрузки таблицы. Введённый markning «{mark}» "
                        "не применён; проверьте обновлённую запись и повторите изменение."
                    )
                column_name, new_value = {
                    1: ("name", name), 2: ("markning", mark),
                    3: ("rate", new_rate), 4: ("transport_rate", new_trans),
                }[col]
                if col == 1:
                    ensure_object_name_history(cursor)
                cursor.execute(
                    f"UPDATE objects SET {column_name} = ? "
                    "WHERE id = ? AND sync_id = ? AND sync_version = ? AND is_active = 1",
                    (new_value, object_id, expected_sync_id, expected_revision),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Состояние объекта изменилось; обновите список и повторите действие.")
                event = enqueue_object_sync_event(cursor, object_id, "upsert")
                conn.commit()
                object_item.setData(Qt.ItemDataRole.UserRole + 1, event["revision"])
                self._object_edit_sync_pending = True
            except Exception as error:
                if conn is not None:
                    conn.rollback()
                QMessageBox.warning(self, "Объект", f"Изменение не сохранено: {error}")
                QTimer.singleShot(0, self.load_objects_table)
                return
            finally:
                if conn is not None:
                    conn.close()
            self.load_object_overview()
            self.background_sync_with_cloud()

    def delete_object(self):
        selected = self.table_objects.currentRow()
        if selected < 0:
            return
        object_item = self.table_objects.item(selected, 0)
        object_id = int(object_item.data(Qt.ItemDataRole.UserRole))
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            object_state = cursor.execute(
                "SELECT sync_id, is_active FROM objects WHERE id = ?", (object_id,)
            ).fetchone()
            if object_state and object_state["is_active"]:
                cursor.execute("UPDATE objects SET is_active = 0 WHERE id = ?", (object_id,))
                if object_state["sync_id"]:
                    enqueue_object_sync_event(cursor, object_id, "deactivate")
            conn.commit()
        except Exception as error:
            conn.rollback()
            QMessageBox.critical(self, "Ошибка", f"Не удалось архивировать объект: {error}")
            conn.close()
            return
        conn.close()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def link_legacy_object(self):
        selected = self.table_objects.currentRow()
        if selected < 0:
            return
        object_item = self.table_objects.item(selected, 0)
        object_id = int(object_item.data(Qt.ItemDataRole.UserRole))
        conn = get_db_connection()
        row = conn.execute(
            "SELECT name, markning, company, sync_id, rate, transport_rate, is_active, sync_version "
            "FROM objects WHERE id = ?",
            (object_id,),
        ).fetchone()
        conn.close()
        if row is None or row["sync_id"]:
            QMessageBox.information(self, "Сопоставление объекта", "Выберите legacy-запись без серверной связи.")
            return
        try:
            payload = request_expense_api("GET", "/api/expense-objects?include_inactive=1")
        except Exception as error:
            QMessageBox.warning(self, "Сопоставление объекта", f"Не удалось загрузить серверный справочник: {error}")
            return
        candidates = exact_legacy_object_candidates(
            payload.get("objects", []), row["company"], row["name"], row["markning"]
        )
        if len(candidates) != 1:
            QMessageBox.information(
                self,
                "Сопоставление объекта",
                "Нет единственной несвязанной серверной записи с точным совпадением фирмы, названия и markning. Изменения не внесены.",
            )
            return
        candidate = candidates[0]
        local_rate = float(row["rate"] or 0.0)
        local_transport = float(row["transport_rate"] or 0.0)
        server_rate = float(candidate.get("rate") or 0.0)
        server_transport = float(candidate.get("transport_rate") or 0.0)
        rates_compatible = (
            (local_rate == server_rate or (server_rate == 0 and local_rate > 0))
            and (local_transport == server_transport or (server_transport == 0 and local_transport > 0))
        )
        if (
            int(bool(row["is_active"])) != int(bool(candidate.get("is_active", 1)))
            or int(row["sync_version"] or 0) != int(candidate.get("sync_version") or 0)
            or int(candidate.get("sync_version") or 0) != 0
            or not rates_compatible
        ):
            QMessageBox.information(
                self,
                "Сопоставление объекта",
                "Состояния или ненулевые ставки различаются; запись оставлена без изменений.",
            )
            return
        confirmation = QMessageBox.question(
            self,
            "Подтвердить связь",
            f"Связать «{row['name']}» с серверным ID {candidate['id']}? "
            f"Локальные ставки {local_rate:g}/{local_transport:g} сохранятся; "
            "нулевые серверные ставки будут заменены локальными.",
        )
        if confirmation != QMessageBox.StandardButton.Yes:
            return
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            current = cursor.execute(
                "SELECT sync_id FROM objects WHERE id = ?", (object_id,)
            ).fetchone()
            if current is None or current["sync_id"]:
                raise ValueError("Локальная запись уже была связана или удалена.")
            enqueue_object_sync_event(cursor, object_id, "link_legacy", {
                "sync_id": str(uuid.uuid4()),
                "server_object_id": int(candidate["id"]),
                "expected_server_name": candidate["name"],
                "expected_server_company": candidate["company"],
                "expected_server_markning": candidate.get("markning") or "",
                "expected_server_rate": server_rate,
                "expected_server_transport_rate": server_transport,
                "expected_server_is_active": int(bool(candidate.get("is_active", 1))),
                "expected_server_revision": int(candidate.get("sync_version") or 0),
            })
            conn.commit()
        except Exception as error:
            conn.rollback()
            QMessageBox.warning(self, "Сопоставление объекта", f"Связь не поставлена в очередь: {error}")
            conn.close()
            return
        conn.close()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def _refresh_shift_object_filter(self, cursor):
        if self.filter_obj.view().isVisible():
            return
        selected = self.filter_obj.currentData()
        company = self.filter_comp.currentText()
        query = "SELECT sync_id, name, company FROM objects WHERE is_active = 1"
        params = ()
        if company and company != "-- Все фирмы --":
            query += " AND company = ?"
            params = (company,)
        rows = cursor.execute(query + " ORDER BY company, name, id", params).fetchall()
        items = [("-- Все объекты --", None)] + [
            (f"{row[1]} · {row[2]}", row[0]) for row in rows if row[0]
        ]
        if desktop_ui.combo_items_need_refresh(self.filter_obj, items):
            blocked = self.filter_obj.blockSignals(True)
            try:
                self.filter_obj.clear()
                for label, value in items:
                    self.filter_obj.addItem(label, value)
                self.filter_obj.setCurrentIndex(max(0, self.filter_obj.findData(selected)))
            finally:
                self.filter_obj.blockSignals(blocked)

    def load_dropdowns(self, refresh_tables=True):
        conn = get_db_connection()
        cursor = conn.cursor()

        if hasattr(self, 'emp_cb'):
            cursor.execute("SELECT name FROM employees WHERE is_active = 1 ORDER BY name")
            people = [row[0] for row in cursor.fetchall()]
            if desktop_ui.combo_items_need_refresh(self.emp_cb, [(name,) for name in people]):
                selected = self.emp_cb.currentText()
                self.emp_cb.clear()
                self.emp_cb.addItems(people)
                index = self.emp_cb.findText(selected)
                if index >= 0:
                    self.emp_cb.setCurrentIndex(index)

        if hasattr(self, 'bal_emp_cb'):
            cursor.execute("SELECT name FROM employees ORDER BY name")
            balance_people = [row[0] for row in cursor.fetchall()]
            current_people = [
                self.bal_emp_cb.itemText(index) for index in range(self.bal_emp_cb.count())
            ]
            # Rebuilding an open popup resets its scroll and highlighted employee.
            if not self.bal_emp_cb.view().isVisible() and current_people != balance_people:
                selected_balance_person = self.bal_emp_cb.currentText()
                blocked = self.bal_emp_cb.blockSignals(True)
                try:
                    self.bal_emp_cb.clear()
                    self.bal_emp_cb.addItems(balance_people)
                    if selected_balance_person:
                        self.bal_emp_cb.setCurrentText(selected_balance_person)
                finally:
                    self.bal_emp_cb.blockSignals(blocked)

        if hasattr(self, 'filter_emp') and not self.filter_emp.view().isVisible():
            curr_emp = self.filter_emp.currentText()
            cursor.execute("SELECT name FROM employees ORDER BY name")
            items = ["-- Все сотрудники --"] + [row[0] for row in cursor.fetchall()]
            if desktop_ui.combo_items_need_refresh(self.filter_emp, [(name,) for name in items]):
                blocked = self.filter_emp.blockSignals(True)
                try:
                    self.filter_emp.clear()
                    self.filter_emp.addItems(items)
                    idx = self.filter_emp.findText(curr_emp)
                    if idx >= 0:
                        self.filter_emp.setCurrentIndex(idx)
                finally:
                    self.filter_emp.blockSignals(blocked)

        if hasattr(self, 'filter_comp') and not self.filter_comp.view().isVisible():
            curr_comp = self.filter_comp.currentText()
            cursor.execute("SELECT name FROM companies ORDER BY name")
            items = ["-- Все фирмы --"] + [row[0] for row in cursor.fetchall()]
            if desktop_ui.combo_items_need_refresh(self.filter_comp, [(name,) for name in items]):
                blocked = self.filter_comp.blockSignals(True)
                try:
                    self.filter_comp.clear()
                    self.filter_comp.addItems(items)
                    idx = self.filter_comp.findText(curr_comp)
                    if idx >= 0:
                        self.filter_comp.setCurrentIndex(idx)
                finally:
                    self.filter_comp.blockSignals(blocked)

        if hasattr(self, 'filter_obj') and not self.filter_obj.view().isVisible():
            self._refresh_shift_object_filter(cursor)

        if hasattr(self, "object_filter_company"):
            selected_company = self.object_filter_company.currentData()
            companies = [row[0] for row in cursor.execute(
                "SELECT name FROM companies ORDER BY name"
            ).fetchall()]
            expected_companies = [("Все фирмы", None)] + [(name, name) for name in companies]
            current_companies = [
                (self.object_filter_company.itemText(index), self.object_filter_company.itemData(index))
                for index in range(self.object_filter_company.count())
            ]
            if current_companies != expected_companies:
                blocked = self.object_filter_company.blockSignals(True)
                self.object_filter_company.clear()
                for label, value in expected_companies:
                    self.object_filter_company.addItem(label, value)
                index = self.object_filter_company.findData(selected_company)
                self.object_filter_company.setCurrentIndex(max(0, index))
                self.object_filter_company.blockSignals(blocked)

        for cb in [getattr(self, 'comp_cb', None), getattr(self, 'inv_comp_cb', None), getattr(self, 'dag_comp_cb', None), getattr(self, 'new_obj_comp_cb', None)]:
            if cb is not None:
                self.load_companies_into_combobox(cb)

        if hasattr(self, 'obj_cb') and hasattr(self, 'comp_cb'):
            record_type = self.record_type_cb.currentData() if hasattr(self, 'record_type_cb') else RECORD_TYPE_WORK
            self.load_objects_for_company(self.comp_cb.currentText(), self.obj_cb, record_type)

        if hasattr(self, 'inv_obj_cb') and hasattr(self, 'inv_comp_cb'):
            self.load_invoice_objects(self.inv_comp_cb.currentText())

        if hasattr(self, 'dag_obj_cb') and hasattr(self, 'dag_comp_cb'):
            self.load_objects_for_company(self.dag_comp_cb.currentText(), self.dag_obj_cb)

        conn.close()

        if refresh_tables and hasattr(self, 'table_employees'):
            self.load_employees_table()
        if (refresh_tables and hasattr(self, 'table_objects')
                and self.tabs.currentIndex() == 5):
            self.load_objects_table()
        if refresh_tables and hasattr(self, 'table_companies'):
            self.load_companies_table()

    def load_objects_table(self):
        if self.table_objects.state() == QTableWidget.State.EditingState:
            return
        selected_sync_id = self._selected_object_sync_id()
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, company, name, markning, COALESCE(rate, 0.0),
                   COALESCE(transport_rate, 0.0), is_active, sync_id, server_id,
                   sync_version, service_type
            FROM objects
            ORDER BY company, name, id
        """)
        rows = cursor.fetchall()
        conn.close()

        service_ids = {
            int(row[0]) for row in rows
            if row[10] is not None or legacy_service_type(row[2], row[3] or "") is not None
        }
        object_rows = [row for row in rows if int(row[0]) not in service_ids]
        active_count = sum(bool(row[6]) for row in object_rows)
        archived_count = len(object_rows) - active_count
        self.object_counts_label.setText(f"Активных: {active_count} · архивных: {archived_count}")
        company_filter = self.object_filter_company.currentData()
        search = self.object_search.text().strip().casefold()
        if not self.show_archived_objects_check.isChecked():
            object_rows = [row for row in object_rows if row[6]]
        if company_filter:
            object_rows = [row for row in object_rows if row[1] == company_filter]
        if search:
            object_rows = [
                row for row in object_rows
                if search in str(row[2] or "").casefold()
                or search in str(row[3] or "").casefold()
                or search in str(row[1] or "").casefold()
            ]

        display_rows = {}
        for row in object_rows:
            state_label = "В архиве" if not row[6] else "Активен" if row[7] else "Legacy: не связан"
            display_rows[int(row[0])] = (
                (
                    row[1] or "", row[2] or "", row[3] or "", f"{row[4]:.2f}",
                    f"{row[5]:.2f}", state_label,
                ),
                (int(row[9] or 0), row[7], int(row[8]) if row[8] is not None else None),
                ("", "", "", "", "", ""),
            )

        if self._catalog_table_matches(self.table_objects, display_rows):
            self.update_object_archive_action()
            self.load_object_overview()
            return

        view_state = self._capture_catalog_table_view(self.table_objects)
        try:
            self.table_objects.cellChanged.disconnect(self.on_object_cell_changed)
        except TypeError:
            pass
        table = self.table_objects
        was_blocked = table.blockSignals(True)
        was_enabled = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        was_sorting = table.isSortingEnabled()
        sort_column = table.horizontalHeader().sortIndicatorSection()
        sort_order = table.horizontalHeader().sortIndicatorOrder()
        table.setSortingEnabled(False)
        try:
            table.setRowCount(len(object_rows))
            for row_idx, row in enumerate(object_rows):
                values, metadata, _tooltips = display_rows[int(row[0])]
                company_item = QTableWidgetItem(values[0])
                company_item.setData(Qt.ItemDataRole.UserRole, int(row[0]))
                company_item.setData(Qt.ItemDataRole.UserRole + 1, metadata[0])
                company_item.setData(Qt.ItemDataRole.UserRole + 2, metadata[1])
                company_item.setData(Qt.ItemDataRole.UserRole + 3, int(row[8]) if row[8] is not None else None)
                table.setItem(row_idx, 0, company_item)
                name_item = QTableWidgetItem(values[1])
                mark_item = QTableWidgetItem(values[2])
                company_item.setFlags(company_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if not row[6] or not row[7]:
                    for item in (name_item, mark_item):
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(row_idx, 1, name_item)
                table.setItem(row_idx, 2, mark_item)

                rate_item = QTableWidgetItem(values[3])
                rate_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                trans_item = QTableWidgetItem(values[4])
                trans_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if not row[6] or not row[7]:
                    rate_item.setFlags(rate_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    trans_item.setFlags(trans_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(row_idx, 3, rate_item)
                table.setItem(row_idx, 4, trans_item)
                state_item = QTableWidgetItem(values[5])
                state_item.setFlags(state_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(row_idx, 5, state_item)
                if not row[6]:
                    for column in range(table.columnCount()):
                        cell = table.item(row_idx, column)
                        desktop_theme.item_color(cell, "#A0AEC0", foreground=True)
                        desktop_theme.item_color(cell, "#2D3748")
        finally:
            table.setSortingEnabled(was_sorting)
            if was_sorting and sort_column >= 0:
                table.sortItems(sort_column, sort_order)
            table.blockSignals(was_blocked)
            table.setUpdatesEnabled(was_enabled)
            table.cellChanged.connect(self.on_object_cell_changed)

        desktop_theme.refresh_table_item_colors(table)
        self._restore_catalog_table_view(table, view_state)
        if selected_sync_id:
            for row_index in range(table.rowCount()):
                item = table.item(row_index, 0)
                if item is not None and item.data(Qt.ItemDataRole.UserRole + 2) == selected_sync_id:
                    table.selectRow(row_index)
                    break
        self.update_object_archive_action()
        self.load_object_overview()

    def _selected_object_sync_id(self):
        if not hasattr(self, "table_objects"):
            return None
        selected = self.table_objects.currentRow()
        item = self.table_objects.item(selected, 0) if selected >= 0 else None
        return item.data(Qt.ItemDataRole.UserRole + 2) if item is not None else None

    def load_service_categories_table(self):
        if not hasattr(self, "table_service_categories"):
            return
        conn = get_db_connection()
        try:
            rows = conn.execute("""
                SELECT id, company, name, markning, is_active, sync_id, server_id,
                       sync_version, service_type, service_builtin
                FROM objects ORDER BY company, markning, name, id
            """).fetchall()
            states = {
                self.table_service_categories: {},
                self.table_custom_service_categories: {},
            }
            for row in rows:
                service_type = row["service_type"] or legacy_service_type(
                    row["name"], row["markning"] or ""
                )
                if service_type is None:
                    continue
                builtin = bool(row["service_builtin"]) or (
                    row["service_type"] is None
                    and legacy_service_type(row["name"], row["markning"] or "") is not None
                )
                table = self.table_service_categories if builtin else self.table_custom_service_categories
                aliases = conn.execute(
                    "SELECT name FROM service_category_aliases WHERE sync_id = ? AND company = ?",
                    (row["sync_id"] or "", row["company"] or ""),
                ).fetchall() if row["sync_id"] else []
                names = [row["name"], *(alias["name"] for alias in aliases)]
                placeholders = ",".join("?" for _ in names)
                history_count = conn.execute(
                    f"SELECT COUNT(*) FROM shifts WHERE company = ? AND entry_type = ? "
                    f"AND object_name IN ({placeholders})",
                    (row["company"], service_type, *names),
                ).fetchone()[0]
                state = "Активна" if row["is_active"] else "В архиве"
                if not row["sync_id"]:
                    state += " · не связана"
                elif row["sync_version"] and not row["server_id"]:
                    state += " · синхронизация ожидается"
                values = (
                    record_type_label(service_type), row["company"] or "",
                    row["name"] or "—", row["markning"] or "—",
                    str(history_count), state,
                )
                states[table][int(row["id"])] = (values, row, service_type, builtin)
        finally:
            conn.close()

        for table, records in states.items():
            selected_id = None
            selected_row = table.currentRow()
            if selected_row >= 0 and table.item(selected_row, 0) is not None:
                selected_id = table.item(selected_row, 0).data(Qt.ItemDataRole.UserRole)
            table.setRowCount(0)
            for object_id, (values, row, service_type, builtin) in records.items():
                table.insertRow(table.rowCount())
                for column, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, object_id)
                        item.setData(Qt.ItemDataRole.UserRole + 1, row["sync_id"])
                        item.setData(Qt.ItemDataRole.UserRole + 2, service_type)
                        item.setData(Qt.ItemDataRole.UserRole + 3, builtin)
                    table.setItem(table.rowCount() - 1, column, item)
                if object_id == selected_id:
                    table.selectRow(table.rowCount() - 1)
        self.update_service_category_actions()

    def _selected_service_category(self):
        for table in (self.table_custom_service_categories, self.table_service_categories):
            selected = table.currentRow()
            item = table.item(selected, 0) if selected >= 0 else None
            if item is not None:
                return table, int(item.data(Qt.ItemDataRole.UserRole))
        return None, None

    def _service_category_selection_changed(self, selected_table):
        if selected_table.currentRow() >= 0:
            other_table = (
                self.table_service_categories
                if selected_table is self.table_custom_service_categories
                else self.table_custom_service_categories
            )
            other_table.clearSelection()
        self.update_service_category_actions()

    def update_service_category_actions(self):
        if not hasattr(self, "service_category_edit_button"):
            return
        _, object_id = self._selected_service_category()
        if object_id is None:
            self.service_category_edit_button.setEnabled(False)
            self.service_category_archive_button.setEnabled(False)
            self.service_category_archive_button.setText("В архив")
            return
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT sync_id, server_id, is_active, sync_version FROM objects WHERE id = ?",
                (object_id,),
            ).fetchone()
            pending = conn.execute(
                "SELECT 1 FROM object_sync_outbox WHERE object_id = ? LIMIT 1",
                (object_id,),
            ).fetchone()
        finally:
            conn.close()
        ready = bool(row and row["sync_id"] and row["server_id"] and not pending)
        active = bool(row and row["is_active"])
        self.service_category_edit_button.setEnabled(ready and active)
        self.service_category_edit_button.setToolTip(
            "" if ready and active else (
                "Сначала восстановите категорию." if not active
                else "Дождитесь устойчивой связи с сервером и завершения предыдущей синхронизации."
            )
        )
        self.service_category_archive_button.setText(
            "В архив" if active else "Восстановить"
        )
        self.service_category_archive_button.setEnabled(ready)
        self.service_category_archive_button.setToolTip(
            "" if ready else "Дождитесь устойчивой связи с сервером и завершения предыдущей синхронизации."
        )

    def _service_category_history_count(self, cursor, row):
        service_type = row["service_type"] or legacy_service_type(
            row["name"], row["markning"] or ""
        )
        if service_type is None:
            return 0
        aliases = []
        if row["sync_id"]:
            aliases = [
                alias["name"] for alias in cursor.execute(
                    "SELECT name FROM service_category_aliases WHERE sync_id = ? AND company = ?",
                    (row["sync_id"], row["company"]),
                ).fetchall()
            ]
        names = [row["name"], *aliases]
        placeholders = ",".join("?" for _ in names)
        return int(cursor.execute(
            f"SELECT COUNT(*) FROM shifts WHERE company = ? AND entry_type = ? "
            f"AND object_name IN ({placeholders})",
            (row["company"], service_type, *names),
        ).fetchone()[0])

    def _service_category_dialog(self, existing=None):
        dialog = QDialog(self)
        dialog.setWindowTitle("Служебная категория" if existing else "Добавить служебную категорию")
        form = QFormLayout(dialog)
        name_field = QLineEdit(existing["name"] if existing else "")
        name_field.setMaxLength(200)
        name_field.setPlaceholderText("Название категории")
        company_field = QComboBox()
        company_field.setEditable(False)
        companies_conn = get_db_connection()
        try:
            companies = [
                row["name"] for row in companies_conn.execute(
                    "SELECT name FROM companies ORDER BY name"
                ).fetchall()
            ]
        finally:
            companies_conn.close()
        company_field.addItems(companies)
        if existing:
            company_field.setCurrentText(existing["company"] or "")
            company_field.setEnabled(False)

        type_field = QComboBox()
        type_field.addItem("— Выберите тип расчёта —", None)
        for service_type in SPECIAL_OBJECTS:
            type_field.addItem(record_type_label(service_type), service_type)
        existing_type = (
            existing["service_type"] or legacy_service_type(
                existing["name"], existing["markning"] or ""
            )
        ) if existing else None
        if existing:
            type_field.setCurrentIndex(type_field.findData(existing_type))
        else:
            type_field.setCurrentIndex(0)
        conn = get_db_connection()
        try:
            use_count = self._service_category_history_count(conn.cursor(), existing) if existing else 0
        finally:
            conn.close()
        builtin = bool(existing and (
            existing["service_builtin"] or (
                existing["service_type"] is None
                and existing_type == legacy_service_type(
                    existing["name"], existing["markning"] or ""
                )
            )
        ))
        if builtin:
            type_field.setEnabled(False)
        elif existing and use_count:
            type_field.setEnabled(False)
            type_field.setToolTip("Тип нельзя менять: у категории есть записи в истории.")

        description = QLabel()
        description.setWordWrap(True)

        def update_description():
            service_type = type_field.currentData()
            description.setText(
                SERVICE_TYPE_DESCRIPTIONS[service_type]
                if service_type else "Выберите тип расчёта из списка. "
                "Новые формулы и автоматический подбор не применяются."
            )

        type_field.currentIndexChanged.connect(update_description)
        update_description()
        form.addRow("Название:", name_field)
        form.addRow("Фирма:", company_field)
        form.addRow("Тип расчёта:", type_field)
        form.addRow("Влияние типа:", description)
        if builtin:
            form.addRow(QLabel("Встроенную категорию можно переименовать и архивировать; её тип расчёта неизменяем."))
        elif existing and use_count:
            form.addRow(QLabel(f"Тип расчёта зафиксирован: в истории {use_count} записей."))
        elif existing:
            form.addRow(QLabel("Тип можно изменить только пока категория не использована в записях."))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        service_type = type_field.currentData()
        name = name_field.text().strip()
        company = company_field.currentText().strip()
        if not name or not company or service_type not in SPECIAL_OBJECTS:
            QMessageBox.warning(
                self, "Служебная категория",
                "Укажите название, фирму и выберите тип расчёта.",
            )
            return None
        return name, company, service_type

    def add_service_category(self):
        values = self._service_category_dialog()
        if values is None:
            return
        name, company, service_type = values
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            if cursor.execute(
                "SELECT 1 FROM objects WHERE company = ? AND name = ? LIMIT 1",
                (company, name),
            ).fetchone():
                raise ValueError("Название уже занято в этой фирме; выберите другое.")
            if cursor.execute(
                "SELECT 1 FROM service_category_aliases WHERE company = ? AND name = ? LIMIT 1",
                (company, name),
            ).fetchone():
                raise ValueError("Название уже используется как историческое название другой категории.")
            cursor.execute("""
                INSERT INTO objects (
                    name, markning, company, rate, transport_rate, sync_id,
                    is_active, service_type, service_builtin
                ) VALUES (?, ?, ?, 0, 0, ?, 1, ?, 0)
            """, (
                name, SERVICE_TYPE_MARKINGS[service_type], company,
                str(uuid.uuid4()), service_type,
            ))
            enqueue_object_sync_event(cursor, int(cursor.lastrowid), "upsert")
            conn.commit()
        except (sqlite3.Error, ValueError) as error:
            conn.rollback()
            QMessageBox.warning(self, "Служебная категория", str(error))
            return
        finally:
            conn.close()
        self.load_service_categories_table()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def edit_service_category(self):
        _, object_id = self._selected_service_category()
        if object_id is None:
            return
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT * FROM objects WHERE id = ?", (object_id,)
            ).fetchone()
            current_type = (
                row["service_type"] or legacy_service_type(row["name"], row["markning"] or "")
            ) if row is not None else None
            if row is None or not current_type:
                raise ValueError("Служебная категория больше не найдена.")
            pending = cursor.execute(
                "SELECT 1 FROM object_sync_outbox WHERE object_id = ? LIMIT 1",
                (object_id,),
            ).fetchone()
            if not row["sync_id"] or not row["server_id"] or pending:
                raise ValueError("Сначала дождитесь устойчивой связи с сервером и подтверждения предыдущего изменения.")
            if not row["is_active"]:
                raise ValueError("Сначала восстановите категорию из архива.")
            values = self._service_category_dialog(row)
            if values is None:
                return
            name, _company, service_type = values
            history_count = self._service_category_history_count(cursor, row)
            builtin = bool(row["service_builtin"]) or (
                row["service_type"] is None
                and legacy_service_type(row["name"], row["markning"] or "") is not None
            )
            if builtin and service_type != current_type:
                raise ValueError("Тип встроенной категории менять нельзя.")
            if history_count and service_type != current_type:
                raise ValueError("Тип нельзя изменить: у категории уже есть записи в истории.")
            if cursor.execute(
                "SELECT 1 FROM objects WHERE company = ? AND name = ? AND id <> ? LIMIT 1",
                (row["company"], name, object_id),
            ).fetchone():
                raise ValueError("Название уже занято в этой фирме; выберите другое.")
            if cursor.execute(
                "SELECT 1 FROM service_category_aliases WHERE company = ? AND name = ? AND sync_id <> ? LIMIT 1",
                (row["company"], name, row["sync_id"]),
            ).fetchone():
                raise ValueError("Название уже связано с историей другой категории.")
            if name == row["name"] and service_type == row["service_type"]:
                return
            cursor.execute("BEGIN IMMEDIATE")
            if name != row["name"]:
                cursor.execute(
                    "INSERT OR IGNORE INTO service_category_aliases (sync_id, company, name) VALUES (?, ?, ?)",
                    (row["sync_id"], row["company"], row["name"]),
                )
            cursor.execute(
                "UPDATE objects SET name = ?, markning = ?, service_type = ?, service_builtin = ? "
                "WHERE id = ? AND sync_id = ? AND sync_version = ? AND is_active = 1",
                (
                    name, SERVICE_TYPE_MARKINGS[service_type], current_type if builtin else service_type,
                    int(builtin),
                    object_id, row["sync_id"], row["sync_version"],
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("Категория изменилась во время редактирования; обновите список.")
            enqueue_object_sync_event(cursor, object_id, "upsert")
            conn.commit()
        except (sqlite3.Error, ValueError) as error:
            conn.rollback()
            QMessageBox.warning(self, "Служебная категория", str(error))
            return
        finally:
            conn.close()
        self.load_service_categories_table()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def toggle_service_category_archive(self):
        _, object_id = self._selected_service_category()
        if object_id is None:
            return
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            row = cursor.execute(
                "SELECT is_active, sync_id, server_id FROM objects WHERE id = ?",
                (object_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Категория больше не существует.")
            if not row["sync_id"] or not row["server_id"]:
                raise ValueError("Категория ещё не имеет устойчивой связи с сервером.")
            if cursor.execute(
                "SELECT 1 FROM object_sync_outbox WHERE object_id = ? LIMIT 1",
                (object_id,),
            ).fetchone():
                raise ValueError("Предыдущее изменение категории ещё не подтверждено сервером.")
            activating = not bool(row["is_active"])
            cursor.execute(
                "UPDATE objects SET is_active = ? WHERE id = ? AND is_active = ?",
                (int(activating), object_id, int(bool(row["is_active"]))),
            )
            if cursor.rowcount != 1:
                raise ValueError("Состояние категории изменилось; обновите справочник.")
            enqueue_object_sync_event(cursor, object_id, "activate" if activating else "deactivate")
            conn.commit()
        except (sqlite3.Error, ValueError) as error:
            conn.rollback()
            QMessageBox.warning(self, "Служебные категории", str(error))
            return
        finally:
            conn.close()
        self.load_service_categories_table()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def load_object_overview(self, *_):
        if not hasattr(self, "object_overview_status"):
            return
        self._object_overview_request_id = getattr(self, "_object_overview_request_id", 0) + 1
        request_id = self._object_overview_request_id
        self.offer_overview.hide()
        self._offer_history_key = None
        self.object_period_caption.setText(
            "Период: за весь объект" if self.object_all_period.isChecked() else
            f"Период: {self.object_date_from.date().toString('dd.MM.yyyy')} — "
            f"{self.object_date_to.date().toString('dd.MM.yyyy')}"
        )
        selected_row = (
            self.table_objects.currentRow() if self.table_objects.selectionModel().hasSelection()
            else -1
        )
        identity = self.table_objects.item(selected_row, 0) if selected_row >= 0 else None
        if identity is None:
            self._set_object_card_heading()
            self.object_detail_meta.clear()
            self.object_documents_page.set_object(None, "", "")
            self.object_agreements_page.set_object(None, "", "")
            self.object_photos_page.set_object(None, None)
            self.object_overview_status.setText("Выберите объект слева")
            for value in (
                self.object_hours_value, self.object_employees_value,
                self.object_work_cost_value, self.object_expense_gross_value,
                self.object_expense_net_value, self.object_expense_vat_value,
            ):
                value.setText("—")
            self.object_expense_status.setText(
                "Расходы учитываются только по подтверждённым долям распределения."
            )
            for button in (
                self.object_shifts_button, self.object_expenses_button,
                self.object_report_button, self.object_full_report_button,
            ):
                button.setEnabled(False)
            return

        object_id = int(identity.data(Qt.ItemDataRole.UserRole))
        sync_id = identity.data(Qt.ItemDataRole.UserRole + 2)
        server_id = identity.data(Qt.ItemDataRole.UserRole + 3)
        expense_cache = getattr(self, "_expense_read_cache", {})
        if server_id is not None and (None, None) not in expense_cache:
            self._schedule_expense_read((None, None))
        company = self.table_objects.item(selected_row, 0).text()
        mark = self.table_objects.item(selected_row, 2).text()
        rate = self.table_objects.item(selected_row, 3).text()
        transport = self.table_objects.item(selected_row, 4).text()
        state = self.table_objects.item(selected_row, 5).text()
        self._set_object_card_heading(self.table_objects.item(selected_row, 1).text(), company, mark)
        self.object_detail_meta.setText(
            f"{state} · Действующие клиентские ставки: {rate} SEK/ч; транспорт {transport} SEK/выезд. "
            "Исторические записи не переоцениваются по этим ставкам. "
            "Отдельного поля адреса в справочнике нет."
        )
        object_key = (
            f"sync:{sync_id}" if sync_id else
            f"local:{hashlib.sha256(str(Path(DB_FILE).resolve()).casefold().encode('utf-8')).hexdigest()[:16]}:{object_id}"
        )
        object_label = self.table_objects.item(selected_row, 1).text()
        self.object_documents_page.set_object(object_key, object_label, company)
        if self.object_all_period.isChecked():
            self.offer_overview.select(self.object_record_store, object_key, object_id,
                                       self.object_documents_page._documents)
            if self.offer_overview.offers:
                self._load_offer_history(object_id, server_id, object_key)
        self.object_agreements_page.set_object(object_key, object_label, company)
        self.object_photos_page.set_object(sync_id, server_id)
        self.object_shifts_button.setEnabled(True)
        self.object_expenses_button.setEnabled(server_id is not None)
        self.object_expenses_button.setToolTip(
            "" if server_id is not None else "Нет устойчивой связи с реестром расходов."
        )
        self.object_report_button.setEnabled(bool(sync_id))
        self.object_full_report_button.setEnabled(bool(sync_id))

        date_from = None
        date_to = None
        if not self.object_all_period.isChecked():
            date_from = self.object_date_from.text().strip()
            date_to = self.object_date_to.text().strip()
            if date_from > date_to:
                self.object_overview_status.setText("Проверьте период: начало позже окончания.")
                self.object_expense_status.setText("Расходы не рассчитаны: проверьте период.")
                for value in (
                    self.object_hours_value, self.object_employees_value,
                    self.object_work_cost_value, self.object_expense_gross_value,
                    self.object_expense_net_value, self.object_expense_vat_value,
                ):
                    value.setText("—")
                return

        self.object_overview_status.setText("Загружаем данные объекта…")
        self.object_expense_status.setText("Загружаем подтверждённые доли расходов…")
        for value in (
            self.object_hours_value, self.object_employees_value,
            self.object_work_cost_value, self.object_expense_gross_value,
            self.object_expense_net_value, self.object_expense_vat_value,
        ):
            value.setText("…")
        documents = list(expense_cache.get((None, None), []))
        if (server_id is not None and documents
                and hasattr(self, "_object_expense_recovery_cache")):
            self._schedule_object_expense_original_recovery(
                server_id, date_from, date_to, documents,
                {"id": server_id, "markning": mark},
            )
        recovery_cache = dict(getattr(self, "_object_expense_recovery_cache", {}))
        expense_online = bool(getattr(self, "_expense_online", False))
        task = ObjectOverviewTask(
            request_id,
            lambda: self._read_object_overview(
                object_id, sync_id, server_id, date_from, date_to, documents, expense_online,
                (None, None) in expense_cache, recovery_cache,
            ),
        )
        task.signals.completed.connect(self._on_object_overview_ready)
        self._object_overview_task = task
        QThreadPool.globalInstance().start(task)

    def _load_offer_history(self, local_id, server_id, object_key):
        from issued_invoice_history import load_history, offer_invoiced_amounts
        if server_id is None:
            self.offer_overview.show_history(None, "Нет связи объекта с реестром выставленных счетов.")
            return
        key = (local_id, server_id, object_key)
        self._offer_history_key = key
        tasks = self.__dict__.setdefault("_offer_history_tasks", {})
        self.offer_overview.history_note = "Загружаем историю выставленных счетов…"
        self.offer_overview.update_note()
        if key in tasks:
            return

        def read():
            _, actual_id, batches = load_history(sys.modules[__name__], local_id)
            if actual_id != server_id:
                raise ValueError("Связь объекта изменилась. Обновите обзор.")
            return offer_invoiced_amounts(batches)

        def ready(_, result, error):
            tasks.pop(key, None)
            if self._offer_history_key == key:
                self.offer_overview.show_history(result, error)

        task = ObjectOverviewTask(local_id, read)
        tasks[key] = task
        task.signals.completed.connect(ready)
        QThreadPool.globalInstance().start(task)

    def _set_object_card_heading(self, name="", company="", marking=""):
        self.object_detail_title.setText(name or "Выберите объект слева")
        self.object_detail_company.setText(f"Фирма-заказчик: {company or 'не указана'}" if name else "")
        self.object_detail_mark.setText(marking or "Без маркировки")
        self.object_detail_mark.setVisible(bool(name))

    def _read_object_overview(
        self, object_id, expected_sync_id, server_id, date_from, date_to,
        expense_documents, expense_online, expense_snapshot_available, recovery_cache=None,
    ):
        recovery_cache = recovery_cache or {}
        conn = get_db_connection()
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            cursor = conn.cursor()
            object_row = cursor.execute(
                "SELECT * FROM objects WHERE id = ?", (object_id,)
            ).fetchone()
            if object_row is None or object_row["sync_id"] != expected_sync_id:
                raise ValueError("Выбранный объект изменился. Обновите список.")
            object_row = dict(object_row)
            object_names = invoice_object_names(cursor, object_row)
            marks = ",".join("?" for _ in object_names)
            filters = ["company = ?", f"object_name IN ({marks})", "entry_type IN ('work', 'ob')"]
            parameters = [object_row["company"], *object_names]
            if date_from and date_to:
                filters.extend(("date >= ?", "date <= ?"))
                parameters.extend((date_from, date_to))
            journal_rows = [
                dict(row) for row in cursor.execute(
                    f"SELECT * FROM shifts WHERE {' AND '.join(filters)} ORDER BY date, employee, id",
                    parameters,
                ).fetchall()
            ]
            journal_segments = {}
            has_ob_schema = invoice_ob_schema_present(cursor)
            for row in journal_rows:
                if row["entry_type"] == RECORD_TYPE_OB and has_ob_schema and row.get("sync_id"):
                    journal_segments[row["sync_id"]] = [
                        dict(segment) for segment in get_ob_segments(cursor, row["sync_id"])
                    ]

            by_employee = {}
            for row in journal_rows:
                current = by_employee.setdefault(row["employee"], {"hours": 0.0, "has_ob": False})
                current["hours"] += float(row["hours"] or 0)
                current["has_ob"] |= row["entry_type"] == RECORD_TYPE_OB
            categories, premium_hours = ({}, {})
            if has_ob_schema and journal_rows:
                data_start = date_from or min(row["date"] for row in journal_rows)
                data_end = date_to or max(row["date"] for row in journal_rows)
                categories, premium_hours = _collect_invoice_ob_hours(
                    cursor, object_row["company"], object_names, data_start, data_end,
                )
            invalid_ob_employees = set()
            for row in journal_rows:
                if row["entry_type"] != RECORD_TYPE_OB:
                    continue
                segments = journal_segments.get(row.get("sync_id"), [])
                if (not has_ob_schema or not segments
                        or abs(sum(float(segment["hours"] or 0) for segment in segments)
                               - float(row["hours"] or 0)) > 0.000001):
                    invalid_ob_employees.add(row["employee"])
            for employee, stats in by_employee.items():
                employee_categories = categories.get(employee, {})
                premium = premium_hours.get(employee, 0.0)
                if (employee in invalid_ob_employees
                        or sum(employee_categories.values()) > premium + 0.000001
                        or premium > stats["hours"] + 0.000001):
                    invalid_ob_employees.add(employee)
            without_ob_hours = (
                None if invalid_ob_employees else
                sum(stats["hours"] - premium_hours.get(employee, 0.0)
                    for employee, stats in by_employee.items())
            )

            report = {
                "company": object_row["company"],
                "sync_id": object_row["sync_id"],
                "date_from": date_from or (min((row["date"] for row in journal_rows), default="")),
                "date_to": date_to or (max((row["date"] for row in journal_rows), default="")),
                "journal_rows": journal_rows,
                "journal_segments": journal_segments,
                "totals": {"without_ob_hours": without_ob_hours},
                "warnings": [],
                "is_fast_pris": False,
                "fast_pris_amount": 0.0,
            }
            prepare_customer_costs(report)
            work_lines = [
                line for line in report["cost_lines"]
                if line["label"].startswith(("Arbete", "Fast pris", "OB"))
            ]
            work_cost = (
                None if not journal_rows or any(line["amount"] is None for line in work_lines)
                else sum(float(line["amount"]) for line in work_lines)
            )

            expense_sums = {
                field: {} for field in ("gross_amount", "net_amount", "vat_amount")
            }
            expense_unknown = {field: False for field in expense_sums}
            matched_expense_count = 0
            material_net_sek = Decimal(0)
            material_incomplete = False
            if server_id is not None:
                for document in expense_documents:
                    if document.get("verification_status") != "confirmed":
                        continue
                    document_date = str(document.get("document_date") or "")
                    if date_from and document_date < date_from:
                        continue
                    if date_to and document_date > date_to:
                        continue
                    allocations = [
                        (allocation_index, allocation)
                        for allocation_index, allocation in enumerate(
                            document.get("allocations") or []
                        )
                        if allocation.get("object_id") is not None
                        and int(allocation["object_id"]) == int(server_id)
                        and not allocation.get("company_expense")
                        and allocation.get("destination") != "company"
                    ]
                    if not allocations:
                        continue
                    matched_expense_count += 1
                    currency = str(document.get("currency_code") or "UNKNOWN")
                    recovery_entry = recovery_cache.get(
                        SmartReportApp._object_expense_recovery_key(document, server_id),
                    )
                    recovered_allocations = (
                        recovery_entry.get("allocations", {}) if recovery_entry else {}
                    )
                    for allocation_index, source_allocation in allocations:
                        allocation = dict(source_allocation)
                        allocation.update(recovered_allocations.get(allocation_index, {}))
                        category, _ = confirmed_expense_category(source_allocation.get("expense_category"),
                                                                 source_allocation.get("expense_category_source"))
                        if category == CATEGORY_MATERIALS:
                            net = parse_decimal(allocation.get("net_amount"))
                            if net is None or currency != "SEK":
                                material_incomplete = True
                            else:
                                material_net_sek += net
                        elif category in (CATEGORY_UNCLASSIFIED, CATEGORY_SUBCONTRACTOR_MIXED):
                            material_incomplete = True
                        for field in expense_sums:
                            amount = parse_decimal(allocation.get(field))
                            if amount is None:
                                expense_unknown[field] = True
                            else:
                                expense_sums[field][currency] = (
                                    expense_sums[field].get(currency, Decimal(0)) + amount
                                )
            return {
                "object": object_row,
                "hours": sum(float(row["hours"] or 0) for row in journal_rows),
                "employees": len(by_employee),
                "work_cost": work_cost,
                "expense_sums": {
                    field: {currency: str(amount) for currency, amount in values.items()}
                    for field, values in expense_sums.items()
                },
                "expense_unknown": expense_unknown,
                "expense_count": matched_expense_count,
                "material_net_sek": material_net_sek,
                "material_incomplete": material_incomplete,
                "expense_online": expense_online,
                "expense_snapshot_available": expense_snapshot_available,
                "expense_linked": server_id is not None,
                "has_work_rows": bool(journal_rows),
                "journal_rows": journal_rows,
                "journal_segments": journal_segments,
                "customer_report": report,
            }
        finally:
            conn.close()

    @staticmethod
    def _object_money_text(values, unknown, count, available):
        if not available:
            return "Неизвестно"
        if unknown:
            return "Неизвестно"
        if not count:
            return "Нет подтверждённых расходов"
        if not values:
            return "Неизвестно"
        return " · ".join(
            f"{float(amount):,.2f} {currency}".replace(",", " ")
            for currency, amount in sorted(values.items())
        )

    def _on_object_overview_ready(self, request_id, result, error):
        if request_id != getattr(self, "_object_overview_request_id", None):
            return
        self._object_overview_task = None
        if error:
            self.object_overview_status.setText(f"Не удалось загрузить сводку объекта: {error}")
            self.object_expense_status.setText("Расходы не загружены.")
            for value in (
                self.object_hours_value, self.object_employees_value,
                self.object_work_cost_value, self.object_expense_gross_value,
                self.object_expense_net_value, self.object_expense_vat_value,
            ):
                value.setText("—")
            return
        object_row = result["object"]
        if not self.offer_overview.isHidden():
            self.offer_overview.show_costs(result)
        self._set_object_card_heading(
            object_row["name"], object_row["company"], object_row.get("markning") or "",
        )
        rate = "неизвестно" if object_row["rate"] is None else f"{float(object_row['rate']):.2f}"
        transport = (
            "неизвестно" if object_row["transport_rate"] is None
            else f"{float(object_row['transport_rate']):.2f}"
        )
        self.object_detail_meta.setText(
            f"{'Активен' if object_row['is_active'] else 'В архиве'} · "
            f"Действующие клиентские ставки: {rate} SEK/ч; транспорт {transport} SEK/выезд. "
            "Ставки не применяются задним числом. Отдельного поля адреса в справочнике нет."
        )
        self.object_hours_value.setText(f"{result['hours']:,.2f} ч".replace(",", " "))
        self.object_employees_value.setText(str(result["employees"]))
        self.object_work_cost_value.setText(
            "Нет рабочих записей" if not result["has_work_rows"] else
            "Неизвестно" if result["work_cost"] is None else
            f"{result['work_cost']:,.2f} SEK".replace(",", " ")
        )
        if not result["expense_linked"]:
            self.object_expense_gross_value.setText("Неизвестно")
            self.object_expense_net_value.setText("Неизвестно")
            self.object_expense_vat_value.setText("Неизвестно")
        else:
            self.object_expense_gross_value.setText(self._object_money_text(
                result["expense_sums"]["gross_amount"], result["expense_unknown"]["gross_amount"],
                result["expense_count"], result["expense_snapshot_available"],
            ))
            self.object_expense_net_value.setText(self._object_money_text(
                result["expense_sums"]["net_amount"], result["expense_unknown"]["net_amount"],
                result["expense_count"], result["expense_snapshot_available"],
            ))
            self.object_expense_vat_value.setText(self._object_money_text(
                result["expense_sums"]["vat_amount"], result["expense_unknown"]["vat_amount"],
                result["expense_count"], result["expense_snapshot_available"],
            ))
        period_label = (
            "за весь объект" if self.object_all_period.isChecked()
            else f"за {self.object_date_from.text()} — {self.object_date_to.text()}"
        )
        self.object_overview_status.setText(
            (f"Нет рабочих записей {period_label}. " if not result["has_work_rows"] else
             f"Расчёт неполный: стоимость неизвестна, {period_label}. "
             if result["work_cost"] is None else
             f"Смены и расчётная стоимость — по сохранённой истории, {period_label}. ") +
            "Часы записей OB включены один раз. Стоимость — без НДС, это не полученная оплата или прибыль."
        )
        if not result["expense_linked"]:
            expense_status = "Расходы недоступны: объект ещё не связан с серверным реестром."
        elif result["expense_online"]:
            expense_status = "Данные расходов из общего реестра; учтены только подтверждённые доли этого объекта."
        elif not result["expense_snapshot_available"]:
            expense_status = "Нет связи с сервером и нет доступного снимка реестра расходов; суммы неизвестны."
        else:
            expense_status = "Сервер недоступен; суммы рассчитаны по последнему доступному снимку."
        self.object_expense_status.setText(expense_status)

    def _selected_object_for_navigation(self):
        selected = self.table_objects.currentRow()
        item = self.table_objects.item(selected, 0) if selected >= 0 else None
        if item is None:
            return None
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT * FROM objects WHERE id = ?", (int(item.data(Qt.ItemDataRole.UserRole)),)
            ).fetchone()
            if row is None or row["sync_id"] != item.data(Qt.ItemDataRole.UserRole + 2):
                raise ValueError("Объект изменился. Обновите список перед переходом.")
            return dict(row)
        finally:
            conn.close()

    def edit_object_material_terms(self):
        from next_customer_invoice import edit_material_terms
        try:
            obj = self._selected_object_for_navigation()
        except ValueError as error:
            QMessageBox.warning(self, "Условия объекта", str(error))
            return
        if obj and edit_material_terms(self, obj, request_expense_api) is not None:
            QMessageBox.information(self, "Условия объекта", "Наценка объекта сохранена.")

    def _object_history_period(self, object_row):
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            names = invoice_object_names(cursor, object_row)
            placeholders = ",".join("?" for _ in names)
            row = cursor.execute(
                f"SELECT MIN(date), MAX(date) FROM shifts WHERE company = ? "
                f"AND object_name IN ({placeholders}) AND entry_type IN ('work', 'ob')",
                (object_row["company"], *names),
            ).fetchone()
            return (row[0], row[1]) if row and row[0] and row[1] else (
                QDate.currentDate().toString("yyyy-MM-dd"),
                QDate.currentDate().toString("yyyy-MM-dd"),
            )
        finally:
            conn.close()

    def _object_link_period(self, object_row):
        if not self.object_all_period.isChecked():
            return self.object_date_from.text(), self.object_date_to.text()
        return self._object_history_period(object_row)

    def open_selected_object_shifts(self):
        try:
            object_row = self._selected_object_for_navigation()
            if object_row is None:
                return False
            start, end = self._object_link_period(object_row)
            self.filter_date_from.setDate(QDate.fromString(start, "yyyy-MM-dd"))
            self.filter_date_to.setDate(QDate.fromString(end, "yyyy-MM-dd"))
            self.filter_comp.setCurrentText(object_row["company"])
            index = self.filter_obj.findData(object_row["sync_id"])
            if index < 0:
                raise ValueError("Для объекта нет устойчивого ID фильтра смен.")
            self.filter_obj.setCurrentIndex(index)
            self.tabs.setCurrentIndex(0)
            self.load_shifts_history()
            self.apply_shifts_filters()
            return True
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Переход к сменам", str(error))
            return False

    def open_selected_object_expenses(self):
        try:
            object_row = self._selected_object_for_navigation()
            if object_row is None:
                return False
            if object_row["server_id"] is None:
                raise ValueError("Объект ещё не связан с реестром расходов.")
            self.load_expense_document_filters()
            index = self.object_expenses_object.findData(int(object_row["server_id"]))
            if index < 0:
                raise ValueError("Объект отсутствует в списке распределений расходов.")
            if not self.object_all_period.isChecked():
                self.object_expenses_date_from.setDate(self.object_date_from.date())
                self.object_expenses_date_to.setDate(self.object_date_to.date())
            self.object_expenses_period_enabled.setChecked(not self.object_all_period.isChecked())
            self.object_expenses_object.setCurrentIndex(index)
            self.exp_document_tabs.setCurrentIndex(1)
            self.tabs.setCurrentIndex(3)
            self.load_object_expense_overview()
            return True
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Переход к расходам", str(error))
            return False

    def open_selected_object_report(self):
        try:
            object_row = self._selected_object_for_navigation()
            if object_row is None:
                return
            if not object_row["sync_id"]:
                raise ValueError("Для объекта нет устойчивого ID отчётного фильтра.")
            start, end = self._object_link_period(object_row)
            self.inv_comp_cb.setCurrentText(object_row["company"])
            if not object_row["is_active"]:
                self.inv_show_archived.setChecked(True)
            self.load_invoice_objects(object_row["company"])
            index = self.inv_obj_cb.findData(int(object_row["id"]))
            if index < 0:
                raise ValueError("Объект отсутствует в фильтре отчётов.")
            self.inv_obj_cb.setCurrentIndex(index)
            self.inv_date_from.setDate(QDate.fromString(start, "yyyy-MM-dd"))
            self.inv_date_to.setDate(QDate.fromString(end, "yyyy-MM-dd"))
            self.tabs.setCurrentIndex(4)
            self.generate_invoice()
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Переход к отчёту", str(error))

    def open_full_object_report_dialog(self):
        try:
            object_row = self._selected_object_for_navigation()
            if object_row is None:
                return
            if not object_row["sync_id"]:
                raise ValueError("Для объекта нет устойчивого ID отчётного фильтра.")
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Полный отчёт по объекту", str(error))
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Полный отчёт по объекту")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(
            f"{object_row['name']} · {object_row.get('markning') or 'без маркировки'}"
        ))
        report_language = QComboBox()
        report_language.addItem("Для заказчика — svenska", "sv")
        report_language.addItem("Внутренний — русский", "ru")
        customer_name = QLineEdit()
        company = str(object_row.get("company") or "").strip()
        if company.casefold() != "privat":
            customer_name.setText(company)
        customer_name.setPlaceholderText("Имя заказчика для этого отчёта")
        review_note = QLineEdit()
        review_note.setPlaceholderText("При необходимости — пояснение на шведском")
        options_form = QFormLayout()
        options_form.addRow("Вариант отчёта:", report_language)
        options_form.addRow("Заказчик:", customer_name)
        options_form.addRow("Отметка для проверки:", review_note)
        report_language.currentIndexChanged.connect(
            lambda: (
                customer_name.setEnabled(report_language.currentData() == "sv"),
                review_note.setEnabled(report_language.currentData() == "sv"),
            )
        )
        layout.addLayout(options_form)
        period_layout = QFormLayout()
        all_period = QCheckBox("За весь объект")
        all_period.setChecked(True)
        date_from = create_date_field(self.object_date_from.text().strip())
        date_to = create_date_field(self.object_date_to.text().strip())
        date_from.setEnabled(False)
        date_to.setEnabled(False)
        all_period.toggled.connect(lambda checked: (
            date_from.setEnabled(not checked), date_to.setEnabled(not checked)
        ))
        date_range = QHBoxLayout()
        date_range.addWidget(QLabel("с"))
        date_range.addWidget(date_from)
        date_range.addWidget(QLabel("по"))
        date_range.addWidget(date_to)
        period_layout.addRow(all_period)
        period_layout.addRow("Период:", date_range)
        layout.addLayout(period_layout)

        from report_attachment_ui import attachment_selector, confirm_originals
        attachments = attachment_selector(layout)
        include_customer_cost = QCheckBox("Включить расчёт клиенту по сохранённым условиям")
        include_customer_cost.setChecked(True)
        layout.addWidget(include_customer_cost)
        note = QLabel(
            "По умолчанию включается весь объект. Отчёт не создаёт фактуру и не меняет учётные данные."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Сформировать PDF")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        if attachments.currentData() == "original" and not confirm_originals(self):
            return
        if all_period.isChecked():
            selected_from = selected_to = None
        else:
            selected_from = date_from.date().toString("yyyy-MM-dd")
            selected_to = date_to.date().toString("yyyy-MM-dd")
            if selected_from > selected_to:
                QMessageBox.warning(
                    self, "Полный отчёт по объекту",
                    "Начало периода должно быть не позже окончания.",
                )
                return
        options = {
            "all_period": all_period.isChecked(),
            "date_from": selected_from,
            "date_to": selected_to,
            "include_copies": attachments.currentData() != "none",
            "attachment_mode": attachments.currentData(),
            "include_customer_cost": include_customer_cost.isChecked(),
            "language": report_language.currentData(),
            "customer_name": customer_name.text().strip(),
            "review_note": review_note.text().strip(),
        }
        self._start_full_object_report(object_row, options)

    def _start_full_object_report(self, object_row, options):
        self._object_package_request_id = getattr(self, "_object_package_request_id", 0) + 1
        request_id = self._object_package_request_id
        self._object_package_started = time.perf_counter()
        self.object_full_report_button.setEnabled(False)
        self.statusBar().showMessage("Подготавливаем полный отчёт по объекту…")
        task = ObjectPackageTask(
            request_id,
            lambda progress: self._build_full_object_package(object_row, options, progress),
        )
        task.signals.progress.connect(self._on_full_object_report_progress)
        task.signals.completed.connect(self._on_full_object_report_ready)
        self._object_package_task = task
        QThreadPool.globalInstance().start(task)

    def _on_full_object_report_progress(self, request_id, message):
        if request_id == getattr(self, "_object_package_request_id", None):
            self.statusBar().showMessage(message)

    def _on_full_object_report_ready(self, request_id, result, error):
        if request_id != getattr(self, "_object_package_request_id", None):
            return
        self._object_package_task = None
        selected = self.table_objects.currentRow()
        item = self.table_objects.item(selected, 0) if selected >= 0 else None
        self.object_full_report_button.setEnabled(
            bool(item and item.data(Qt.ItemDataRole.UserRole + 2))
        )
        if error:
            self.statusBar().showMessage("Формирование полного отчёта не выполнено.", 10000)
            QMessageBox.critical(
                self, "Полный отчёт по объекту",
                f"Не удалось сформировать PDF:\n{error}",
            )
            return

        if result.get("review_data") is not None:
            data = result["review_data"]
            journal_rows = []
            for row in data["customer_report"].get("journal_rows", []):
                review_row = dict(row)
                review_row.setdefault("id", row.get("sync_id"))
                review_row.setdefault("object_name", data["object"].get("name") or "")
                journal_rows.append(review_row)
            translations = SmartReportApp._collect_journal_translations(
                self, {"journal_rows": journal_rows}, allow_draft=True,
            )
            if translations is None:
                self.statusBar().showMessage("Формирование отчёта отменено.", 10000)
                return
            data["journal_translations"] = translations
            self.object_full_report_button.setEnabled(False)
            task = ObjectPackageTask(
                request_id,
                lambda progress: self._finish_full_object_package(
                    data, result["options"], result["selected_from"],
                    result["selected_to"], progress,
                ),
            )
            task.signals.progress.connect(self._on_full_object_report_progress)
            task.signals.completed.connect(self._on_full_object_report_ready)
            self._object_package_task = task
            QThreadPool.globalInstance().start(task)
            return

        started = getattr(self, "_object_package_started", None)
        if started is not None:
            logging.info("Full object report ready: click_to_ready=%.2fs", time.perf_counter() - started)
        from report_archive_ui import preview_full_report
        preview_full_report(self, result)

    def _object_work_history_range(self, object_row, date_from=None, date_to=None):
        conn = get_db_connection()
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            cursor = conn.cursor()
            current = cursor.execute(
                "SELECT * FROM objects WHERE id=? AND sync_id=?",
                (object_row["id"], object_row["sync_id"]),
            ).fetchone()
            if current is None:
                raise ValueError("Объект изменился или больше не существует.")
            names = invoice_object_names(cursor, dict(current))
            placeholders = ",".join("?" for _ in names)
            row = cursor.execute(
                f"SELECT MIN(date), MAX(date) FROM shifts WHERE company=? "
                f"AND object_name IN ({placeholders}) AND entry_type IN ('work','ob')",
                (current["company"], *names),
            ).fetchone()
            pending_filters = [
                "s.company = ?", f"s.object_name IN ({placeholders})",
                "s.entry_type IN ('work','ob')",
                "o.state IN ('pending','conflict','blocked')",
            ]
            pending_params = [current["company"], *names]
            if date_from:
                pending_filters.append("s.date >= ?")
                pending_params.append(date_from)
            if date_to:
                pending_filters.append("s.date <= ?")
                pending_params.append(date_to)
            pending = cursor.execute(
                "SELECT COUNT(DISTINCT s.sync_id), GROUP_CONCAT(DISTINCT o.state) "
                "FROM shifts s JOIN shift_sync_outbox o ON o.sync_id=s.sync_id "
                f"WHERE {' AND '.join(pending_filters)}",
                pending_params,
            ).fetchone()
            return (
                (row[0], row[1]) if row and row[0] and row[1] else (None, None),
                int(pending[0] or 0) if pending else 0,
                str(pending[1] or "") if pending else "",
            )
        finally:
            conn.close()

    def _download_object_report_originals(self, documents, directory, progress, cache=None):
        headers = sync_headers() if any(not doc.get("local_attachment_paths") for doc in documents) else {}
        return download_originals(documents, directory, progress, CLOUD_URL.rstrip("/"), headers, cache)

    def _build_full_object_package(self, object_row, options, progress):
        started = time.perf_counter()
        date_from = options.get("date_from")
        date_to = options.get("date_to")
        server_id = object_row.get("server_id")
        snapshot_available = False
        expense_online = False
        snapshot_error = None
        documents = []

        if server_id is not None:
            progress("Загружаем расходы выбранного объекта…")
            try:
                server_documents = fetch_all_expense_documents(date_from, date_to, object_id=int(server_id))
                if any(doc.get("supporting_document_ids") and not doc.get("supporting_documents")
                       for doc in server_documents):
                    # Older servers supply only IDs for separately allocated evidence.
                    server_documents = fetch_all_expense_documents(date_from, date_to)
                documents, expense_online = self._expense_document_snapshot(
                    date_from, date_to, server_snapshot=(server_documents, True), scoped_report=True,
                )
                snapshot_available = True
            except Exception as error:
                cache = getattr(self, "_expense_read_cache", {})
                if (None, None) not in cache:
                    raise RuntimeError(
                        f"Не удалось получить полный снимок расходов: {error}"
                    ) from error
                server_documents = list(cache[(None, None)])
                snapshot_available = True
                snapshot_error = str(error)
                documents, expense_online = self._expense_document_snapshot(
                    date_from, date_to, server_snapshot=(server_documents, False),
                )
        else:
            snapshot_error = "Объект не связан с реестром расходов; суммы расходов неизвестны."

        if server_id is not None and snapshot_available:
            confirmed_expenses, excluded_expenses = collect_object_expenses(
                documents, int(server_id), date_from, date_to,
            )
        else:
            confirmed_expenses, excluded_expenses = [], []

        billing_members = None
        material_markup_percent = 0
        if server_id is not None and expense_online:
            progress("Проверяем состав выставленных счетов…")
            try:
                membership = request_expense_api("GET", "/api/customer-invoices", params={"object_id": int(server_id)})
                if isinstance(membership.get("members"), dict):
                    billing_members = membership["members"]
                    material_markup_percent = membership.get("material_terms", {}).get("percent", 0)
            except Exception:
                logging.warning("Customer invoice membership unavailable for object report")

        work_range, unsynced_shift_count, unsynced_shift_states = (
            self._object_work_history_range(
                object_row,
                date_from if not options["all_period"] else None,
                date_to if not options["all_period"] else None,
            )
        )
        work_start, work_end = work_range
        if options["all_period"]:
            related_dates = [
                str(document.get("document_date") or "")
                for document in (*confirmed_expenses, *excluded_expenses)
                if document.get("document_date")
            ]
            all_dates = [value for value in (work_start, work_end, *related_dates) if value]
            selected_from = min(all_dates) if all_dates else None
            selected_to = max(all_dates) if all_dates else None
        else:
            selected_from, selected_to = date_from, date_to

        customer_report = None
        if selected_from and selected_to:
            progress("Сверяем смены и расчёт клиентских условий…")
            customer_report = self.collect_invoice_report(selection={
                "company": object_row["company"],
                "object_id": object_row["id"],
                "sync_id": object_row["sync_id"],
                "date_from": selected_from,
                "date_to": selected_to,
                "is_fast_pris": False,
                "allow_fast_pris_draft": False,
            })
            customer_report = self._prepare_invoice_view(customer_report)
        else:
            customer_report = {
                "object_id": object_row["id"],
                "sync_id": object_row["sync_id"],
                "company": object_row["company"],
                "object": object_row["name"],
                "date_from": "",
                "date_to": "",
                "journal_rows": [],
                "journal_segments": {},
                "prepared_rows": [],
                "cost_lines": [],
                "warnings": [],
                "totals": {
                    "hours": 0.0, "without_ob_hours": 0.0, "ob_categories": {},
                    "known_subtotal": 0.0, "invoice_total": 0.0,
                },
            }

        unknown_trip_rows = [
            row for row in customer_report.get("journal_rows", [])
            if row.get("entry_type") in WORK_TYPES and row.get("transport") is None
        ]
        if unknown_trip_rows:
            customer_report["totals"]["invoice_total"] = None
            customer_report.setdefault("warnings", []).append(
                "Число поездок неизвестно; расчёт клиенту неполный."
            )
            customer_report.setdefault("cost_lines", []).append({
                "label": "Поездки - количество неизвестно",
                "quantity": None, "unit": "st", "rate": None, "amount": None,
            })

        if options["all_period"]:
            period_label = (
                f"за весь объект; фактический диапазон данных {selected_from} — {selected_to}"
                if selected_from and selected_to else
                "за весь объект; датированные записи отсутствуют"
            )
        else:
            period_label = f"{selected_from} — {selected_to}"

        incomplete_reasons = []
        if snapshot_error:
            incomplete_reasons.append(snapshot_error)
        if server_id is not None and snapshot_available and not expense_online:
            incomplete_reasons.append("Использован последний локальный снимок расходов; он может быть устаревшим.")
            if len(documents) >= EXPENSE_DOCUMENT_PAGE_SIZE:
                incomplete_reasons.append(
                    "Локальный снимок достиг лимита 1000 документов; полнота не подтверждена."
                )
        if excluded_expenses:
            incomplete_reasons.append(
                f"Не включено в расходы документов, требующих проверки или подтверждения: "
                f"{len(excluded_expenses)}."
            )
        if unsynced_shift_count:
            states = ", ".join(sorted(unsynced_shift_states.split(",")))
            incomplete_reasons.append(
                f"В выборке есть несинхронизированные или конфликтующие смены: "
                f"{unsynced_shift_count}; состояния: {states}."
            )
        if customer_report.get("totals", {}).get("without_ob_hours") is None:
            incomplete_reasons.append("Распределение обычных и OB-часов не полностью подтверждено.")
        if unknown_trip_rows:
            incomplete_reasons.append("Число поездок в части рабочих записей неизвестно.")
        if options["include_customer_cost"] and customer_report.get("totals", {}).get("invoice_total") is None:
            incomplete_reasons.append("Расчёт клиенту неполный: есть неизвестные цены или доплаты.")
        if any(document["share"].get("gross_amount") is None for document in confirmed_expenses):
            incomplete_reasons.append("У части подтверждённых распределений неизвестна сумма доли объекта.")
        if options.get("language") == "sv" and options.get("review_note"):
            incomplete_reasons.append(options["review_note"])

        data = {
            "object": dict(object_row),
            "period_label": period_label,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "customer_report": customer_report,
            "include_customer_cost": options["include_customer_cost"],
            "include_copies": options["include_copies"],
            "attachment_mode": options.get("attachment_mode", "auto"),
            "expenses": confirmed_expenses,
            "billing_members": billing_members,
            "material_markup_percent": material_markup_percent,
            "excluded_expenses": excluded_expenses,
            "expense_snapshot_available": snapshot_available,
            "expense_snapshot_online": expense_online,
            "incomplete_reasons": incomplete_reasons,
            "language": options.get("language", "ru"),
            "customer_name": options.get("customer_name", ""),
        }
        logging.info("Full object report: data_preparation=%.2fs", time.perf_counter() - started)
        if options.get("language") == "sv":
            return {
                "review_data": data, "options": options,
                "selected_from": selected_from, "selected_to": selected_to,
            }
        return self._finish_full_object_package(data, options, selected_from, selected_to, progress)

    def _finish_full_object_package(self, data, options, selected_from, selected_to, progress):
        started = time.perf_counter()
        object_row = data["object"]
        confirmed_expenses = data["expenses"]
        source_paths, source_errors = {}, {}
        with tempfile.TemporaryDirectory(prefix="smartreport-object-originals-") as directory:
            if options["include_copies"]:
                supporting_documents = []
                seen_supports = set()
                for document in confirmed_expenses:
                    for supporting in document.get("supporting_documents") or []:
                        key = expense_document_key(supporting)
                        if key and key not in seen_supports:
                            seen_supports.add(key)
                            supporting_documents.append(supporting)
                source_paths, source_errors = self._download_object_report_originals(
                    confirmed_expenses + supporting_documents, directory, progress,
                    getattr(self, "_report_original_cache", None) if data["expense_snapshot_online"] else None,
                )
                for document in confirmed_expenses:
                    key = expense_document_key(document)
                    combined_paths = list(source_paths.get(key, []))
                    combined_errors = []
                    if source_errors.get(key):
                        combined_errors.append(source_errors[key])
                    for supporting in document.get("supporting_documents") or []:
                        supporting_key = expense_document_key(supporting)
                        combined_paths.extend(source_paths.pop(supporting_key, []))
                        support_error = source_errors.pop(supporting_key, None)
                        if support_error:
                            combined_errors.append(
                                f"Подтверждающий документ #{supporting.get('id')}: {support_error}"
                            )
                    source_paths[key] = combined_paths
                    if combined_errors:
                        source_errors[key] = "; ".join(combined_errors)
            preview_dir = tempfile.TemporaryDirectory(prefix="smartreport-preview-")
            output_path = self._reserve_object_report_path(
                object_row, selected_from, selected_to, options["all_period"], Path(preview_dir.name),
            )
            try:
                progress("Формируем PDF и проверяем приложения…")
                assembly_started = time.perf_counter()
                result = write_object_report_package(
                    output_path, data, font=DEFAULT_FONT, bold_font=DEFAULT_FONT_BOLD,
                    source_paths=source_paths, source_errors=source_errors,
                )
                logging.info("Full object report: attachments=%.2fs pdf=%.2fs pages=%s",
                             assembly_started - started, time.perf_counter() - assembly_started,
                             result.get("page_count"))
            except Exception:
                preview_dir.cleanup()
                raise
        result["preview_dir"] = preview_dir
        return result

    def _reserve_object_report_path(self, object_row, date_from, date_to, all_period, reports_dir):
        reports_dir.mkdir(parents=True, exist_ok=True)
        period = (
            f"{date_from or 'no-date'}_{date_to or 'no-date'}"
            if date_from or date_to else "all-period"
        )
        if all_period:
            period = f"all_{period}"
        parts = [
            "Full-object-report",
            safe_folder_name(str(object_row.get("name") or "object")),
            safe_folder_name(str(object_row.get("markning") or "no-mark")),
            safe_folder_name(period),
        ]
        stem = "_".join(part[:70].rstrip(" .") or "object" for part in parts)
        return reports_dir / f"{stem}.pdf"

    def update_object_archive_action(self):
        selected = self.table_objects.currentRow()
        if selected < 0:
            self.object_archive_button.setText("Выберите объект")
            self.object_archive_button.setEnabled(False)
            return
        item = self.table_objects.item(selected, 0)
        object_id = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        conn = get_db_connection()
        row = conn.execute(
            "SELECT is_active, sync_id, server_id FROM objects WHERE id = ?", (object_id,)
        ).fetchone() if object_id is not None else None
        pending = conn.execute(
            "SELECT 1 FROM object_sync_outbox WHERE object_id = ? LIMIT 1", (object_id,)
        ).fetchone() if object_id is not None else None
        conn.close()
        if row is None:
            self.object_archive_button.setText("Выберите объект")
            self.object_archive_button.setEnabled(False)
        elif not row["sync_id"] or not row["server_id"]:
            self.object_archive_button.setText("Ожидает связи с сервером")
            self.object_archive_button.setToolTip("Изменение активности доступно после устойчивой синхронизации объекта.")
            self.object_archive_button.setEnabled(False)
        elif pending:
            self.object_archive_button.setText("Синхронизация ожидается")
            self.object_archive_button.setToolTip("Дождитесь подтверждения текущего изменения объекта.")
            self.object_archive_button.setEnabled(False)
        else:
            archived = not bool(row["is_active"])
            self.object_archive_button.setText("Восстановить из архива" if archived else "В архив")
            self.object_archive_button.setToolTip("")
            self.object_archive_button.setEnabled(True)

    def toggle_object_archive(self):
        selected = self.table_objects.currentRow()
        if selected < 0:
            return
        item = self.table_objects.item(selected, 0)
        object_id = int(item.data(Qt.ItemDataRole.UserRole)) if item is not None else 0
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            row = cursor.execute(
                "SELECT is_active, sync_id, server_id FROM objects WHERE id = ?", (object_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Выбранный объект больше не существует.")
            if not row["sync_id"] or not row["server_id"]:
                raise ValueError("Объект ещё не имеет устойчивой связи с сервером.")
            if cursor.execute(
                "SELECT 1 FROM object_sync_outbox WHERE object_id = ? LIMIT 1", (object_id,)
            ).fetchone():
                raise ValueError("Предыдущее изменение объекта ещё не подтверждено сервером.")
            activating = not bool(row["is_active"])
            operation = "activate" if activating else "deactivate"
            cursor.execute(
                "UPDATE objects SET is_active = ? WHERE id = ? AND is_active = ?",
                (int(activating), object_id, int(bool(row["is_active"]))),
            )
            if cursor.rowcount != 1:
                raise ValueError("Состояние объекта изменилось; обновите справочник и повторите действие.")
            enqueue_object_sync_event(cursor, object_id, operation)
            conn.commit()
        except Exception as error:
            conn.rollback()
            conn.close()
            QMessageBox.warning(self, "Архив объектов", str(error))
            self.load_objects_table()
            return
        conn.close()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def _schedule_employee_status_update(self):
        if getattr(self, "_employee_status_pending", False):
            return
        request_id = getattr(self, "_employee_status_request_id", 0) + 1
        self._employee_status_request_id = request_id
        self._employee_status_pending = True
        task = EmployeeStatusTask(request_id)
        task.signals.completed.connect(self._on_employee_status_updated)
        QThreadPool.globalInstance().start(task)

    def _on_employee_status_updated(
        self, request_id, pin_statuses, pin_error, card_states, card_error,
    ):
        if request_id != getattr(self, "_employee_status_request_id", None):
            return
        self._employee_status_pending = False
        self._employee_pin_statuses = pin_statuses
        self._employee_pin_error = pin_error
        self._employee_card_states = card_states
        self._employee_card_error = card_error
        self.load_employees_table(refresh_status=False)

    def load_employees_table(self, refresh_status=True):
        if self.table_employees.state() == QTableWidget.State.EditingState:
            return
        if refresh_status:
            self._schedule_employee_status_update()

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT is_active, COUNT(*) FROM employees GROUP BY is_active")
        counts = {int(row[0]): int(row[1]) for row in cursor.fetchall()}
        pin_error = getattr(self, "_employee_pin_error", "")
        counts_text = f"Активных: {counts.get(1, 0)} | Неактивных: {counts.get(0, 0)}"
        if pin_error:
            counts_text += " | Статус ПИН недоступен"
        self.employee_counts_label.setText(counts_text)
        self.employee_counts_label.setToolTip(pin_error)
        cursor.execute("""
            SELECT id, name, salary_rate, is_active, card_server_id
            FROM employees
            WHERE is_active = 1 OR ? = 1
            ORDER BY is_active DESC, name, id
        """, (int(self.show_inactive_employees_check.isChecked()),))
        rows = cursor.fetchall()
        conn.close()

        pin_statuses = getattr(self, "_employee_pin_statuses", {})
        card_states = getattr(self, "_employee_card_states", {})
        card_error = getattr(self, "_employee_card_error", "")

        display_rows = {}
        portrait_ids = {}
        for row in rows:
            employee_id, name, rate, is_active = int(row[0]), row[1], row[2], bool(row[3])
            has_pin = pin_statuses.get(name.strip().lower(), None)
            state = card_states.get(employee_sync_key(name))
            if state and state.get("name") == name and row[4] in (None, state.get("id")):
                portrait_ids[employee_id] = state.get("id")
            issues = (state.get("missing", []) + state.get("warnings", [])) if state else []
            summary = ("Не хватает данных" if issues else "Данные заполнены") if state else "Карточка недоступна"
            pin_text = "Неизвестно" if has_pin is None else "Задан" if has_pin else "Не задан"
            display_rows[employee_id] = (
                (
                    name, f"{rate:.2f}" if rate else "0.00",
                    "Активен" if is_active else "Неактивен", pin_text, summary,
                ),
                (),
                (
                    "", "", "",
                    "",
                    "\n".join(issues) if state else card_error or "Обновите справочник.",
                ),
            )

        if portrait_ids != getattr(self, "_employee_portrait_ids", {}) and hasattr(self, "employee_portrait"):
            self.employee_portrait.clear()
        self._employee_portrait_ids = portrait_ids
        if self._catalog_table_matches(self.table_employees, display_rows):
            return

        view_state = self._capture_catalog_table_view(self.table_employees)
        table = self.table_employees
        was_blocked = table.blockSignals(True)
        was_enabled = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        was_sorting = table.isSortingEnabled()
        sort_column = table.horizontalHeader().sortIndicatorSection()
        sort_order = table.horizontalHeader().sortIndicatorOrder()
        table.setSortingEnabled(False)
        try:
            table.setRowCount(len(rows))
            for row_idx, row in enumerate(rows):
                employee_id, name, _rate, is_active = int(row[0]), row[1], row[2], bool(row[3])
                values = display_rows[employee_id][0]
                has_pin = pin_statuses.get(name.strip().lower(), None)
                name_item = QTableWidgetItem(values[0])
                name_item.setData(Qt.ItemDataRole.UserRole, employee_id)
                table.setItem(row_idx, 0, name_item)
                table.setItem(row_idx, 1, QTableWidgetItem(values[1]))

                status_item = QTableWidgetItem(values[2])
                table.setItem(row_idx, 2, status_item)
                pin_item = QTableWidgetItem(values[3])
                if has_pin:
                    desktop_theme.item_color(pin_item, "#68D391", foreground=True)
                elif has_pin is False:
                    desktop_theme.item_color(pin_item, "#F6AD55", foreground=True)
                table.setItem(row_idx, 3, pin_item)
                if table.columnCount() >= 5:
                    card_item = QTableWidgetItem(values[4])
                    card_item.setToolTip(display_rows[employee_id][2][4])
                    table.setItem(row_idx, 4, card_item)
                if not is_active:
                    for column in range(table.columnCount()):
                        cell = table.item(row_idx, column)
                        desktop_theme.item_color(cell, "#A0AEC0", foreground=True)
                        desktop_theme.item_color(cell, "#2D3748")
        finally:
            table.setSortingEnabled(was_sorting)
            if was_sorting and sort_column >= 0:
                table.sortItems(sort_column, sort_order)
            table.blockSignals(was_blocked)
            table.setUpdatesEnabled(was_enabled)

        desktop_theme.refresh_table_item_colors(table)
        self._restore_catalog_table_view(table, view_state)
        self.update_employee_status_action()

    def update_employee_status_action(self):
        selected = self.table_employees.currentRow()
        if selected < 0:
            self.employee_status_button.setText("Выберите сотрудника")
            self.employee_status_button.setEnabled(False)
            return
        item = self.table_employees.item(selected, 0)
        employee_id = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        conn = get_db_connection()
        row = conn.execute(
            "SELECT name, is_active FROM employees WHERE id = ?", (employee_id,)
        ).fetchone() if employee_id is not None else None
        conn.close()
        if row is None:
            self.employee_status_button.setText("Выберите сотрудника")
            self.employee_status_button.setEnabled(False)
            return
        self.employee_status_button.setText(
            "Деактивировать сотрудника" if row["is_active"] else "Активировать сотрудника"
        )
        self.employee_status_button.setEnabled(True)

    def reset_employee_pin_desktop(self):
        selected = self.table_employees.currentRow()
        if selected < 0:
            QMessageBox.warning(self, "Внимание", "Выберите сотрудника!")
            return
        emp_name = self.table_employees.item(selected, 0).text()
        
        new_pin, ok = QInputDialog.getText(
            self, 
            "Установка ПИН-кода", 
            f"Введите новый ПИН-код для сотрудника:\n{emp_name}", 
            QLineEdit.EchoMode.Normal
        )
        
        if ok and new_pin.strip():
            try:
                ensure_sync_dataset()
                headers = sync_headers()
                response = requests.post(
                    f"{CLOUD_URL}/admin/set-user-pin", 
                    headers=headers, 
                    json={"username": emp_name, "pin": new_pin.strip()}, 
                    timeout=5
                )
                if response.status_code == 200:
                    QMessageBox.information(self, "Успех", f"ПИН-код для {emp_name} успешно установлен!")
                    self.load_employees_table()
                else:
                    QMessageBox.critical(self, "Ошибка", f"Сервер отклонил запрос:\n{response.text}")
            except Exception as e:
                QMessageBox.critical(self, "Ошибка", f"Не удалось связаться с облаком:\n{e}")

    def add_or_update_employee(self):
        name = self.new_emp_input.text().strip()
        rate_val = parse_float(self.new_emp_rate_input.text(), 0.0)
        if not name:
            return
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute('''
                INSERT INTO employees (name, salary_rate) VALUES (?, ?)
                ON CONFLICT(name) DO UPDATE SET salary_rate = ?
            ''', (name, rate_val, rate_val))
            enqueue_employee_sync_event(cursor, name, "activate")
            conn.commit()
        except Exception:
            conn.rollback()
            conn.close()
            raise
        conn.close()
        self.new_emp_input.clear()
        self.new_emp_rate_input.clear()
        self.load_dropdowns()
        self.background_sync_with_cloud()

    def toggle_employee_active(self):
        selected = self.table_employees.currentRow()
        if selected < 0:
            return
        item = self.table_employees.item(selected, 0)
        employee_id = int(item.data(Qt.ItemDataRole.UserRole)) if item is not None else 0
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            row = cursor.execute(
                "SELECT name, is_active FROM employees WHERE id = ?", (employee_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Выбранный сотрудник больше не существует.")
            employee_name = row["name"]
            employee_key = employee_sync_key(employee_name)
            pending = cursor.execute(
                "SELECT 1 FROM employee_sync_outbox WHERE employee_key = ? "
                "UNION ALL SELECT 1 FROM employee_restore_outbox WHERE employee_key = ? LIMIT 1",
                (employee_key, employee_key),
            ).fetchone()
            if pending:
                raise ValueError("Предыдущее изменение сотрудника ещё не подтверждено сервером.")
            activating = not bool(row["is_active"])
            operation = "activate" if activating else "deactivate"
            cursor.execute(
                "UPDATE employees SET is_active = ? WHERE id = ? AND is_active = ?",
                (int(activating), employee_id, int(bool(row["is_active"]))),
            )
            if cursor.rowcount != 1:
                raise ValueError("Состояние сотрудника изменилось; обновите список и повторите действие.")
            event_id = enqueue_employee_sync_event(cursor, employee_name, operation)
            if activating and event_id is None:
                raise ValueError("Активация не поставлена в очередь: локальный tombstone не подтверждён.")
            conn.commit()
        except Exception as error:
            conn.rollback()
            conn.close()
            QMessageBox.warning(self, "Сотрудники", str(error))
            self.load_employees_table()
            return
        conn.close()
        self.load_dropdowns()
        self.sync_with_cloud()

    def save_shift(self):
        date = self.date_input.text().strip()
        emp = self.emp_cb.currentText()
        comp = self.comp_cb.currentText()
        obj_name = self.obj_cb.currentData() or self.obj_cb.currentText()
        record_type = self.record_type_cb.currentData() or RECORD_TYPE_WORK
        try:
            shift_date = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            QMessageBox.warning(self, "Ошибка", "Некорректная дата (ожидается формат YYYY-MM-DD).")
            return
        if shift_date > datetime.now().date() + timedelta(days=7):
            QMessageBox.warning(self, "Ошибка", "Нельзя отправлять смены более чем на 7 дней вперёд.")
            return
        if record_type != RECORD_TYPE_WORK and getattr(self, "__dict__", {}).get("_new_time_facts") is not None:
            answer = QMessageBox.question(
                self, "Фактическое время работы",
                "Ранее введённые интервалы работы не войдут в эту запись и будут очищены после сохранения. Продолжить?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        conn = get_db_connection()
        cursor = conn.cursor()
        if not cursor.execute("SELECT 1 FROM employees WHERE name=? AND is_active=1", (emp,)).fetchone():
            conn.close()
            QMessageBox.warning(self, "Ошибка", "Указанный сотрудник не найден или неактивен.")
            return
        if not cursor.execute("SELECT 1 FROM companies WHERE name=?", (comp,)).fetchone():
            conn.close()
            QMessageBox.warning(self, "Ошибка", "Указанная фирма не найдена.")
            return
        ob_result = None
        if record_type == RECORD_TYPE_OB:
            if not ob_schema_ready(cursor):
                conn.close()
                QMessageBox.warning(self, "Требуется миграция", "Сначала выполните migrate_ob.py с резервной копией desktop-базы.")
                return
            try:
                base_rate = get_local_employee_ob_base_rate(cursor, emp, date)
                if not payroll_history.rate_known(cursor, emp, date, base_rate):
                    raise ValueError("В профиле сотрудника не настроена базовая ставка. Попросите администратора обновить профиль.")
                ob_result = calculate_payroll_ob(
                    date, self.ob_start_time.currentText(),
                    self.ob_end_time.currentText(),
                    base_rate,
                    emp, comp, obj_name,
                )
                date = ob_result["start_date"]
            except (TypeError, ValueError) as error:
                conn.close()
                QMessageBox.warning(self, "Некорректный интервал OB", str(error))
                return
        if record_type in SPECIAL_OBJECTS:
            special_row, error = resolve_special_object(
                cursor, comp, record_type, object_name=obj_name
            )
            if error or not special_row:
                conn.close()
                QMessageBox.warning(self, "Справочник объекта", error or "Выберите существующую справочную запись для выбранного типа.")
                return
        elif record_type not in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
            conn.close()
            QMessageBox.warning(self, "Тип записи", "Необходимо выбрать известный тип записи.")
            return
        else:
            cursor.execute(
                "SELECT COALESCE(markning, ''), service_type FROM objects "
                "WHERE company = ? AND name = ? AND is_active = 1",
                (comp, obj_name),
            )
            object_row = cursor.fetchone()
            if object_row and (
                object_row["service_type"] is not None
                or legacy_service_type(obj_name, object_row[0]) is not None
            ):
                conn.close()
                QMessageBox.warning(self, "Тип записи", "Служебные объекты нельзя сохранить как обычную работу.")
                return
        
        hours_val = ob_result["total_hours"] if ob_result else parse_float(self.hours_input.text(), -1)
        
        rate_input_str = self.rate_input.text().strip()
        if rate_input_str:
            rate_val = parse_float(rate_input_str, -1)
        else:
            rate_val = 0.0

        trans_val = float(self.trans_input.isChecked())
        comment = self.comment_input.text().strip()
        customer_base_rate = rate_val if rate_input_str else None
        if record_type == RECORD_TYPE_OB:
            rate_val = 0.0
        elif record_type in SPECIAL_OBJECTS:
            rate_val = 0.0
            trans_val = 0.0

        if (customer_base_rate is not None and (
                not math.isfinite(customer_base_rate) or not 0 <= customer_base_rate <= 100000)):
            conn.close()
            QMessageBox.warning(self, "Ошибка", "Клиентская ставка должна быть от 0 до 100000 SEK.")
            return
        if (not math.isfinite(hours_val) or not math.isfinite(rate_val)
                or not 0 < hours_val <= 24 or not 0 <= rate_val <= 100000
                or not math.isfinite(trans_val) or not 0 <= trans_val <= 10000):
            conn.close()
            QMessageBox.warning(self, "Ошибка", "Проверьте часы, ставку и транспорт (от 0 до 10000)!")
            return

        quote = None
        facts = None
        try:
            supplied_facts = (
                getattr(self, "__dict__", {}).get("_new_time_facts")
                if record_type == RECORD_TYPE_WORK else None
            )
            if supplied_facts is not None:
                facts = customer_intervals.time_facts(supplied_facts, date, hours_val)
            elif record_type != RECORD_TYPE_OB and (hours_val < 0.5 or hours_val % 0.5 != 0):
                raise ValueError("Часы должны быть от 0.5 до 24 с шагом 0.5.")
        except ValueError as error:
            conn.close()
            QMessageBox.warning(self, "Фактическое время", str(error))
            return
        if record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
            try:
                quote = new_shift_pricing(cursor, "shifts", {
                    "date": date, "company": comp, "object_name": obj_name,
                }, manual_base=customer_base_rate)
            except ValueError as error:
                conn.close()
                QMessageBox.warning(self, "Клиентские цены", str(error))
                return
        sync_id = str(uuid.uuid4())
        cursor.execute('''
            INSERT INTO shifts (
                date, employee, company, object_name, hours, rate, transport, comment,
                invoiced, sync_id, sync_version, entry_type, work_rate_cache, work_transport_cache
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?, ?)
        ''', (
            date, emp, comp, obj_name, hours_val, rate_val, trans_val, comment,
            sync_id, record_type,
            rate_val if record_type == RECORD_TYPE_WORK else 0.0,
            trans_val if record_type == RECORD_TYPE_WORK else 0.0
        ))
        if ob_result:
            shift_id = cursor.lastrowid
            cursor.execute(
                "UPDATE shifts SET start_time = ?, end_time = ?, ob_base_rate = ? WHERE id = ?",
                (ob_result["start_time"], ob_result["end_time"], ob_result["segments"][0]["base_rate"], shift_id),
            )
            replace_ob_segments(cursor, sync_id, ob_result["segments"])
        if quote:
            store_pricing(cursor, "shifts", sync_id, quote)
        if facts is not None:
            customer_intervals.store_time(cursor, "shifts", sync_id, facts)
        payload = {
            "date": date, "employee": emp, "company": comp, "object_name": obj_name,
            "hours": hours_val, "rate": rate_val, "transport": trans_val,
            "comment": comment, "invoiced": 0, "record_type": record_type
        }
        if ob_result:
            payload.update({
                "start_time": ob_result["start_time"],
                "end_time": ob_result["end_time"],
            })
        payload["customer_pricing"] = cursor.execute(
            "SELECT customer_pricing FROM shifts WHERE sync_id=?", (sync_id,)
        ).fetchone()[0]
        payload["time_facts"] = facts
        enqueue_shift_operation(cursor, sync_id, 'upsert', 0, payload)
        conn.commit()
        conn.close()
        if getattr(self, "__dict__", {}).get("_new_time_facts") is not None:
            self.clear_new_time_facts()
        
        if record_type in (
            RECORD_TYPE_WORK, RECORD_TYPE_OB, RECORD_TYPE_VACATION, RECORD_TYPE_HOLIDAY,
            RECORD_TYPE_UNPAID_LEAVE,
        ):
            self.background_sync_with_cloud()
            QMessageBox.information(self, "Успех", "OB-интервал сохранён и рассчитан." if record_type == RECORD_TYPE_OB else "Смена успешно сохранена!")
            if quote and (quote["base"] is None or (trans_val and quote["travel"] is None)):
                QMessageBox.warning(
                    self, "Клиентские цены не заданы",
                    "Смена сохранена без полной клиентской цены. Проверьте справочник объекта; "
                    "недостающие цены будут явно показаны в фактуре.",
                )
        else:
            QMessageBox.information(self, "Сохранено локально", "Запись сохранена отдельно от рабочих часов. Сервер не поддерживает этот тип, поэтому запись остаётся в локальной очереди.")
        self.load_shifts_history()
        return True

    def load_shifts_history(self):
        try:
            table = self.table_shifts
            selected_shift_ids = {
                table.item(index.row(), 0).text()
                for index in table.selectionModel().selectedRows()
                if table.item(index.row(), 0) is not None
            }
            current_item = table.item(table.currentRow(), 0) if table.currentRow() >= 0 else None
            current_shift_id = current_item.text() if current_item is not None else None
            current_column = max(table.currentColumn(), 0)
            vertical_scroll = table.verticalScrollBar().value()
            horizontal_scroll = table.horizontalScrollBar().value()
            conn = get_db_connection()
            cursor = conn.cursor()
            has_ob_schema = ob_schema_ready(cursor)
            if all(hasattr(self, name) for name in (
                "filter_date_from", "filter_date_to", "filter_emp", "filter_comp",
                "filter_obj", "filter_status",
            )):
                rows = self._shift_history_query(cursor)
            else:
                rows = cursor.execute("SELECT * FROM shifts ORDER BY id DESC LIMIT 200").fetchall()
            delete_states = {
                row["sync_id"]: row["state"] for row in cursor.execute(
                    "SELECT sync_id,state FROM shift_sync_outbox WHERE operation='delete' ORDER BY id"
                )
            }

            ob_segments_by_id = {}
            if has_ob_schema:
                sync_ids = [row["sync_id"] for row in rows if row["entry_type"] == RECORD_TYPE_OB and row["sync_id"]]
                for sid in sync_ids:
                    ob_segments_by_id[sid] = get_ob_segments(cursor, sid)
            conn.close()

            self.table_shifts.setRowCount(len(rows))
            for row_idx, row in enumerate(rows):
                status_text, status_colors = shift_billing_status(row)
                if status_text == "Часы подтверждены":
                    status_text += " · клиентская стоимость не рассчитана"
                delete_state = delete_states.get(row["sync_id"])
                if delete_state in ("pending", "blocked"):
                    status_text += " · Удаление ожидает сервера"
                elif delete_state == "conflict":
                    status_text += " · Удаление отклонено"

                entry_type = row["entry_type"] or RECORD_TYPE_WORK
                has_start = bool("start_time" in row.keys() and row["start_time"])
                has_end = bool("end_time" in row.keys() and row["end_time"])
                if entry_type == RECORD_TYPE_WORK and has_start and has_end:
                    entry_type = RECORD_TYPE_OB
                short_type = record_type_short_label(entry_type)
                prices = row_prices(dict(row)) if entry_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB) else None

                def client_rate(value):
                    return f"{value:.2f}" if value is not None else "Не задана"

                detalization = ""
                detail_tooltip = ""
                if has_ob_schema and entry_type == RECORD_TYPE_OB:
                    segments = ob_segments_by_id.get(row["sync_id"], [])
                    detalization = format_ob_detail(row['start_time'], row['end_time'], row['hours'], segments)
                    if segments:
                        ob_amount = sum(segment["amount"] for segment in segments)
                        detail_tooltip = ";\n".join(
                            f"{s['segment_date']} {s['start_time']}–{s['end_time']}: {s['hours']:.2f} ч (×{s['multiplier']:.2f}, {s['amount']:.2f} kr)"
                            for s in segments
                        ) + f"\nЗарплатное начисление OB: {ob_amount:.2f} kr (не клиентские доплаты)"
                    elif has_start and has_end:
                        detail_tooltip = "Сохранённые OB-сегменты отсутствуют; просмотр не пересчитывает и не сохраняет их."
                elif entry_type == RECORD_TYPE_ATF:
                    detalization = "АТФ (p1000)"
                elif entry_type == RECORD_TYPE_SICK:
                    detalization = "Больничный (p1001)"
                elif entry_type == RECORD_TYPE_VACATION:
                    detalization = "Отпуск / Semestertimmar (p1002)"
                elif entry_type == RECORD_TYPE_HOLIDAY:
                    detalization = "Красные дни / Röda dagar (p1004)"

                values = [
                    row["id"],                                       # 0: ID
                    row["date"],                                     # 1: Дата
                    row["employee"],                                 # 2: Сотрудник
                    row["company"],                                  # 3: Фирма
                    row["object_name"],                              # 4: Объект
                    short_type,                                      # 5: Тип
                    f"{float(row['hours'] or 0.0):.1f}",             # 6: Часы
                    detalization,                                    # 7: Детализация / OB
                    client_rate(prices["base"]) if prices else "—",
                    f"{float(row['transport'] or 0.0):.1f}" if row['transport'] else "0.0", # 9: Транспорт
                    row["comment"] or "",                            # 10: Комментарий
                    status_text,                                     # 11: Статус фактуры
                ]

                for col_idx, val in enumerate(values):
                    it = QTableWidgetItem(str(val))
                    if col_idx == 0:
                        it.setData(Qt.ItemDataRole.UserRole, row["id"])
                        it.setData(Qt.ItemDataRole.UserRole + 1, row["sync_id"])
                    if col_idx in (1, 5, 6, 8, 9, 11):
                        it.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
                    if col_idx == 7 and detail_tooltip:
                        it.setToolTip(detail_tooltip)
                    elif col_idx == 8:
                        it.setToolTip("Применённая историческая клиентская цена из того же снимка, что и в отчёте. Не зарплатная ставка.")
                    elif col_idx in (2, 3, 4, 7, 10) and val:
                        it.setToolTip(str(val))
                    if status_colors:
                        desktop_theme.item_color(it, status_colors[0])
                        desktop_theme.item_color(it, status_colors[1], foreground=True)
                    self.table_shifts.setItem(row_idx, col_idx, it)
            desktop_theme.refresh_table_item_colors(table)
            self.load_dropdowns(refresh_tables=False)
            current_tab = self.tabs.currentWidget() if getattr(self, "tabs", None) else None
            catalog_tab = getattr(self, "tab_sprav", None)
            if (
                catalog_tab is not None
                and (
                    current_tab is catalog_tab
                    or isinstance(current_tab, QScrollArea) and current_tab.widget() is catalog_tab
                )
            ):
                self.load_companies_table()
                self.load_objects_table()
                self.load_employees_table()
            selection_model = table.selectionModel()
            for row_idx, row in enumerate(rows):
                if str(row["id"]) in selected_shift_ids:
                    selection_model.select(
                        table.model().index(row_idx, 0),
                        QItemSelectionModel.SelectionFlag.Select
                        | QItemSelectionModel.SelectionFlag.Rows,
                    )
                if str(row["id"]) == current_shift_id:
                    selection_model.setCurrentIndex(
                        table.model().index(row_idx, current_column),
                        QItemSelectionModel.SelectionFlag.NoUpdate,
                    )
            table.verticalScrollBar().setValue(vertical_scroll)
            table.horizontalScrollBar().setValue(horizontal_scroll)
            self.update_reopen_shift_action()
        except Exception as e:
            QMessageBox.critical(self, "Ошибка", f"Не удалось обновить данные: {e}")

    def can_request_shift_reopen(self):
        role = desktop_auth.current_user().get("role") or desktop_auth.saved_account_role()
        return role == "admin"

    def update_reopen_shift_action(self):
        if not hasattr(self, "reopen_shift_btn"):
            return
        selected = self.table_shifts.currentRow()
        status = self.table_shifts.item(selected, 11) if selected >= 0 else None
        self.reopen_shift_btn.setEnabled(
            self.can_request_shift_reopen()
            and status is not None
            and ("Выставлен" in status.text() or "Часы подтверждены" in status.text())
        )

    def reopen_selected_shift(self):
        if not self.can_request_shift_reopen():
            QMessageBox.warning(self, "Доступ запрещён", "Возврат в работу доступен только директору/администратору.")
            return
        selected = self.table_shifts.currentRow()
        if selected < 0:
            QMessageBox.warning(self, "Выберите смену", "Выделите выставленную смену в истории.")
            return
        local_id = self.table_shifts.item(selected, 0).text()
        conn = get_db_connection()
        try:
            row = conn.execute("SELECT * FROM shifts WHERE id=?", (local_id,)).fetchone()
            if row is None:
                raise ValueError("Запись не найдена. Обновите историю.")
            row = dict(row)
            if not row["invoiced"] and not shift_hours_confirmed(row):
                raise ValueError("Смена уже в работе. Повторный возврат не нужен.")
            if conn.execute(
                "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? "
                "AND (state IN ('pending','blocked') OR operation<>'delete')", (row["sync_id"],),
            ).fetchone():
                raise ValueError("Есть несогласованные изменения этой смены. Сначала завершите обмен и проверьте конфликт.")
            if not row["sync_id"] or row["sync_version"] < 1:
                raise ValueError("Смена ещё не согласована с сервером. Сначала завершите обмен.")
            fixed = row_prices(row).get("fixed")
            if fixed and set(fixed["members"]) != {row["sync_id"]}:
                reply = QMessageBox.question(
                    self, "Связанный Fast pris",
                    "Эта смена входит в связанный Fast pris. Отдельно открыть её нельзя; "
                    "возврат всего состава выполняется в отчёте. Никакие смены сейчас не изменятся.\n"
                    "Перейти к соответствующему отчёту?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply == QMessageBox.StandardButton.Yes:
                    target = conn.execute(
                        "SELECT * FROM objects WHERE sync_id=?", (fixed["object_sync_id"],),
                    ).fetchone()
                    if target is None:
                        raise ValueError("Объект связанного Fast pris не найден в справочнике. Откройте исходный отчёт вручную.")
                    if "is_active" in target.keys() and not target["is_active"]:
                        self.inv_show_archived.setChecked(True)
                    self.inv_comp_cb.setCurrentText(row["company"])
                    self.inv_date_from.setDate(QDate.fromString(fixed["date_from"], "yyyy-MM-dd"))
                    self.inv_date_to.setDate(QDate.fromString(fixed["date_to"], "yyyy-MM-dd"))
                    self.load_invoice_objects(row["company"])
                    target_index = self.inv_obj_cb.findData(target["id"])
                    if target_index < 0:
                        raise ValueError("Объект связанного Fast pris недоступен в отчёте. Проверьте выбранную фирму.")
                    self.inv_obj_cb.setCurrentIndex(target_index)
                    self.tabs.setCurrentWidget(self.tab_invoice)
                return
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Возврат не выполнен", str(error))
            return
        finally:
            conn.close()
        reply = QMessageBox.question(
            self, "Разблокировать смену?",
            f"{row['employee']}\n{row['date']} · {row['company']} / {row['object_name']}\n"
            f"{row['hours']:g} ч\n\nБудет открыта только эта смена. Остальные записи и сохранённые "
            "документы не изменятся. Прежний запрос удаления повторён не будет.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            response = requests.post(
                f"{CLOUD_URL}/api/admin/shifts/reopen", headers=sync_headers(),
                json={"sync_id": row["sync_id"], "version": row["sync_version"],
                      "operation_id": str(uuid.uuid4())}, timeout=8,
            )
            if response.status_code != 200:
                try:
                    data = response.json()
                except ValueError:
                    data = None
                detail = data.get("error") if isinstance(data, dict) else None
                raise ValueError(detail or f"Сервер не подтвердил возврат: HTTP {response.status_code}.")
            result = response.json()
            remote = result.get("shift") if isinstance(result, dict) else None
            if (not isinstance(remote, dict) or not result.get("ok") or remote.get("sync_id") != row["sync_id"]
                    or remote.get("invoiced") or remote.get("hours_confirmed") or remote.get("deleted")
                    or not isinstance(remote.get("version"), int) or remote["version"] < row["sync_version"]):
                raise ValueError("Сервер не подтвердил возврат выбранной смены. Обновите данные.")
            conn = get_db_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.cursor()
                current = cursor.execute("SELECT * FROM shifts WHERE id=?", (local_id,)).fetchone()
                if current is None:
                    raise ValueError("Локальная запись изменилась. Сервер ответил; обновите историю.")
                if cursor.execute(
                    "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? "
                    "AND (state IN ('pending','blocked') OR operation<>'delete')", (row["sync_id"],),
                ).fetchone():
                    raise ValueError("Появились локальные изменения. Сервер ответил; дождитесь сверки, прежнее удаление не повторяйте.")
                cursor.execute(
                    "DELETE FROM shift_sync_outbox WHERE sync_id=? AND operation='delete' AND state='conflict'",
                    (row["sync_id"],),
                )
                self.apply_remote_shift(cursor, remote)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        except requests.RequestException:
            QMessageBox.warning(
                self, "Нет подтверждения сервера",
                "Связь прервана. Локальный статус не изменён; возврат не поставлен в очередь. "
                "Обновите данные после восстановления связи, чтобы проверить состояние сервера.",
            )
            return
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Возврат не выполнен", str(error))
            return
        self.load_shifts_history()
        for index in range(self.table_shifts.rowCount()):
            if self.table_shifts.item(index, 0).text() == str(local_id):
                self.table_shifts.selectRow(index)
                break
        QMessageBox.information(
            self, "Смена разблокирована",
            "Сервер подтвердил разблокировку одной смены. Исторические цены сохранены. "
            "Для удаления понадобится новое явное действие.",
        )

    def edit_shift(self):
        selected = self.table_shifts.currentRow()
        if selected < 0:
            QMessageBox.warning(self, "Внимание", "Выберите смену для изменения!")
            return

        local_id = self.table_shifts.item(selected, 0).text()
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM shifts WHERE id = ?", (local_id,))
        shift = cursor.fetchone()
        deleting = shift is not None and cursor.execute(
            "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? AND operation='delete' "
            "AND state IN ('pending','blocked')", (shift["sync_id"],),
        ).fetchone() is not None
        has_ob_schema = ob_schema_ready(cursor)
        stored_ob_segments = (get_ob_segments(cursor, shift["sync_id"])
                              if shift and has_ob_schema and shift["entry_type"] == RECORD_TYPE_OB else [])
        cursor.execute("SELECT name, is_active FROM employees ORDER BY name")
        employees = cursor.fetchall()
        cursor.execute("SELECT name FROM companies ORDER BY name")
        companies = [row[0] for row in cursor.fetchall()]
        conn.close()
        if not shift:
            return
        if deleting:
            QMessageBox.warning(self, "Запись ожидает удаления", "Сначала дождитесь ответа сервера на запрос удаления.")
            return
        if shift["invoiced"] or shift_hours_confirmed(shift):
            QMessageBox.warning(self, "Запись защищена",
                                "Сначала выполните административное действие «Вернуть в работу» для этой записи.")
            return
        client_prices = row_prices(dict(shift))

        dialog = QDialog(self)
        dialog.setWindowTitle("Изменить смену")
        dialog.setMinimumWidth(650)
        form = QFormLayout(dialog)
        form.addRow(desktop_theme.SectionHeading("hours", dialog.windowTitle()))
        date_field = create_date_field(shift['date'])
        employee_field = QComboBox()
        employee_field.setEditable(True)
        for employee in employees:
            name = employee["name"]
            is_active = bool(employee["is_active"])
            display = name if is_active else f"{name} — Неактивен"
            employee_field.addItem(display, userData=name)
        if employee_field.findData(shift['employee']) < 0:
            employee_field.addItem(f"{shift['employee']} — Неактивен", userData=shift['employee'])
        employee_field.setCurrentIndex(employee_field.findData(shift['employee']))

        def selected_employee_name():
            current_index = employee_field.currentIndex()
            selected_name = employee_field.itemData(current_index) if current_index >= 0 else None
            if selected_name and employee_field.currentText() == employee_field.itemText(current_index):
                return str(selected_name).strip()
            return employee_field.currentText().strip()

        company_field = QComboBox()
        company_field.setEditable(True)
        company_field.addItems(companies)
        company_field.setCurrentText(shift['company'])
        record_type_field = QComboBox()
        for record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB, *ABSENCE_TYPES):
            record_type_field.addItem(record_type_label(record_type), record_type)
        current_type = shift['entry_type'] or RECORD_TYPE_REVIEW
        work_values = [
            float(shift['work_rate_cache'] or (shift['rate'] if current_type == RECORD_TYPE_WORK else 0.0)),
            float(shift['work_transport_cache'] or (shift['transport'] if current_type == RECORD_TYPE_WORK else 0.0)),
        ]
        previous_type = [current_type]
        type_index = record_type_field.findData(current_type)
        if type_index < 0:
            record_type_field.insertItem(0, record_type_label(RECORD_TYPE_REVIEW), RECORD_TYPE_REVIEW)
            type_index = 0
        record_type_field.setCurrentIndex(type_index)
        object_field = QComboBox()
        self.load_objects_for_company(
            shift['company'], object_field, current_type,
            archived_object_name=shift['object_name'],
        )
        object_index = object_field.findData(shift['object_name'])
        if object_index >= 0:
            object_field.setCurrentIndex(object_index)
        def reload_dialog_objects(*_):
            company = company_field.currentText()
            record_type = record_type_field.currentData()
            archived_name = shift['object_name'] if (
                company == shift['company'] and record_type == current_type
            ) else None
            self.load_objects_for_company(
                company, object_field, record_type, archived_object_name=archived_name
            )

        company_field.currentTextChanged.connect(reload_dialog_objects)
        record_type_field.currentIndexChanged.connect(reload_dialog_objects)
        hours_field = QDoubleSpinBox()
        hours_field.setRange(0.5, 24)
        hours_field.setSingleStep(0.5)
        hours_field.setDecimals(1)
        hours_field.setValue(shift['hours'])
        rate_field = QDoubleSpinBox()
        rate_field.setRange(-1, 100000)
        rate_field.setSpecialValueText("Не задана")
        rate_field.setDecimals(2)
        rate_field.setValue(client_prices["base"] if client_prices["base"] is not None else -1)
        client_ob_fields = {}
        for category, name in (
            ("weekday_early_evening", "edit_shift_client_ob1"),
            ("weekday_late_evening_night", "edit_shift_client_ob2"),
        ):
            field = QDoubleSpinBox()
            field.setObjectName(name)
            field.setRange(-1, 100000)
            field.setSpecialValueText("Не задана")
            field.setDecimals(2)
            value = client_prices["ob"].get(category)
            field.setValue(value if value is not None else -1)
            client_ob_fields[category] = field
        original_transport = float(shift["transport"] or 0)
        if original_transport in (0, 1):
            transport_field = QCheckBox("Учитывать поездку")
            transport_field.setChecked(bool(original_transport))
            def transport_amount():
                return float(transport_field.isChecked())
            def set_transport_amount(value):
                transport_field.setChecked(bool(value))
        else:
            transport_field = QDoubleSpinBox()
            transport_field.setRange(0, 10000)
            transport_field.setDecimals(2)
            transport_field.setValue(original_transport)
            transport_field.setToolTip("Прежнее числовое значение сохранено; новые поездки отмечаются галочкой.")
            transport_amount = transport_field.value
            set_transport_amount = transport_field.setValue
        transport_field.setObjectName("edit_shift_transport")
        hours_field.setObjectName("edit_shift_hours")
        rate_field.setObjectName("edit_shift_rate")
        transport_value = [transport_amount()]
        comment_field = QLineEdit(shift['comment'] or '')
        ob_start_field = create_half_hour_time_field((shift["start_time"] if has_ob_schema else None) or "07:00")
        ob_end_field = create_half_hour_time_field((shift["end_time"] if has_ob_schema else None) or "18:00")
        ob_preview_field = QLabel("")
        ob_preview_field.setWordWrap(True)

        def unchanged_ob_interval():
            return (current_type == RECORD_TYPE_OB and record_type_field.currentData() == RECORD_TYPE_OB
                    and date_field.text() == shift["date"]
                    and selected_employee_name() == shift["employee"]
                    and ob_start_field.currentText() == shift["start_time"]
                    and ob_end_field.currentText() == shift["end_time"]
                    and bool(stored_ob_segments))

        def update_type_values():
            new_type = record_type_field.currentData()
            if previous_type[0] in (RECORD_TYPE_WORK, RECORD_TYPE_OB) and new_type not in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
                work_values[0] = rate_field.value()
                work_values[1] = transport_amount()
                rate_field.setValue(-1)
            elif previous_type[0] not in (RECORD_TYPE_WORK, RECORD_TYPE_OB) and new_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
                rate_field.setValue(work_values[0])
            if new_type not in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
                if previous_type[0] in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
                    transport_value[0] = transport_amount()
                set_transport_amount(0.0)
            elif previous_type[0] not in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
                set_transport_amount(transport_value[0])
            previous_type[0] = new_type

        def refresh_dialog_ob_preview(*_):
            if record_type_field.currentData() != RECORD_TYPE_OB:
                ob_preview_field.setText("")
                return
            if unchanged_ob_interval():
                ob_preview_field.setText(
                    "<br>".join(
                        f"{segment['segment_date']} {segment['start_time']}–{segment['end_time']}: "
                        f"{segment['hours']:.2f} ч, сумма {segment['amount']:.2f} kr"
                        for segment in stored_ob_segments)
                    + "<br><small>Сохранённый расчёт ОВ. Без изменения даты, сотрудника и интервала не пересчитывается.</small>")
                return
            preview_conn = get_db_connection()
            try:
                base_rate = get_local_employee_ob_base_rate(
                    preview_conn.cursor(), selected_employee_name(), date_field.text()
                )
                if not payroll_history.rate_known(preview_conn.cursor(), selected_employee_name(), date_field.text(), base_rate):
                    raise ValueError("В профиле сотрудника не настроена базовая ставка. Попросите администратора обновить профиль.")
                result = calculate_payroll_ob(
                    date_field.text(), ob_start_field.currentText(),
                    ob_end_field.currentText(), base_rate,
                    selected_employee_name(), company_field.currentText().strip(),
                    object_field.currentData() or object_field.currentText().strip(),
                )
            except (TypeError, ValueError) as error:
                ob_preview_field.setText(f"Ошибка интервала: {error}")
                return
            finally:
                preview_conn.close()
            ob_preview_field.setText(
                "<br>".join(
                    f"{segment['segment_date']} {segment['start_time']}–{segment['end_time']}: "
                    f"{segment['hours']:.2f} ч, +{segment['premium_percent']:.0f}%, "
                    f"×{segment['multiplier']:.2f}, сумма {segment['amount']:.2f} kr"
                    for segment in result["segments"]
                ) + f"<br><b>Всего: {result['total_hours']:.2f} ч; {result['total_amount']:.2f} kr</b>"
                + "<br><small>Начальные тарифы требуют подтверждения по применяемому kollektivavtal.</small>"
            )

        def update_dialog_ob_visibility(*_):
            is_ob = record_type_field.currentData() == RECORD_TYPE_OB
            for widget in (hours_field,):
                widget.setVisible(not is_ob)
                label = form.labelForField(widget)
                if label:
                    label.setVisible(not is_ob)
            for widget in client_ob_fields.values():
                widget.setVisible(is_ob)
                label = form.labelForField(widget)
                if label:
                    label.setVisible(is_ob)
            for widget in (ob_start_field, ob_end_field, ob_preview_field):
                widget.setVisible(is_ob)
                label = form.labelForField(widget)
                if label:
                    label.setVisible(is_ob)
            refresh_dialog_ob_preview()

        record_type_field.currentIndexChanged.connect(update_type_values)
        record_type_field.currentIndexChanged.connect(update_dialog_ob_visibility)
        employee_field.currentTextChanged.connect(refresh_dialog_ob_preview)
        for ob_widget in (ob_start_field, ob_end_field):
            ob_widget.currentTextChanged.connect(refresh_dialog_ob_preview)
        date_field.dateChanged.connect(refresh_dialog_ob_preview)

        form.addRow("Дата:", date_field)
        form.addRow("Сотрудник:", employee_field)
        form.addRow("Фирма:", company_field)
        form.addRow("Тип записи:", record_type_field)
        form.addRow("Объект:", object_field)
        form.addRow("Часы:", hours_field)
        form.addRow("Клиентская ставка (база), SEK/ч:", rate_field)
        for category, label in (
            ("weekday_early_evening", "Клиентская доплата OB1, SEK/ч:"),
            ("weekday_late_evening_night", "Клиентская доплата OB2, SEK/ч:"),
        ):
            form.addRow(label, client_ob_fields[category])
        form.addRow("Транспорт:", transport_field)
        form.addRow("Комментарий:", comment_field)
        form.addRow("Время начала:", ob_start_field)
        form.addRow("Время окончания:", ob_end_field)
        form.addRow("Зарплатные OB-сегменты (не цены заказчику):", ob_preview_field)
        update_dialog_ob_visibility()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        record_type = record_type_field.currentData()
        object_name = object_field.currentData() or object_field.currentText().strip()
        ob_result = None
        check_conn = get_db_connection()
        check_cursor = check_conn.cursor()
        if record_type in SPECIAL_OBJECTS:
            special_row, error = resolve_special_object(
                check_cursor, company_field.currentText().strip(), record_type,
                object_name=object_name, include_inactive=True,
            )
            if error or not special_row:
                check_conn.close()
                QMessageBox.warning(self, "Справочник объекта", error or "Выберите существующую справочную запись для выбранного типа.")
                return
        elif record_type not in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
            check_conn.close()
            QMessageBox.warning(self, "Тип записи", "Необходимо выбрать известный тип записи.")
            return
        else:
            check_cursor.execute(
                "SELECT COALESCE(markning, '') AS markning, service_type FROM objects "
                "WHERE company = ? AND name = ? AND is_active = 1",
                (company_field.currentText().strip(), object_name),
            )
            object_row = check_cursor.fetchone()
            if object_row and (
                object_row["service_type"] is not None
                or legacy_service_type(object_name, object_row["markning"]) is not None
            ):
                check_conn.close()
                QMessageBox.warning(self, "Тип записи", "Служебные объекты нельзя сохранить как обычную работу.")
                return
        check_conn.close()

        preserve_ob = unchanged_ob_interval()
        if record_type == RECORD_TYPE_OB and not preserve_ob:
            schema_conn = get_db_connection()
            schema_ready = ob_schema_ready(schema_conn.cursor())
            rate_cursor = schema_conn.cursor()
            try:
                employee_base_rate = get_local_employee_ob_base_rate(
                    rate_cursor, selected_employee_name(), date_field.text()
                ) if schema_ready else None
                if employee_base_rate is not None and not payroll_history.rate_known(
                        rate_cursor, selected_employee_name(), date_field.text(), employee_base_rate):
                    raise ValueError("В профиле сотрудника не настроена базовая ставка. Попросите администратора обновить профиль.")
            except ValueError as error:
                schema_conn.close()
                QMessageBox.warning(self, "Профиль сотрудника", str(error))
                return
            schema_conn.close()
            if not schema_ready:
                QMessageBox.warning(self, "Требуется миграция", "Сначала выполните migrate_ob.py с резервной копией desktop-базы.")
                return
            try:
                ob_result = calculate_payroll_ob(
                    date_field.text(), ob_start_field.currentText(),
                    ob_end_field.currentText(), employee_base_rate,
                    selected_employee_name(), company_field.currentText().strip(), object_name,
                )
                payload_date = ob_result["start_date"]
            except (TypeError, ValueError) as error:
                QMessageBox.warning(self, "Некорректный интервал OB", str(error))
                return
        else:
            payload_date = date_field.text()

        payload = {
            "date": payload_date, "employee": selected_employee_name(),
            "company": company_field.currentText().strip(), "object_name": object_name,
            "hours": shift["hours"] if preserve_ob else ob_result["total_hours"] if ob_result else hours_field.value(),
            "rate": max(0.0, rate_field.value()) if record_type == RECORD_TYPE_WORK else 0.0,
            "transport": transport_amount() if record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB) else 0.0,
            "comment": comment_field.text().strip(),
            "invoiced": shift['invoiced'] or 0, "record_type": record_type
        }
        identity_changed = any(payload[key] != shift[key] for key in ("date", "company", "object_name"))
        if identity_changed:
            payload["rate"] = 0.0
        if ob_result:
            payload.update({
                "start_time": ob_result["start_time"], "end_time": ob_result["end_time"],
            })
        elif preserve_ob:
            payload.update(start_time=shift["start_time"], end_time=shift["end_time"])
        if not payload['employee'] or not payload['company'] or not payload['object_name']:
            QMessageBox.warning(self, "Ошибка", "Заполните сотрудника, фирму и объект.")
            return

        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            current = cursor.execute("SELECT * FROM shifts WHERE id=?", (local_id,)).fetchone()
            if current is None or dict(current) != dict(shift):
                raise ValueError("Запись изменилась. Обновите историю перед редактированием.")
            if current["invoiced"] or shift_hours_confirmed(current):
                raise ValueError("Сначала выполните административное действие «Вернуть в работу» для этой записи.")
            if cursor.execute(
                "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? AND operation='delete' "
                "AND state IN ('pending','blocked')", (current["sync_id"],),
            ).fetchone():
                raise ValueError("Сначала дождитесь ответа сервера на запрос удаления записи.")
            sync_id = shift['sync_id'] or str(uuid.uuid4())
            if record_type != shift['entry_type']:
                cursor.execute("UPDATE shift_sync_outbox SET state = 'blocked' WHERE sync_id = ? AND state = 'pending'", (sync_id,))
                if record_type == RECORD_TYPE_WORK:
                    cursor.execute("DELETE FROM shift_sync_outbox WHERE sync_id = ? AND state = 'blocked'", (sync_id,))
            if ob_schema_ready(cursor):
                cursor.execute('''
                    UPDATE shifts SET date = ?, employee = ?, company = ?, object_name = ?, hours = ?,
                        rate = ?, transport = ?, comment = ?, sync_id = ?, entry_type = ?,
                        work_rate_cache = ?, work_transport_cache = ?, start_time = ?, end_time = ?, ob_base_rate = ?
                    WHERE id = ?
                ''', (
                    payload['date'], payload['employee'], payload['company'], payload['object_name'],
                    payload['hours'], payload['rate'], payload['transport'], payload['comment'], sync_id, record_type,
                    payload["rate"] if record_type == RECORD_TYPE_WORK else max(0.0, work_values[0]),
                    transport_amount() if record_type == RECORD_TYPE_WORK else work_values[1],
                    shift["start_time"] if preserve_ob else ob_result["start_time"] if ob_result else None,
                    shift["end_time"] if preserve_ob else ob_result["end_time"] if ob_result else None,
                    shift["ob_base_rate"] if preserve_ob else ob_result["segments"][0]["base_rate"] if ob_result else None,
                    local_id
                ))
            else:
                cursor.execute('''
                    UPDATE shifts SET date = ?, employee = ?, company = ?, object_name = ?, hours = ?,
                        rate = ?, transport = ?, comment = ?, sync_id = ?, entry_type = ?,
                        work_rate_cache = ?, work_transport_cache = ?
                    WHERE id = ?
                ''', (
                    payload['date'], payload['employee'], payload['company'], payload['object_name'],
                    payload['hours'], payload['rate'], payload['transport'], payload['comment'], sync_id, record_type,
                    payload["rate"] if record_type == RECORD_TYPE_WORK else max(0.0, work_values[0]),
                    transport_amount() if record_type == RECORD_TYPE_WORK else work_values[1],
                    local_id
                ))
            if ob_result:
                replace_ob_segments(cursor, sync_id, ob_result["segments"])
            elif not preserve_ob and ob_schema_ready(cursor) and shift['entry_type'] == RECORD_TYPE_OB:
                cursor.execute("DELETE FROM ob_segments WHERE shift_id = ?", (sync_id,))
            facts = customer_intervals.time_facts(
                shift["time_facts"] if record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB) else None,
                payload["date"], payload["hours"])
            customer_intervals.store_time(cursor, "shifts", sync_id, facts, previous_row=shift)
            payload["time_facts"] = facts
            base_price = rate_field.value() if rate_field.value() >= 0 else None
            ob_prices = dict(client_prices["ob"])
            if record_type == RECORD_TYPE_OB:
                ob_prices.update({
                    category: field.value() if field.value() >= 0 else None
                    for category, field in client_ob_fields.items()
                })
            prices_changed = base_price != client_prices["base"] or ob_prices != {
                **client_prices["ob"],
                **({category: client_prices["ob"].get(category) for category in client_ob_fields}
                   if record_type == RECORD_TYPE_OB else {}),
            }
            if identity_changed or record_type not in (RECORD_TYPE_WORK, RECORD_TYPE_OB):
                store_pricing(cursor, "shifts", sync_id, None)
            elif prices_changed:
                quote = json.loads(shift["customer_pricing"]) if shift["customer_pricing"] else {
                    "version": 1, "company": payload["company"], "object_name": payload["object_name"],
                    "date_from": payload["date"], "date_to": payload["date"], "travel": None,
                }
                # Editing one record must not extend its individual prices to other dates.
                quote.update(
                    base=base_price, ob=ob_prices, date_from=payload["date"], date_to=payload["date"],
                    source="Ручное изменение клиентской цены записи",
                    confirmed=True, confirmed_at=datetime.now(timezone.utc).isoformat(),
                )
                quote.pop("interval_calculation", None)
                quote.pop("supplement_allocation", None)
                if facts is not None or payload["hours"] != shift["hours"]:
                    quote.pop("schedule_application", None)
                store_pricing(cursor, "shifts", sync_id, quote)
            elif shift["customer_pricing"]:
                quote = json.loads(shift["customer_pricing"])
                if quote.get("supplement_allocation"):
                    import customer_supplements
                    current = dict(cursor.execute("SELECT * FROM shifts WHERE sync_id=?", (sync_id,)).fetchone())
                    if quote["supplement_allocation"]["row_signature"] != customer_supplements.signature(current):
                        quote.pop("supplement_allocation")
                        store_pricing(cursor, "shifts", sync_id, quote)
                if quote.get("schedule_application") and (
                    facts is not None or payload["hours"] != shift["hours"]
                    or record_type != shift["entry_type"]
                ):
                    quote.pop("schedule_application")
                    quote.pop("interval_calculation", None)
                    store_pricing(cursor, "shifts", sync_id, quote)
            payload["customer_pricing"] = cursor.execute(
                "SELECT customer_pricing FROM shifts WHERE sync_id=?", (sync_id,)
            ).fetchone()[0]
            enqueue_shift_operation(cursor, sync_id, 'upsert', shift['sync_version'], payload)
            conn.commit()
        except (ValueError, sqlite3.Error) as error:
            conn.rollback()
            QMessageBox.warning(self, "Изменение не сохранено", str(error))
            return
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        self.load_shifts_history()
        if record_type in (RECORD_TYPE_WORK, RECORD_TYPE_OB, RECORD_TYPE_HOLIDAY):
            self.background_sync_with_cloud()
            QMessageBox.information(self, "Изменение сохранено", "Запись сохранена.")
        elif record_type in (RECORD_TYPE_VACATION, RECORD_TYPE_UNPAID_LEAVE):
            self.background_sync_with_cloud()
            QMessageBox.information(self, "Изменение сохранено", "Запись сохранена и поставлена в очередь синхронизации.")
        else:
            self.record_type_status_lbl.setText("Изменение сохранено локально. Сервер не поддерживает типы АТФ/больничного; ранее отправленная версия работы на сервере автоматически не изменена.")
            QMessageBox.information(self, "Сохранено локально", "Запись изменена локально. Для согласования её типа на сервере потребуется отдельное обновление серверного кода.")

    def delete_shift(self, index=None):
        selected = self.table_shifts.currentRow()
        if selected < 0:
            QMessageBox.warning(self, "Внимание", "Выберите смену для удаления!")
            return

        shift_id = self.table_shifts.item(selected, 0).text()
        conn = get_db_connection()
        try:
            shift = conn.execute("SELECT * FROM shifts WHERE id=?", (shift_id,)).fetchone()
        finally:
            conn.close()
        if shift is None:
            QMessageBox.warning(self, "Запись изменилась", "Обновите историю перед удалением.")
            return
        if shift["invoiced"] or shift_hours_confirmed(shift):
            QMessageBox.warning(self, "Запись защищена",
                                "Сначала выполните административное действие «Вернуть в работу» для этой записи.")
            return
        reply = QMessageBox.question(self, "Подтверждение", "Удалить смену?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return

        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM shifts WHERE id = ?", (shift_id,))
            current = cursor.fetchone()
            if current is None or dict(current) != dict(shift):
                raise ValueError("Запись изменилась. Обновите историю перед удалением.")
            if current["invoiced"] or shift_hours_confirmed(current):
                raise ValueError("Сначала выполните административное действие «Вернуть в работу» для этой записи.")
            if cursor.execute(
                "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? AND operation='delete' "
                "AND state IN ('pending','blocked')", (current["sync_id"],),
            ).fetchone():
                raise ValueError("Удаление уже ожидает ответа сервера; запись пока сохранена.")
            if shift:
                sync_id = shift['sync_id'] or str(uuid.uuid4())
                cursor.execute("UPDATE shifts SET sync_id=? WHERE id=?", (sync_id, shift_id))
                if not shift["sync_version"] and not cursor.execute(
                    "SELECT 1 FROM shift_sync_outbox WHERE sync_id=? AND operation='upsert' "
                    "AND state IN ('pending','blocked')", (sync_id,),
                ).fetchone():
                    enqueue_shift_operation(cursor, sync_id, 'upsert', 0, shift_payload(shift), state="pending")
                enqueue_shift_operation(cursor, sync_id, 'delete', shift['sync_version'], shift_payload(shift), state="pending")
            conn.commit()
        except ValueError as error:
            conn.rollback()
            QMessageBox.warning(self, "Удаление не выполнено", str(error))
            return
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        self.load_shifts_history()
        QMessageBox.information(
            self, "Ожидает подтверждения сервера",
            "Запрос удаления сохранён в очереди. Запись пока остаётся в базе и таблице. "
            "Удаление завершится только после подтверждения сервера; при отсутствии связи запрос будет повторён.",
        )
        self.background_sync_with_cloud()

if __name__ == "__main__":
    try:
        if getattr(sys, "frozen", False):
            logging.basicConfig(filename=str(desktop_auth.app_data_dir() / "smartreport.log"), level=logging.INFO,
                                format="%(asctime)s [%(levelname)s] %(message)s", encoding="utf-8", force=True)
        if "--logout" in sys.argv:
            desktop_auth.logout(CLOUD_URL)
            sys.exit(0)
        if "--backup" in sys.argv:
            import server_backup
            token = desktop_auth.load_saved_token()
            folder = sys.argv[sys.argv.index("--backup") + 1]
            from sync_dataset import file_dataset
            target, manifest = server_backup.pull_backup(
                desktop_auth.server_url(), token, folder, expected_dataset=file_dataset(DB_FILE),
            )
            complete = manifest["status"] == "complete"
            caption = "Копия проверена" if complete else "Копия НЕ завершена"
            print(f"{caption}: {target}; файлов: {len(manifest['files'])}; проблем: {len(manifest['problems'])}")
            sys.exit(0 if complete else 1)
        if "--diagnostic" in sys.argv:
            import argparse
            import desktop_diagnostics
            parser = argparse.ArgumentParser()
            parser.add_argument("--diagnostic", required=True)
            parser.add_argument("--case", default="case")
            parser.add_argument("--work", required=True)
            parser.add_argument("--out", required=True)
            options = parser.parse_args()
            try:
                desktop_diagnostics.run(sys.modules[__name__], options.diagnostic, options.work, options.case, options.out)
            except BaseException as error:
                Path(options.out).write_text(json.dumps({"error": f"{type(error).__name__}: {error}"}, ensure_ascii=False), encoding="utf-8")
                sys.exit(1)
            sys.exit(0)
        app = QApplication(sys.argv)
        input_safety.install_wheel_guard(app)
        desktop_theme.ensure_theme(DARK_THEME_QSS)
        resource_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        icon_path = resource_dir / "assets" / "bygger-mark.png"
        if not icon_path.is_file():
            raise FileNotFoundError(f"Application logo is missing: {icon_path}")
        app.setWindowIcon(QIcon(str(icon_path)))
        from desktop_login import ensure_login
        if not ensure_login():
            sys.exit(0)
        CLOUD_URL = desktop_auth.server_url()
        if desktop_auth.current_user().get("role") == "accountant":
            from employee_cards_ui import AccountantDirectory
            directory = AccountantDirectory()
            directory.setWindowIcon(app.windowIcon())
            directory.show()
            sys.exit(app.exec())
        if desktop_auth.current_user().get("role") == "admin" and not ISOLATED_CANDIDATE and not ASSISTANT_CANDIDATE:
            from profile_sync import bind_new_profile
            bind_new_profile(DB_FILE, CLOUD_URL, sync_headers())
        window = SmartReportApp()
        window.setWindowIcon(app.windowIcon())
        window.show()
        if ASSISTANT_CANDIDATE:
            QTimer.singleShot(0, window.open_assistant)
        sys.exit(app.exec())
    except SystemExit:
        raise
    except Exception as e:
        logging.exception("Критическая ошибка запуска")
        try:
            traceback.print_exc()
        except Exception:
            pass
        if getattr(sys, "frozen", False):
            QMessageBox.critical(None, "SmartReport", f"Программа не запустилась: {e}")
        else:
            input("\nНажмите Enter...")
