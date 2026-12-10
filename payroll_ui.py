"""Desktop payroll views and employee-level hour allocation decisions."""
import json
import logging
from io import BytesIO
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import uuid
from xml.sax.saxutils import escape

from PyQt6.QtCore import QDate, QEventLoop, QIODevice, QSaveFile, Qt, QThreadPool, QTime
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QTimeEdit, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout,
    QAbstractItemView, QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton,
    QProgressDialog, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout,
)
from reportlab.lib import colors
from report_brand import report_heading
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.platypus.doctemplate import LayoutError

import payroll_history as history
import payroll_management as management
import payroll_auto as automatic
import payroll_carry as carry
import payroll_timesheet
import desktop_theme
from date_widgets import CalendarDateEdit
from service_categories import ABSENCE_TYPES, UNPAID_LEAVE, UNPAID_LEAVE_NAME

logger = logging.getLogger(__name__)

HISTORY_HEADERS = [
    "Anställd", "Arbete\ntim", "ATF\ntim", "Sjukfrånvaro\ntim", "Timlön\n(SEK)",
    "OB timmar /\nspecifikation", "Сверх нормы, ч", "Grundlön + OB\n(SEK)", "Semesterersättning\n(SEK)",
    "ATF/KLS\n(SEK)", "Sjuklön\n(SEK)", "Skatt\n(SEK)", "Nettolön\n(SEK)",
    "Arbetsgivaravgifter\n(SEK)", "Total kostnad\n(SEK)", "Semestertimmar\ntim", "Röda dagar\ntim",
    "Obetald ledighet\ntim",
]
MANAGEMENT_HEADERS = [
    "ФИО", "Ставка,\nSEK/ч", "К оплате,\nч", "Обычные,\nч",
    "OB1 +20%, ч\nПн–Пт\n05:00–06:00", "OB2 +40%, ч\nПн–Пт\n18:00–22:00",
    "OB3 ночь +70%, ч\nПн–Пт\n22:00–05:00", "OB3 Helg +70%, ч\nСб, Вс и праздники\n00:00–24:00",
    "OB\nне определён,\nч", "Зарплата,\nSEK",
    "Сверх нормы,\nч",
    "Övertid A +30%, ч\nПн–Пт\n06:00–17:00",
    "Övertid B +50%, ч\nПн–Пт 05:00–06:00\nи 17:00–19:00",
    "Övertid C +70%, ч\nПн–Пт\n19:00–22:00",
    "Övertid D +100%, ч\nПн–Пт 22:00–05:00\nСб, Вс и праздники\n00:00–24:00",
    "ATF,\nч", "Болезнь,\nч", "Отпуск,\nч", "Праздн.,\nч",
    "За свой счёт,\nч",
]

ABSENCE_KEYS = ABSENCE_TYPES
ABSENCE_START = 15
MANAGEMENT_STRETCH_COLUMNS = (0, 4, 5, 6, 7, 11, 12, 13, 14)


def schedule_labels(settings, employee, start, end):
    changes = {start} | {e["effective_from"] for e in settings["schedules"]
                         if e["employee"] in (None, employee) and start < e["effective_from"] <= end}
    labels = []
    for day in sorted(changes):
        schedule = automatic.schedule_for(settings, employee, day)
        days = schedule["days"]
        weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        days_text = (weekdays[days[0]] + "–" + weekdays[days[-1]]
                     if len(days) > 1 and days == list(range(days[0], days[-1]+1))
                     else ", ".join(weekdays[i] for i in days))
        labels.append(f"{days_text} {schedule['start']}–{schedule['end']}")
    return list(dict.fromkeys(labels))


def ordinary_header(items):
    labels = {s for r in items for s in r.get("schedules", [])}
    if len(labels) == 1:
        return "Обычные, ч\nГрафик\n" + next(iter(labels)).replace(" ", "\n", 1)
    return "Обычные, ч\nПо графику"


def schedule_notes(items):
    groups = {}
    for report in items:
        for label in report.get("schedules", []):
            groups.setdefault(label, []).append(report["employee"])
    return ["График: " + label + (" · " + ", ".join(names) if len(groups) > 1 else "")
            for label, names in groups.items()]


def decision_path(app):
    return app.desktop_auth.app_data_dir() / "payroll-hour-decisions.sqlite3"


def bonus_payment(window, app, record, payment=None):
    title = "Выплата бонуса"
    try:
        if payment:
            question = (f"{record['employee']} · {payment['date']} · {payment['cents']/100:,.2f} SEK\n"
                        "Вернуть эту сумму в остаток долга?")
            if QMessageBox.question(window, "Отменить отметку о выплате", question,
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            carry.record_payment(decision_path(app), record, undo_id=payment["id"])
        else:
            remaining = carry.bonus_remaining(record)/100
            dialog = QDialog(window)
            dialog.setWindowTitle(title)
            form = QFormLayout(dialog)
            form.addRow(QLabel(f"{record['employee']} · {record['start']} — {record['end']}"))
            form.addRow("Остаток бонуса", QLabel(f"{remaining:,.2f} SEK"))
            day = CalendarDateEdit(QDate.currentDate())
            day.setMaximumDate(QDate.currentDate())
            day.setDisplayFormat("yyyy-MM-dd")
            form.addRow("Дата фактической выплаты", day)
            value = QDoubleSpinBox()
            value.setDecimals(2)
            value.setRange(0.01, remaining)
            value.setValue(remaining)
            value.setSuffix(" SEK")
            form.addRow("Выплачено", value)
            ok, cancel = QPushButton("Записать выплату"), QPushButton("Отмена")
            ok.clicked.connect(dialog.accept)
            cancel.clicked.connect(dialog.reject)
            form.addRow(ok, cancel)
            if not dialog.exec():
                return
            carry.record_payment(decision_path(app), record, cents=round(value.value()*100),
                                 paid_on=day.date().toString("yyyy-MM-dd"))
    except (OSError, sqlite3.Error, ValueError) as error:
        QMessageBox.warning(window, title, str(error))
    window.load_balance_table()


def prepared_reports(cursor, start, end, app, *, include_employees=(), settings=None):
    settings = settings if settings is not None else read_auto_settings(app)
    norms = read_norms(app)
    records = [d for d in carry.load(decision_path(app)) if
               (d["start"] <= end and d["end"] >= start) or start <= (d["target"] or "") <= end]

    def period(left, right, include=()):
        items = management.reports(cursor, left, right, app.swedish_public_holidays, app.swedish_workday_norm,
                                   settings, include_employees=include)
        for r in items:
            key = norm_key(r["employee"], left, right)
            if key in norms:
                r.update(norm=norms[key], norm_override=True, above_norm=max(0, r["worked"]-norms[key]))
        return {r["employee"]: r for r in items}

    current = period(start, end, set(include_employees).union(d["employee"] for d in records))
    for r in current.values():
        r.update(schedules=schedule_labels(settings, r["employee"], start, end),
                 decision=None, incoming=[], decision_warnings=[], overlapping_decision=False)
    sources = {(start, end): current}
    for d in records:
        dates = d["start"], d["end"]
        r = current[d["employee"]]
        if dates == (start, end):
            r["decision"] = d
        elif d["start"] <= end and d["end"] >= start:
            r["overlapping_decision"] = True
            r["decision_warnings"].append(f"Откройте исходный период решения {dates[0]} — {dates[1]}.")
            continue
        if dates not in sources:
            sources[dates] = period(*dates)
        original = sources[dates].get(d["employee"])
        if not original or carry.basis(original) != d["basis"]:
            r["decision_warnings"].append(f"Часы или норма изменились. Проверьте решение за {dates[0]} — {dates[1]}.")
        elif dates != (start, end):
            r["incoming"].append(d)
    return list(current.values())


def decision_lines(r):
    if r.get("decision_warnings"):
        return r["decision_warnings"]
    record = r.get("decision")
    incoming = r.get("incoming", [])
    if not record and not incoming:
        return []
    moved = record["moved"] if record else {}
    def detail(amounts):
        return ", ".join(f"{automatic.LABELS[k]} {v:g} ч" for k, v in amounts.items())
    lines = []
    if record:
        lines.append(f"Из {r['above_norm']:g} ч сверх нормы в текущем расчёте {r['above_norm']-sum(moved.values()):g} ч.")
    if record and "bonus" in record:
        lines.append(f"В Баланс как бонус: {detail(moved)}. Сумма бонуса {record['bonus']['cents']/100:,.2f} SEK.")
    elif moved:
        lines.append(f"Перенос на {record['target']}: {detail(moved)}.")
    for d in incoming:
        lines.append(f"Из периода {d['start']} — {d['end']} на {d['target']}: {detail(d['moved'])}.")
    prepared = payable_report(r)
    payable = {**prepared["categories"], **prepared["overtime"]}
    lines.append(f"К подготовке за период: {sum(payable.values()):g} ч.")
    lines.append(detail({k: v for k, v in payable.items() if v}))
    return lines


def payable_report(r):
    """Project validated decisions onto the payroll view without changing the shift report."""
    if r.get("decision_warnings"):
        return dict(r, payable_unresolved=True, total=None)
    moved = (r.get("decision") or {}).get("moved", {})
    incoming = r.get("incoming", [])
    if not moved and not incoming:
        return r
    amounts = {**r["categories"], **r["overtime"]}
    delta_pay = Decimal(0)
    for key in carry.KINDS:
        delta = sum(carry.hours(d["moved"].get(key, 0)) for d in incoming) - carry.hours(moved.get(key, 0))
        amounts[key] = float(carry.hours(amounts[key]) + delta)
        delta_pay += delta * (1 + Decimal(str(automatic.PREMIUM[key])))
    payable = round(sum(amounts.values()), 6)
    total = None
    if payable == 0:
        total = 0.0
    elif r["rate"] is not None and r["total"] is not None:
        total = history.money(Decimal(str(r["total"])) + delta_pay * Decimal(str(r["rate"])))
    return dict(r, payable_hours=payable, total=total,
                categories={k: amounts[k] for k in management.CATEGORIES},
                overtime={k: amounts[k] for k in automatic.OVERTIME})


def auto_settings_path(app):
    return app.desktop_auth.app_data_dir() / "payroll-auto-schedules.json"


def read_auto_settings(app):
    path = auto_settings_path(app)
    return automatic.validate_settings(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else dict(version=1, schedules=[])


def edit_auto_schedule(window, app):
    try:
        settings = read_auto_settings(app)
        items = selected_reports(window, app)
        dialog = QDialog(window)
        dialog.setObjectName("payrollAutoScheduleDialog")
        dialog.setWindowTitle("График для автоматического расчёта зарплаты")
        layout = QVBoxLayout(dialog)
        layout.addWidget(desktop_theme.SectionHeading("salary", dialog.windowTitle()))
        note = QLabel("Обычный график по умолчанию: Пн–Пт 07:00–16:00, перерыв 12:00–13:00. "
                      "По выходным и праздникам — OB. Privat — обычные часы без доплат. "
                      "График используется только для предварительного расчёта в этой программе.")
        note.setWordWrap(True)
        layout.addWidget(note)
        form = QFormLayout()
        layout.addLayout(form)
        employee = QComboBox()
        employee.setObjectName("payrollAutoEmployee")
        employee.addItem("Общий график", None)
        for name in sorted({r["employee"] for r in items}):
            employee.addItem(name, name)
        effective = CalendarDateEdit(QDate.fromString(window.sal_date_from.text(), "yyyy-MM-dd"))
        effective.setDisplayFormat("yyyy-MM-dd")
        form.addRow("Для кого", employee)
        form.addRow("Действует с даты", effective)
        controls = {}
        for key, label in (("start", "Начало"), ("end", "Окончание"),
                           ("break_start", "Перерыв с"), ("break_end", "Перерыв до")):
            control = QTimeEdit()
            control.setDisplayFormat("HH:mm")
            control.setObjectName("payrollAuto_"+key)
            form.addRow(label, control)
            controls[key] = control
        break_enabled = QCheckBox("Неоплачиваемый перерыв")
        form.addRow(break_enabled)
        day_controls = []
        day_row = QHBoxLayout()
        for label in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"):
            check = QCheckBox(label)
            day_controls.append(check)
            day_row.addWidget(check)
        layout.addLayout(day_row)
        def load():
            schedule = automatic.schedule_for(settings, employee.currentData(), effective.date().toString("yyyy-MM-dd"))
            for key in ("start", "end"):
                controls[key].setTime(QTime.fromString(schedule[key], "HH:mm"))
            gap = schedule["breaks"][0] if schedule["breaks"] else dict(start="12:00", end="13:00")
            controls["break_start"].setTime(QTime.fromString(gap["start"], "HH:mm"))
            controls["break_end"].setTime(QTime.fromString(gap["end"], "HH:mm"))
            break_enabled.setChecked(bool(schedule["breaks"]))
            for index, check in enumerate(day_controls):
                check.setChecked(index in schedule["days"])
        employee.currentIndexChanged.connect(load)
        effective.dateChanged.connect(load)
        load()
        actions = QHBoxLayout()
        layout.addLayout(actions)
        def save():
            try:
                day = effective.date().toString("yyyy-MM-dd")
                schedule = automatic.validate_schedule(dict(
                    days=[i for i, check in enumerate(day_controls) if check.isChecked()],
                    start=controls["start"].time().toString("HH:mm"),
                    end=controls["end"].time().toString("HH:mm"),
                    breaks=[dict(start=controls["break_start"].time().toString("HH:mm"),
                                 end=controls["break_end"].time().toString("HH:mm"))] if break_enabled.isChecked() else []))
                from profile_sync import LOCK
                with LOCK:
                    # Re-read at save time so another local edit is not discarded.
                    current = read_auto_settings(app)
                    current["schedules"] = [e for e in current["schedules"]
                        if (e["employee"], e["effective_from"]) != (employee.currentData(), day)]
                    current["schedules"].append(dict(employee=employee.currentData(), effective_from=day, schedule=schedule))
                    data = json.dumps(automatic.validate_settings(current), ensure_ascii=False, indent=2).encode("utf-8")
                    output = QSaveFile(str(auto_settings_path(app)))
                    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
                        raise OSError(output.errorString())
                    if output.write(data) != len(data):
                        output.cancelWriting()
                        raise OSError(output.errorString())
                    if not output.commit():
                        raise OSError(output.errorString())
                dialog.accept()
                window.load_salary_table_template()
            except (OSError, ValueError, TypeError, KeyError) as error:
                QMessageBox.critical(dialog, "График", str(error))
        for label, action in (("Сохранить график", save), ("Отмена", dialog.reject)):
            button = QPushButton(label)
            button.clicked.connect(lambda checked=False, action=action: action())
            actions.addWidget(button)
        dialog.exec()
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        QMessageBox.critical(window, "График", str(error))


def show_auto_details(window, app):
    try:
        items = selected_reports(window, app)
        dialog = QDialog(window)
        dialog.setWindowTitle("Как распределились часы — OB и Övertid")
        dialog.resize(1150, 700)
        layout = QVBoxLayout(dialog)
        layout.addWidget(desktop_theme.SectionHeading("salary", dialog.windowTitle()))
        table = QTableWidget(0, 8)
        table.setHorizontalHeaderLabels(["Сотрудник", "Дата", "Объект", "Интервал", "Категория", "Часы", "Доплата, SEK", "Основание"])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        for report in items:
            for line in report["lines"]:
                for segment in line["segments"]:
                    category = segment["category"]
                    premium = (segment["hours"]*report["rate"]*automatic.PREMIUM.get(category, 0)
                               if report["rate"] is not None and category != "unknown" else None)
                    values = [report["employee"], segment["date"], line["company"]+" · "+line["object_name"],
                              f"{segment.get('start_time') or '—'}–{segment.get('end_time') or '—'}",
                              automatic.LABELS.get(category, category), f"{segment['hours']:g}",
                              summary_money(premium), line.get("explanation", "")+"\n"+"\n".join(line["warnings"])]
                    row = table.rowCount()
                    table.insertRow(row)
                    for column, value in enumerate(values):
                        cell = QTableWidgetItem(value)
                        cell.setToolTip(value)
                        table.setItem(row, column, cell)
        table.resizeColumnsToContents()
        table.setColumnWidth(2, 230)
        table.setColumnWidth(7, 350)
        table.resizeRowsToContents()
        layout.addWidget(table)
        close = QPushButton("Закрыть")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        QMessageBox.critical(window, "Разбор часов", str(error))


def employee_filter(window, items):
    control = getattr(window, "sal_employee_filter", None)
    employee = control.currentData() if control is not None else None
    return [item for item in items if employee is None or item["employee"] == employee]


def refresh_employees(window, cursor):
    control = getattr(window, "sal_employee_filter", None)
    if control is None:
        return
    selected = control.currentData()
    names = {r[0] for r in cursor.execute("SELECT name FROM employees UNION SELECT employee FROM shifts")}
    _, _, periods = history.state(history.events(cursor))
    names.update(name for name, _, _ in periods)
    if selected is not None:
        names.add(selected)
    control.blockSignals(True)
    try:
        control.clear()
        control.addItem("Все сотрудники", None)
        for name in sorted(names):
            control.addItem(name, name)
        control.setCurrentIndex(max(0, control.findData(selected)))
    finally:
        control.blockSignals(False)


def summary_values(report):
    rate = ("" if "lines" not in report else
            "Не задана" if report["rate"] is None else f"{report['rate']:,.2f}")
    values = [report["employee"], rate, f"{report.get('payable_hours', report['worked']):g}",
            *[f"{report['categories'][key]:g}" for key in management.CATEGORIES],
            summary_money(report["total"]),
            f"{report['above_norm']:g}",
            *[f"{report.get('overtime', {}).get(key, 0):g}" for key in automatic.OVERTIME],
            *[f"{report['absence'].get(key, 0):g}" for key in ABSENCE_KEYS]]
    if report.get("payable_unresolved"):
        for column in (*range(2, 10), *range(11, 15)):
            values[column] = "—"
    return values


def summary_money(value):
    return "Не определено" if value is None else f"{value:,.2f}"


def summary_total(items):
    return dict(employee="ИТОГО", worked=sum(r["worked"] for r in items),
                payable_hours=sum(r.get("payable_hours", r["worked"]) for r in items),
                payable_unresolved=any(r.get("payable_unresolved") for r in items),
                above_norm=sum(r["above_norm"] for r in items),
                categories={k: sum(r["categories"][k] for r in items) for k in management.CATEGORIES},
                overtime={k: sum(r.get("overtime", {}).get(k, 0) for r in items) for k in automatic.OVERTIME},
                total=None if any(r["total"] is None for r in items) else history.money(sum(r["total"] for r in items)),
                absence={k: sum(r["absence"].get(k, 0) for r in items) for k in ABSENCE_KEYS})


def estimate_note(report):
    hours = report["categories"]["unknown"]
    if not hours:
        return ""
    if report["rate"] is None:
        return f"{hours:g} ч — OB не определён; базовая ставка не задана, часы без суммы"
    return f"{hours:g} ч — OB не определён, учтена только базовая оплата"


def norm_description(value):
    hours = value["standard_norm"]
    return f"Норма периода: {hours:g} ч — {hours/8:g} рабочих дней × 8 ч"


def norm_path(app):
    return app.desktop_auth.app_data_dir() / "payroll-management-norms.json"


def norm_key(employee, start, end):
    return json.dumps([employee, start, end], ensure_ascii=False)


def read_norms(app):
    path = norm_path(app)
    if not path.exists():
        return {}
    values = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(values, dict):
        raise ValueError("Неверный формат индивидуальных норм управленческого отчёта.")
    return {key: history.number(value) for key, value in values.items()}


def edit_norm(window, app):
    try:
        items = selected_reports(window, app)
        if not items:
            QMessageBox.information(window, "Норма периода", "Нет сотрудников с записями за выбранный период.")
            return
        dialog = QDialog(window)
        dialog.setObjectName("payrollNormDialog")
        dialog.setWindowTitle("Индивидуальная норма — только управленческий отчёт")
        layout = QVBoxLayout(dialog)
        layout.addWidget(desktop_theme.SectionHeading("salary", dialog.windowTitle()))
        note = QLabel(norm_description(items[0]) + "\nНорма сохраняется локально для сотрудника и точных дат "
                      "выбранного периода. Другие периоды не меняются. Доплаты и операции «Баланса» не создаются.")
        note.setWordWrap(True)
        layout.addWidget(note)
        employee = QComboBox()
        employee.setObjectName("payrollNormEmployee")
        for report in items:
            employee.addItem(report["employee"])
        value = QDoubleSpinBox()
        value.setObjectName("payrollNormHours")
        value.setRange(0, 100000)
        value.setDecimals(2)
        value.setSuffix(" ч")
        def load_value():
            value.setValue(items[employee.currentIndex()]["norm"])
        employee.currentIndexChanged.connect(load_value)
        load_value()
        layout.addWidget(employee)
        layout.addWidget(value)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        def save(reset=False):
            try:
                from profile_sync import LOCK
                with LOCK:
                    report = items[employee.currentIndex()]
                    values = read_norms(app)
                    key = norm_key(report["employee"], report["date_from"], report["date_to"])
                    if reset:
                        values.pop(key, None)
                    else:
                        values[key] = history.number(value.value())
                    output = QSaveFile(str(norm_path(app)))
                    content = json.dumps(values, ensure_ascii=False, indent=2).encode("utf-8")
                    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
                        raise OSError(output.errorString())
                    if output.write(content) != len(content):
                        output.cancelWriting()
                        raise OSError(output.errorString())
                    if not output.commit():
                        raise OSError(output.errorString())
                dialog.accept()
                window.load_salary_table_template()
            except (OSError, ValueError, TypeError) as error:
                logger.exception("Saving management payroll norm failed")
                QMessageBox.critical(dialog, "Норма периода", f"Не удалось сохранить норму:\n{error}")
        for title, action in (("Сохранить норму", save), ("Вернуть календарную", lambda: save(True)),
                              ("Отмена", dialog.reject)):
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, action=action: action())
            actions.addWidget(button)
        dialog.exec()
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as error:
        logger.exception("Management payroll norm dialog failed")
        QMessageBox.critical(window, "Норма периода", f"Не удалось прочитать нормы:\n{error}")


def edit_excess(window, app):
    try:
        items = selected_reports(window, app)
        if not items:
            QMessageBox.information(window, "Часы сверх нормы", "За этот период нет часов или переносов.")
            return
        dialog = QDialog(window)
        dialog.setWindowTitle("Подготовка часов для Fortnox")
        layout = QVBoxLayout(dialog)
        employee = QComboBox()
        employee.addItems([r["employee"] for r in items])
        selected_row = window.table_salary.currentRow()
        if 0 <= selected_row < len(items):
            employee.setCurrentIndex(selected_row)
        layout.addWidget(employee)
        summary = QLabel()
        layout.addWidget(summary)
        table = QTableWidget(len(carry.KINDS), 4)
        table.setHorizontalHeaderLabels(["Вид часов", "Отработано, ч", "Перенести, ч", "Оставить к оплате, ч"])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(table)
        fields = {}
        for row, key in enumerate(carry.KINDS):
            table.setItem(row, 0, QTableWidgetItem(automatic.LABELS[key]))
            field = QDoubleSpinBox()
            field.setDecimals(2)
            table.setCellWidget(row, 2, field)
            fields[key] = field
        form = QFormLayout()
        target = CalendarDateEdit()
        destination = QComboBox()
        destination.addItems(["В будущую зарплату", "В Баланс — бонус сотруднику"])
        form.addRow("Куда перенести выбранные часы", destination)
        amount = QDoubleSpinBox()
        amount.setRange(0, 99999999.99)
        amount.setDecimals(2)
        amount.setSuffix(" SEK")
        amount.setSpecialValueText("Введите сумму")
        form.addRow("Сумма бонуса за все выбранные часы", amount)
        target.setDisplayFormat("yyyy-MM-dd")
        form.addRow("Учесть перенесённые часы в зарплате за дату", target)
        layout.addLayout(form)
        note = QLabel()
        note.setWordWrap(True)
        layout.addWidget(note)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        save = QPushButton("Сохранить решение")
        clear = QPushButton("Снять решение")
        close = QPushButton("Закрыть")
        for button in (save, clear, close):
            actions.addWidget(button)
        close.clicked.connect(dialog.reject)

        def update():
            r = items[employee.currentIndex()]
            source = carry.basis(r)
            moved = round(sum(f.value() for f in fields.values()), 2)
            for row, (key, field) in enumerate(fields.items()):
                table.setItem(row, 3, QTableWidgetItem(f"{source[key]-field.value():g}"))
            bonus = destination.currentIndex() == 1
            form.setRowVisible(amount, bonus)
            form.setRowVisible(target, not bonus)
            target.setEnabled(moved > 0)
            valid = moved <= source["excess"]
            notes = [*(r.get("decision_warnings") or []),
                     *[f"Перенос за {d['start']} — {d['end']}: {sum(d['moved'].values()):g} ч к оплате."
                       for d in r["incoming"]]]
            where = "в Баланс" if bonus else "на будущее"
            notes.append(f"Из превышения к оплате сейчас {source['excess']-moved:g} ч · {where} {moved:g} ч."
                         if valid else f"Можно перенести максимум {source['excess']:g} ч.")
            if source["unknown"]:
                notes.append(f"Без классификации: {source['unknown']:g} ч. Для переноса уточните вид часов.")
            note.setText("\n".join(notes))
            paid = (r["decision"] or {}).get("bonus", {}).get("payments")
            if paid:
                note.setText(note.text() + "\nВ Балансе уже есть отметки о выплате этого бонуса.")
            save.setEnabled(valid and source["excess"] > 0 and not r["overlapping_decision"] and not paid
                            and (not bonus or moved > 0 and amount.value() > 0))
            clear.setEnabled(r["decision"] is not None and not paid)

        def load():
            r = items[employee.currentIndex()]
            source = carry.basis(r)
            d = r["decision"] or {}
            destination.setCurrentIndex(int("bonus" in d))
            amount.setValue(d.get("bonus", {}).get("cents", 0)/100)
            summary.setText(f"{r['date_from']} — {r['date_to']}    Отработано {r['worked']:g} ч    "
                            f"Норма {r['norm']:g} ч    Сверх нормы {r['above_norm']:g} ч")
            for row, (key, field) in enumerate(fields.items()):
                table.setItem(row, 1, QTableWidgetItem(f"{source[key]:g}"))
                field.blockSignals(True)
                field.setMaximum(float(source[key]))
                field.setValue(d.get("moved", {}).get(key, 0))
                field.blockSignals(False)
                table.setRowHidden(row, source[key] == 0 and not d.get("moved", {}).get(key))
            after = QDate.fromString(r["date_to"], "yyyy-MM-dd").addDays(1)
            target.setMinimumDate(after)
            target.setDate(QDate.fromString(d["target"], "yyyy-MM-dd") if d.get("target") else after)
            update()

        def persist(remove=False):
            r = items[employee.currentIndex()]
            try:
                latest = next((v for v in selected_reports(window, app) if v["employee"] == r["employee"]), None)
                if not remove and (not latest or carry.basis(latest) != carry.basis(r)):
                    raise ValueError("Исходные часы изменились. Откройте расчёт заново.")
                carry.save(decision_path(app), r, {k: f.value() for k, f in fields.items()},
                           target.date().toString("yyyy-MM-dd"), r["decision"], remove=remove,
                           bonus_cents=round(amount.value()*100) if destination.currentIndex() == 1 else None)
            except (ValueError, sqlite3.Error, OSError) as exc:
                QMessageBox.warning(dialog, dialog.windowTitle(), str(exc))
                return
            dialog.accept()
        for field in fields.values():
            field.valueChanged.connect(update)
        destination.currentIndexChanged.connect(update)
        amount.valueChanged.connect(update)
        employee.currentIndexChanged.connect(load)
        save.clicked.connect(lambda: persist())
        clear.clicked.connect(lambda: persist(True))
        load()
        dialog.resize(780, 530)
        if dialog.exec():
            window.load_salary_table_template()
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        QMessageBox.warning(window, "Часы сверх нормы", str(error))


def unknown_ob_rows(items):
    return [dict(employee=report["employee"], date=line["date"], company=line["company"],
                 object_name=line["object_name"], hours=line["categories"]["unknown"],
                 start_time=line["start_time"], end_time=line["end_time"], sync_id=line["sync_id"],
                 saved_intervals=line["saved_intervals"], reason="\n".join(line["warnings"]))
            for report in items for line in report["lines"] if line["categories"]["unknown"]]


def show_unknown_ob(window, app):
    try:
        rows = unknown_ob_rows(selected_reports(window, app))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as error:
        logger.exception("Unknown payroll OB details failed")
        QMessageBox.critical(window, "Расшифровка OB", f"Не удалось прочитать записи:\n{error}")
        return
    if not rows:
        QMessageBox.information(window, "Расшифровка OB", "В выбранном периоде и составе сотрудников нет часов с неопределённым OB.")
        return
    dialog = QDialog(window)
    dialog.setObjectName("payrollUnknownObDialog")
    dialog.setWindowTitle("OB не определён — исходные записи")
    dialog.resize(1250, 650)
    layout = QVBoxLayout(dialog)
    layout.addWidget(desktop_theme.SectionHeading("salary", dialog.windowTitle()))
    notice = QLabel(f"Всего OB не определён: {sum(r['hours'] for r in rows):g} ч · "
                    f"{window.sal_date_from.text()} — {window.sal_date_to.text()}\n"
                    "«Не сохранено» означает отсутствие значения в записи, а не 00:00. "
                    "Таблица только для просмотра: время не дописывается, «Баланс» не меняется.")
    notice.setWordWrap(True)
    layout.addWidget(notice)
    table = QTableWidget(len(rows), 9, dialog)
    table.setObjectName("payrollUnknownObTable")
    table.setHorizontalHeaderLabels(["Сотрудник", "Дата", "Объект", "Часы", "Начало\nсохранённое",
                                    "Конец\nсохранённый", "Сохранённые OB-сегменты", "Причина", "ID записи"])
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setWordWrap(True)
    for index, row in enumerate(rows):
        intervals = "\n".join(f"{s['date']} {s['start_time']}–{s['end_time']} ({s['hours']:g} ч)"
                              for s in row["saved_intervals"]) or "Отсутствуют"
        values = [row["employee"], row["date"], f"{row['company']} · {row['object_name']}",
                  f"{row['hours']:g}", row["start_time"] or "Не сохранено", row["end_time"] or "Не сохранено",
                  intervals, row["reason"], row["sync_id"]]
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            item.setToolTip(value)
            table.setItem(index, column, item)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    for column, width in enumerate((140, 100, 180, 55, 100, 100, 165, 300, 260)):
        table.setColumnWidth(column, width)
    table.resizeRowsToContents()
    layout.addWidget(table)
    close = QPushButton("Закрыть")
    close.clicked.connect(dialog.accept)
    layout.addWidget(close)
    dialog.exec()


def management_mode(window):
    control = getattr(window, "sal_report_mode", None)
    return control is not None and control.currentData() == "management"


def selected_reports(window, app):
    if not management_mode(window):
        return reports(window, app)
    conn = app.get_db_connection()
    try:
        refresh_employees(window, conn.cursor())
        items = prepared_reports(conn.cursor(), window.sal_date_from.text(), window.sal_date_to.text(), app)
        return employee_filter(window, items)
    finally:
        conn.close()


def management_number(value):
    return "Не определено / без суммы" if value is None else f"{value:,.2f}"


DAILY_HEADERS = ("Сотрудник", "Дата", "График, ч", "Работа, ч", "Отсутствие, ч", "Записи за день", "Что уточнить")
DAILY_LABELS = dict(automatic.LABELS, sick="Болезнь", atf="ATF", vacation="Отпуск",
                    holiday="Праздничные часы", unpaid_leave="За свой счёт")


def daily_row(employee, day):
    weekday = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")[date.fromisoformat(day["date"]).weekday()]
    details = []
    for segment in day["segments"]:
        interval = f'{segment["start"]}–{segment["end"]} · ' if segment["start"] else ""
        details.append(f'{interval}{DAILY_LABELS[segment["category"]]} · {segment["hours"]:g} ч')
    return [employee, f'{day["date"]} · {weekday}', f'{day["scheduled_hours"]:g}',
            f'{day["worked_hours"]:g}', f'{day["absence_hours"]:g}',
            "\n".join(details) or ("—" if day["scheduled_hours"] else "Выходной по графику"),
            "\n".join(day["issues"])]


TRANSFER_HEADERS = ("Сотрудник", "Отработано, ч", "К оплате, ч", "Перенос, ч", "Куда / откуда", "Вид часов")


def daily_summary(sheets, reports):
    rows = []
    outgoing = incoming = bonus = 0
    unresolved = any(s["payable_by_category"] is None for s in sheets)
    for sheet, report in zip(sheets, reports, strict=True):
        prefix = (sheet["employee"], sheet["worked_hours"])
        if sheet["period_issues"]:
            rows.append((*prefix, None, None, "Проверить решение", "\n".join(sheet["period_issues"])))
            continue
        payable = sum(sheet["payable_by_category"].values())
        record = sheet["outgoing"]
        if record:
            hours = sum(record["moved"].values())
            if record["destination"] == "bonus":
                bonus += hours
                destination = f'Бонус · {report["decision"]["bonus"]["cents"]/100:,.2f} SEK'
            elif hours:
                outgoing += hours
                destination = f'В зарплату за {record["target"]}'
            else:
                destination = "В текущей зарплате"
            rows.append((*prefix, payable, hours, destination, transfer_kinds(record)))
        for record in sheet["incoming"]:
            hours = sum(record["moved"].values())
            incoming += hours
            rows.append((*prefix, payable, hours, f'Из периода {record["start"]} — {record["end"]}', transfer_kinds(record)))
    worked = sum(s["worked_hours"] for s in sheets)
    metrics = [("Отработано", f"{worked:g} ч")]
    if unresolved:
        metrics.append(("К оплате", "Требует сверки"))
    else:
        payable = sum(sum(s["payable_by_category"].values()) for s in sheets)
        metrics.append(("К оплате", f"{payable:g} ч"))
        for label, hours in (("В будущую зарплату", outgoing), ("Из прошлых периодов", incoming), ("В бонус", bonus)):
            if hours:
                metrics.append((label, f"{hours:g} ч"))
    metrics.append(("Дней для уточнения", str(sum(bool(d["issues"]) for s in sheets for d in s["days"]))))
    return metrics, rows


def transfer_kinds(record):
    return " · ".join(f"{automatic.LABELS[k]} — {v:g} ч" for k, v in record["moved"].items() if v)


def transfer_cells(row):
    return [row[0], *["—" if v is None else f"{v:g}" for v in row[1:4]], *row[4:]]


def write_daily_pdf(path, sheets, start, end, only_issues, metrics, transfers, font, bold):
    from reportlab.lib.pagesizes import landscape
    body = ParagraphStyle("daily", fontName=font, fontSize=8.5, leading=11)
    header = ParagraphStyle("dailyHeader", parent=body, fontName=bold)
    title = ParagraphStyle("dailyTitle", parent=header, fontSize=17, leading=21)
    def cell(text, style=body):
        return Paragraph(escape(text).replace("\n", "<br/>"), style)
    heading = "Дни для уточнения" if only_issues else "Табель по дням"
    story = [report_heading(cell(heading, title), cell(f"{start} — {end}"))]
    metric_style = ParagraphStyle("dailyMetric", parent=header, fontSize=13, leading=16)
    totals = Table([[[cell(label), cell(value, metric_style)] for label, value in metrics]],
                   colWidths=[778 / len(metrics)] * len(metrics), spaceAfter=5,
                   style=TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#edf4f3")),
                                     ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                     ("TOPPADDING", (0, 0), (-1, -1), 6),
                                     ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story.append(totals)
    if transfers:
        story.append(Paragraph('<link href="#transfers" color="#23697b"><u>Переносы по сотрудникам</u></link>', body))
    rows = [[cell(name, header) for name in DAILY_HEADERS]]
    group_starts = []
    for sheet in sheets:
        first_row = len(rows)
        for day in sheet["days"]:
            if not only_issues or day["issues"]:
                name, *values = daily_row(sheet["employee"], day)
                name_style = header if len(rows) == first_row else body
                rows.append([cell(name, name_style), *[cell(v) for v in values]])
        if len(rows) > first_row:
            group_starts.append(first_row)
    if len(rows) > 1:
        table = LongTable(rows, colWidths=[100, 91, 52, 50, 70, 220, 195], repeatRows=1, splitInRow=1)
        table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#dceaf1")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f6f7")]),
            ("LINEBELOW", (0, 0), (-1, 0), .5, colors.HexColor("#7493a0")),
        ]))
        bands = [("#dfedf8", "#6793b2"), ("#f5ead6", "#ac8853")]
        for index, row in enumerate(group_starts):
            fill, rule = bands[index % len(bands)]
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, row), (-1, row), colors.HexColor(fill)),
                ("LINEABOVE", (0, row), (-1, row), 1, colors.HexColor(rule)),
            ]))
        story.extend([Spacer(1, 6), table])
    else:
        story.append(cell("Дней для уточнения нет."))
    if transfers:
        story.extend([PageBreak(), report_heading(Paragraph('<a name="transfers"/>Переносы по сотрудникам', title),
                                                 cell(f"{start} — {end}"))])
        transfer_table = LongTable([[cell(name, header) for name in TRANSFER_HEADERS],
                                   *[[cell(v) for v in transfer_cells(row)] for row in transfers]],
                                  colWidths=[115, 77, 75, 70, 180, 261], repeatRows=1, splitInRow=1)
        transfer_table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#dceaf1")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f6f7")]),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(transfer_table)
    def page_number(canvas, doc):
        canvas.setFont(font, 8)
        canvas.drawRightString(doc.pagesize[0]-30, 16, f"Страница {doc.page}")
    SimpleDocTemplate(str(path), pagesize=landscape(A4), leftMargin=24, rightMargin=24,
                      topMargin=22, bottomMargin=32).build(story, onFirstPage=page_number,
                                                         onLaterPages=page_number)


def daily_timesheet(window, app):
    if window.salary_period_reversed(notify=True):
        return
    start, end = window.sal_date_from.text(), window.sal_date_to.text()
    employee = window.sal_employee_filter.currentData()
    try:
        db = app.get_db_connection()
        try:
            ids, active = {}, set()
            for name, server_id, is_active in db.execute("SELECT name,card_server_id,is_active FROM employees"):
                ids[name] = server_id
                if is_active:
                    active.add(name)
            settings = read_auto_settings(app)
            items = prepared_reports(db.cursor(), start, end, app, settings=settings,
                                     include_employees=[employee] if employee else active)
            items = employee_filter(window, items)
            sheets = [payroll_timesheet.employee_sheet(r, settings, app.swedish_public_holidays,
                                                       ids.get(r["employee"]), payable_report(r))
                      for r in items]
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as error:
        QMessageBox.warning(window, "Табель по дням", str(error))
        return
    if not sheets:
        QMessageBox.information(window, "Табель по дням", "За выбранный период нет сотрудников.")
        return
    dialog = QDialog(window)
    dialog.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
    dialog.setSizeGripEnabled(True)
    dialog.setWindowTitle(f"Табель по дням · {start} — {end}")
    dialog.resize(1040, 620)
    layout = QVBoxLayout(dialog)
    metrics, transfers = daily_summary(sheets, items)
    bar = QHBoxLayout()
    summary = QLabel("    ·    ".join(f"{label}  {value}" for label, value in metrics))
    summary.setWordWrap(True)
    bar.addWidget(summary, 1)
    layout.addLayout(bar)
    if transfers:
        toggle = QPushButton("Переносы по сотрудникам")
        toggle.setCheckable(True)
        bar.addWidget(toggle)
        order = QComboBox()
        order.addItems(["По имени", "Сначала больший перенос"])
        order.setAccessibleName("Сортировка переносов")
        layout.addWidget(order)
        details = QTableWidget(len(transfers), len(TRANSFER_HEADERS))
        details.setHorizontalHeaderLabels(TRANSFER_HEADERS)
        details.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        details.verticalHeader().hide()
        details.setMaximumHeight(210)
        def sort_transfers(index):
            transfers.sort(key=lambda r: (-(r[3] or 0) if index else 0, r[0].casefold()))
            for i, row in enumerate(transfers):
                for j, value in enumerate(transfer_cells(row)):
                    details.setItem(i, j, QTableWidgetItem(value))
            details.resizeColumnsToContents()
            details.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
            details.resizeRowsToContents()
        sort_transfers(0)
        order.currentIndexChanged.connect(sort_transfers)
        layout.addWidget(details)
        for widget in (order, details):
            widget.hide()
            toggle.toggled.connect(widget.setVisible)
    only_issues = QCheckBox("Только дни для уточнения")
    layout.addWidget(only_issues)
    table = QTableWidget(0, 7)
    table.setHorizontalHeaderLabels(DAILY_HEADERS)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.verticalHeader().hide()
    issue_rows = []
    for sheet in sheets:
        for day in sheet["days"]:
            values = daily_row(sheet["employee"], day)
            row = table.rowCount()
            table.insertRow(row)
            issue_rows.append(bool(day["issues"]))
            for col, value in enumerate(values):
                table.setItem(row, col, QTableWidgetItem(value))
    table.resizeColumnsToContents()
    table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
    table.resizeRowsToContents()
    def filter_rows(checked):
        for row, has_issue in enumerate(issue_rows):
            table.setRowHidden(row, checked and not has_issue)
    only_issues.toggled.connect(filter_rows)
    layout.addWidget(table)
    hint = QLabel("Исправления смен и отсутствий внесите во «Ввод часов», затем сформируйте табель заново. "
                  "Файл содержит весь выбранный период для сверки с календарём Fortnox.")
    hint.setWordWrap(True)
    layout.addWidget(hint)
    actions = QHBoxLayout()
    preview_button = QPushButton("Предпросмотр PDF…")
    def preview_days():
        from payroll_preview import open_preview
        filtered = only_issues.isChecked()
        filename = f"Tidunderlag_{start}_{end}{'_kontroll' if filtered else ''}.pdf"
        try:
            with tempfile.TemporaryDirectory(prefix="SmartReport-timesheet-") as directory:
                path = Path(directory) / filename
                write_daily_pdf(path, sheets, start, end, filtered, metrics, transfers, app.DEFAULT_FONT, app.DEFAULT_FONT_BOLD)
                open_preview(path, Path(app.REPORTS_DIR) / filename, dialog, title="Предпросмотр табеля по дням")
        except (ImportError, ValueError, RuntimeError, OSError, LayoutError) as error:
            QMessageBox.warning(dialog, "Предпросмотр табеля", str(error))
    preview_button.clicked.connect(preview_days)
    actions.addWidget(preview_button)
    save = QPushButton("Сохранить табель…")
    close = QPushButton("Закрыть")
    def export_sheet():
        path, _ = QFileDialog.getSaveFileName(dialog, "Сохранить табель",
                    str(Path(app.REPORTS_DIR) / f"Tidunderlag_{start}_{end}.json"), "Табель SmartReport (*.json)")
        if not path:
            return
        data = json.dumps(dict(format="smartreport.daily-payroll", version=1, date_from=start,
                               date_to=end, employees=sheets), ensure_ascii=False, indent=2).encode("utf-8")
        target = QSaveFile(path)
        if not target.open(QIODevice.OpenModeFlag.WriteOnly) or target.write(data) != len(data) or not target.commit():
            QMessageBox.warning(dialog, "Сохранить табель", target.errorString())
            return
        QMessageBox.information(dialog, "Табель сохранён", path)
    save.clicked.connect(export_sheet)
    close.clicked.connect(dialog.accept)
    actions.addWidget(save)
    actions.addWidget(close)
    layout.addLayout(actions)
    dialog.exec()


def management_description(report):
    return (f"{management.NOTICE}. Ориентировочно, не ведомость: официальное начисление — в Fortnox. "
            "К оплате = обычные часы + OB + Övertid + не определённые часы с учётом переносов. "
            "OB входит в отработанные часы; к базе прибавляется только надбавка. "
            "Helg: суббота, воскресенье и официальные праздники Швеции (без канунов). "
            "Övertid: дополнительные интервалы в будни при отработанном обычном дне по графику. "
            "OB и Övertid за один час не складываются. Privat — без обеих доплат. "
            "Расчёт по предоставленной памятке; актуальность соглашения отдельно не проверена. "
            "Сверх нормы — только сравнение с нормой 8 ч/будний день; это не подтверждённые сверхурочные. "
            "ATF и отсутствие не включены в отработанные часы или ориентировочную сумму. "
            "Ставки/период подтверждать и выплату отмечать для экспорта не нужно. «Баланс» не меняется." +
            (f" Сохранённых расчётов в периоде: {report['saved_periods']}; доступны отдельно, не изменены."
             if report["saved_periods"] else ""))


def render_management(window, app):
    sources = selected_reports(window, app)
    items = [payable_report(r) for r in sources]
    totals = summary_total(items)
    table = window.table_salary
    table.blockSignals(True)
    try:
        table.setColumnCount(len(MANAGEMENT_HEADERS))
        table.setHorizontalHeaderLabels(MANAGEMENT_HEADERS)
        table.horizontalHeaderItem(3).setText(ordinary_header(items))
        table.horizontalHeader().setMinimumHeight(table.fontMetrics().lineSpacing()*4 + 16)
        table.setRowCount(len(items)+1)
        for index, report in enumerate([*items, totals]):
            values = summary_values(report)
            decision = decision_lines(sources[index]) if index < len(sources) else []
            warnings = "\n".join(f"{l['date']} · {l['object_name']} · {l['sync_id']}: {w}"
                                 for l in report.get("lines", []) for w in l["warnings"])
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setToolTip((management_description(report) + "\n" + estimate_note(report)
                                 if "lines" in report else "Итог выбранных сотрудников")+"\n"+warnings)
                if index == len(items):
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                if column == 10 and decision:
                    item.setText(value + (" ч · проверить" if report.get("payable_unresolved") else " ч · решение"))
                    item.setToolTip("\n".join(decision))
                table.setItem(index, column, item)
        for column in range(table.columnCount()):
            table.setColumnHidden(column, column >= ABSENCE_START and not any(
                r["absence"].get(ABSENCE_KEYS[column-ABSENCE_START], 0) for r in items))
        table.resizeRowsToContents()
    finally:
        table.blockSignals(False)
    payable_label = "проверьте переносы" if totals["payable_unresolved"] else f"{totals['payable_hours']:g} ч"
    window.sal_summary_hours_lbl.setText(f"Всего отработано: {totals['worked']:g} ч · К оплате: {payable_label}")
    window.sal_summary_ob_lbl.setText("OB1 / OB2 / OB3: " + " / ".join(
        f"{sum(r['categories'][k] for r in items):g}" for k in ("ob1", "ob2")) +
        f" / {sum(r['categories']['ob3']+r['categories']['helg'] for r in items):g} ч (часть итога)" +
        f" · Övertid: {sum(sum(r.get('overtime', {}).values()) for r in items):g} ч")
    window.sal_summary_vacation_lbl.setText(f"Отпуск: {sum(r['absence']['vacation'] for r in items):g} ч")
    known = sum(r["total"] for r in items if r["total"] is not None)
    incomplete = any(r["total"] is None for r in items)
    unknown_hours = sum(r["categories"]["unknown"] for r in items)
    suffix = f" · без OB за {unknown_hours:g} ч" if unknown_hours else ""
    window.sal_summary_net_lbl.setText("Итого: не определено (не задана ставка)" if incomplete
                                      else f"Предварительно: {known:,.2f} SEK{suffix}")
    window.sal_summary_employer_lbl.setText("Официальное начисление: Fortnox")
    if totals["payable_unresolved"]:
        window.sal_summary_ob_lbl.setText("OB и Övertid к оплате — проверьте переносы")
        window.sal_summary_net_lbl.setText("Сумма к оплате — проверьте переносы")
    notes = [f"{r['employee']}: {estimate_note(r)}" for r in items if r["categories"]["unknown"]]
    window.payroll_history_note.setText("\n".join([management.NOTICE + ". Авторазбор OB и Övertid по графику. "
                                                  "Privat — без доплат. " + "; ".join(notes), *schedule_notes(items)]))
    norm_label = getattr(window, "sal_norm_label", None)
    if norm_label is not None:
        standard = app.swedish_workday_norm(window.sal_date_from.text(), window.sal_date_to.text())
        overrides = [f"{r['employee']}: {r['norm']:g} ч" for r in items if r["norm_override"]]
        norm_label.setText(norm_description(dict(standard_norm=standard)) +
                           (" · Индивидуально: " + "; ".join(overrides) if overrides else "") +
                           ". Сверх нормы — справочно, без автоматической доплаты.")
        norm_label.setVisible(True)
        window.sal_norm_button.setVisible(True)
    button = getattr(window, "sal_unknown_ob_button", None)
    if button is not None:
        hours = sum(r["categories"]["unknown"] for r in items)
        button.setVisible(True)
        button.setEnabled(hours > 0)
        button.setText(f"OB не определён: {hours:g} ч — показать записи…")


def enabled(cursor):
    return cursor.execute("SELECT 1 FROM sqlite_master WHERE name='payroll_events'").fetchone() is not None


def parameters(window):
    return {key: getattr(window, f"sal_{key}_percent").value() for key in history.PARAMETERS}


def number(value):
    return "Требует подтверждения" if value is None else f"{value:,.2f}"


def cache(app, incoming):
    conn = app.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        history.replace_cache(conn.cursor(), incoming)
        conn.commit()
    finally:
        conn.close()


def reports(window, app):
    conn = app.get_db_connection()
    try:
        cursor = conn.cursor()
        refresh_employees(window, cursor)
        entries = history.events(cursor)
        start, end = window.sal_date_from.text(), window.sal_date_to.text()
        employees = {r[0] for r in cursor.execute(
            "SELECT DISTINCT employee FROM shifts WHERE date>=? AND date<=?",
            ((date.fromisoformat(start)-timedelta(days=1)).isoformat(), end))}
        _, _, periods = history.state(entries)
        employees.update(name for name, left, right in periods if left <= end and start <= right)
        result = []
        for employee in sorted(employees):
            draft = history.preview(cursor, "shifts", entries, employee, start, end, parameters(window))
            if not draft["lines"] and not draft.get("previous") and not draft["overlap"]:
                continue
            report = dict(draft.get("previous", draft))
            report["source_changed"] = draft.get("source_changed", False)
            if draft["overlap"]:
                report.update(amounts=None, status="overlap")
            report["overtime_hours"] = max(0, sum(l["hours"] for l in report["lines"]
                                                   if l["kind"] in ("work", "ob")) -
                                           app.swedish_workday_norm(start, end))
            result.append(report)
        return employee_filter(window, result)
    finally:
        conn.close()


def status(report):
    text = {
        "draft": "Предварительно; история не подтверждена",
        "confirmed": "Расчёт подтверждён",
        "closed": "Зарплатный период закрыт",
        "overlap": "Выберите точные границы сохранённого зарплатного периода",
    }[report["status"]]
    text += " · Выплата сверена" if report["paid"] else " · Выплата не подтверждена"
    if report.get("source_changed"):
        text += " · Смены изменились: показан прежний расчёт; нужна явная корректировка"
    return text


def render(window, app):
    if hasattr(window, "sal_excess_button"):
        window.sal_excess_button.setVisible(management_mode(window))
    for name in ("sal_auto_schedule_btn", "sal_auto_details_btn", "sal_daily_sheet_btn"):
        if getattr(window, name, None) is not None:
            getattr(window, name).setEnabled(management_mode(window))
    if getattr(window, "sal_norm_label", None) is not None:
        window.sal_norm_label.setVisible(management_mode(window))
        window.sal_norm_button.setVisible(management_mode(window))
    if management_mode(window):
        try:
            return render_management(window, app)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as error:
            logger.exception("Management payroll rendering failed")
            window.table_salary.setRowCount(0)
            window.sal_summary_net_lbl.setText("Расчёт недоступен")
            window.payroll_history_note.setText(f"Не удалось прочитать расчёт: {error}")
            QMessageBox.critical(window, "Расчёт зарплаты", f"Не удалось прочитать расчёт:\n{error}")
            return
    button = getattr(window, "sal_unknown_ob_button", None)
    if button is not None:
        button.setVisible(False)
    items = reports(window, app)
    window.table_salary.blockSignals(True)
    try:
        window.table_salary.setColumnCount(len(HISTORY_HEADERS))
        window.table_salary.setHorizontalHeaderLabels(HISTORY_HEADERS)
        for column in range(len(HISTORY_HEADERS)):
            window.table_salary.setColumnHidden(column, False)
        window.table_salary.setRowCount(len(items))
        for index, report in enumerate(items):
            lines = report["lines"]
            hours = {kind: sum(line["hours"] for line in lines if line["kind"] == kind)
                     for kind in ("work", "ob", *ABSENCE_KEYS)}
            pay_segments = [s for line in lines if line["kind"] != UNPAID_LEAVE for s in line["segments"]]
            rates = sorted({s["rate"] for s in pay_segments if s["rate"] is not None})
            rate_text = " / ".join(number(rate) for rate in rates)
            if pay_segments and (not rate_text or any(s["rate"] is None for s in pay_segments)):
                rate_text = (rate_text+" / " if rate_text else "")+"Требует подтверждения"
            values = [
                report["employee"], f"{hours['work']:g}", f"{hours['atf']:g}", f"{hours['sick']:g}",
                rate_text,
                f"{hours['ob']:g} tim", f"{max(0, hours['work']+hours['ob']-app.swedish_workday_norm(report['date_from'], report['date_to'])):g}",
                *[number(report["amounts"][key] if report["amounts"] else None) for key in (
                    "base_salary", "vacation_pay", "atf_pay", "sick_pay", "tax",
                    "net_pay", "employer_fee", "employer_total_cost")],
                f"{hours['vacation']:g}", f"{hours['holiday']:g}", f"{hours[UNPAID_LEAVE]:g}",
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setToolTip(status(report))
                window.table_salary.setItem(index, column, item)
    finally:
        window.table_salary.blockSignals(False)
    window.sal_summary_hours_lbl.setText("Рабочие часы: " + f"{sum(l['hours'] for r in items for l in r['lines'] if l['kind']=='work'):.1f}")
    window.sal_summary_ob_lbl.setText("OB: " + f"{sum(l['hours'] for r in items for l in r['lines'] if l['kind']=='ob'):.1f} tim · база уже включена")
    window.sal_summary_vacation_lbl.setText("Отпуск: " + f"{sum(l['hours'] for r in items for l in r['lines'] if l['kind']=='vacation'):.1f} tim")
    for attribute, key, label in (("net", "net_pay", "Nettolön"), ("employer", "employer_total_cost", "Arbetskostnad")):
        total = None if any(r["amounts"] is None for r in items) else sum(r["amounts"][key] for r in items)
        getattr(window, f"sal_summary_{attribute}_lbl").setText(f"{label}: {number(total)}")
    window.payroll_history_note.setText(
        "Закрытие расчёта не означает выплату. «Баланс» автоматически не меняется.\n" +
        "\n".join(f"{r['employee']}: {status(r)}" for r in items))


def preview_text(draft):
    parts = [f"{draft['employee']} · {draft['date_from']} — {draft['date_to']}",
             f"Правила: {draft['rules_version']}. Предпросмотр — не выплата."]
    previous = draft.get("previous")
    if previous:
        parts.append(f"Сохранённая версия {previous['revision']}: {status(previous)}")
    parts.append("Параметры, %: " + " · ".join(
        f"{label}: {draft['parameters'][key]:g}" for key, label in (
            ("vacation", "Отпускные"), ("tax", "Налог"), ("employer_fee", "Взносы работодателя"),
            ("atf", "ATF"), ("sick", "Больничные"))))
    for line in draft["lines"]:
        parts.append(f"\n{line['sync_id']} · {line['kind']} · {line['hours']:g} ч · зона: {line['timezone'] or 'Не подтверждена'}")
        for s in line["segments"]:
            parts.append(f"  {s['date']}: {s['hours']:g} × {number(s['rate'])} × {s['multiplier']:g} = {number(s['amount'])} · {s['source']}")
        parts.extend(line["warnings"])
    parts.append("\nИТОГИ:")
    for key in ("base_salary", "vacation_pay", "atf_pay", "sick_pay", "taxable_gross",
                "tax", "net_pay", "employer_fee", "employer_total_cost"):
        value = draft["amounts"][key] if draft["amounts"] else None
        text = f"{key}: {number(value)}"
        if previous and value is not None:
            text += f" · было {number(previous['amounts'][key])} · разница {value-previous['amounts'][key]:+.2f}"
        parts.append(text)
    if draft["overlap"]:
        parts.append("Период пересекает сохранённый расчёт. Выберите его точные границы.")
    return "\n".join(parts)


def ensure_pending(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS payroll_pending(operation_id TEXT PRIMARY KEY,request_json TEXT NOT NULL)")


def open_history(window, app, *, employee_name="", object_key=None):
    dialog = QDialog(window)
    dialog.setWindowTitle("Зарплата: ставки, подтверждение и корректировки")
    dialog.resize(1000, 820)
    layout = QVBoxLayout(dialog)
    layout.addWidget(desktop_theme.SectionHeading("salary", dialog.windowTitle()))
    form = QFormLayout()
    employee, objects = QComboBox(), QComboBox()
    employee.setObjectName("payroll_employee")
    objects.setObjectName("payroll_object")
    conn = app.get_db_connection()
    try:
        employee.addItems([r[0] for r in conn.execute("SELECT name FROM employees ORDER BY name")])
        for row in conn.execute("SELECT company,name FROM objects ORDER BY company,name"):
            objects.addItem(f"{row[0]} | {row[1]}", (row[0], row[1]))
        if employee_name:
            index = employee.findText(employee_name)
            if index < 0:
                raise ValueError("Сотрудник отсутствует в локальной истории зарплаты. Синхронизируйте справочник.")
            employee.setCurrentIndex(index)
        if object_key is not None:
            index = next((i for i in range(objects.count())
                          if tuple(objects.itemData(i)) == tuple(object_key)), -1)
            if index < 0:
                raise ValueError("Объект отсутствует в локальной истории зарплаты. Синхронизируйте справочник.")
            objects.setCurrentIndex(index)
        ensure_pending(conn)
        conn.commit()
    finally:
        conn.close()
    start, end = app.create_date_field(window.sal_date_from.text()), app.create_date_field(window.sal_date_to.text())
    effective = app.create_date_field(window.sal_date_from.text())
    rate = QDoubleSpinBox()
    rate.setRange(-1, 100000)
    rate.setDecimals(2)
    rate.setSpecialValueText("Не задана")
    rate.setValue(-1)
    rate.setObjectName("payroll_rate")
    start.setObjectName("payroll_start")
    end.setObjectName("payroll_end")
    effective.setObjectName("payroll_effective")
    zone = QLineEdit()
    zone.setPlaceholderText("Подтверждённая зона IANA, например Europe/Stockholm")
    policy = QComboBox()
    for label, value in (("Неоднозначное время: запросить уточнение", "reject"),
                         ("Первое вхождение", "earlier"), ("Второе вхождение", "later")):
        policy.addItem(label, value)
    proposal = QCheckBox("Предложить ставку только для неизвестных строк периода")
    reprice = QCheckBox("Корректировка: явно переоценить ранее подтверждённый расчёт")
    proposal.setObjectName("payroll_proposal")
    reprice.setObjectName("payroll_reprice")
    reason = QLineEdit()
    reason.setObjectName("payroll_reason")
    for label, widget in (("Сотрудник", employee), ("Период с", start), ("По", end),
                          ("Ставка действует с", effective), ("Зарплатная ставка SEK/ч", rate),
                          ("Исторические ставки", proposal), ("Переоценка", reprice), ("Причина", reason),
                          ("Объект", objects), ("Часовая зона", zone), ("Переход времени", policy)):
        form.addRow(label, widget)
    layout.addLayout(form)
    note = QLabel("Ставки зарплаты не связаны с клиентскими ценами. Изменение здесь не меняет ставку справочника.\n"
                  "Старые ставки подтверждаются только после просмотра. Закрытие и выплата — разные признаки.\n"
                  "«Баланс» не меняется. При потере связи сохранённый запрос можно повторить без дублирования.")
    note.setWordWrap(True)
    layout.addWidget(note)
    output = QTextEdit()
    output.setReadOnly(True)
    layout.addWidget(output)
    actions = QHBoxLayout()
    layout.addLayout(actions)
    pending = {}

    def payload():
        return dict(employee=employee.currentText(), date_from=start.text(), date_to=end.text(),
                    parameters=parameters(window), reprice=reprice.isChecked(), overrides={})

    def invalidate(*_):
        pending.clear()
        output.setPlainText("Параметры изменены; требуется новый предварительный просмотр.")

    for signal in (employee.currentTextChanged, start.dateChanged, end.dateChanged, rate.valueChanged,
                   proposal.toggled, reprice.toggled):
        signal.connect(invalidate)

    def preview():
        body = payload()
        remote = app.request_expense_api("POST", "/sync/payroll", json=dict(body, kind="preview"))
        if proposal.isChecked():
            if rate.value() < 0:
                raise ValueError("Укажите предлагаемую ставку.")
            body["overrides"] = {
                f"{line['sync_id']}:{s['date']}": rate.value()
                for line in remote["preview"]["lines"] for s in line["segments"]
                if s["rate"] is None or reprice.isChecked()
            }
            remote = app.request_expense_api("POST", "/sync/payroll", json=dict(body, kind="preview"))
        cache(app, remote["events"])
        conn = app.get_db_connection()
        try:
            local = history.preview(conn.cursor(), "shifts", remote["events"], body["employee"],
                                    body["date_from"], body["date_to"], body["parameters"],
                                    body["overrides"], body["reprice"])
        finally:
            conn.close()
        if local["preview_hash"] != remote["preview"]["preview_hash"]:
            raise ValueError("Локальные и серверные данные расходятся. Сначала выполните синхронизацию.")
        pending.update(body=body, draft=remote["preview"], entries=remote["events"])
        output.setPlainText(preview_text(remote["preview"]))

    def send_saved():
        conn = app.get_db_connection()
        try:
            row = conn.execute("SELECT * FROM payroll_pending").fetchone()
            if row is None:
                raise ValueError("Нет сохранённого запроса для повтора.")
            body = json.loads(row["request_json"])
        finally:
            conn.close()
        remote = app.request_expense_api("POST", "/sync/payroll", json=body)
        cache(app, remote["events"])
        conn = app.get_db_connection()
        try:
            conn.execute("DELETE FROM payroll_pending WHERE operation_id=?", (body["operation_id"],))
            conn.commit()
        finally:
            conn.close()
        pending.clear()
        output.setPlainText("Сохранено. Выплаты не создавались; «Баланс» не изменён.")
        window.load_salary_table_template()

    def perform(kind):
        if not history.WRITES_ENABLED:
            raise ValueError("Версия восстановления: зарплатные операции запрещены.")
        if kind in ("rate", "zone"):
            current = app.request_expense_api("GET", "/sync/payroll")
            body = dict(kind=kind, expected_seq=len(current["events"]))
            if kind == "rate":
                if rate.value() < 0:
                    raise ValueError("Укажите ставку.")
                body.update(employee=employee.currentText(), rate=rate.value(), effective_from=effective.text())
                description = f"{employee.currentText()}: {rate.value():.2f} SEK/ч с {effective.text()}.\nЗакрытые расчёты не изменятся."
            else:
                company, object_name = objects.currentData()
                body.update(company=company, object_name=object_name, timezone=zone.text().strip(),
                            ambiguous_policy=policy.currentData())
                description = f"Подтвердить зону {zone.text()} для {company} | {object_name}?\nИсходные интервалы и закрытые расчёты не меняются."
        else:
            if "draft" not in pending:
                raise ValueError("Сначала просмотрите расчёт.")
            body = dict(pending["body"], kind=kind, expected_seq=len(pending["entries"]),
                        preview_hash=pending["draft"]["preview_hash"], reason=reason.text().strip())
            description = preview_text(pending["draft"])
            if kind in ("adjust", "payment-status") and not body["reason"]:
                raise ValueError("Укажите причину.")
            if kind == "payment-status":
                previous = pending["draft"].get("previous")
                if previous is None:
                    raise ValueError("Нужен сохранённый расчёт.")
                body["paid"] = not previous["paid"]
                description = "Изменить отметку сверки ранее выполненной выплаты?\nНовая выплата и операции «Баланса» не создаются."
        if QMessageBox.question(dialog, "Явное подтверждение", description,
                               QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                               QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        body["operation_id"] = str(uuid.uuid4())
        conn = app.get_db_connection()
        try:
            if conn.execute("SELECT 1 FROM payroll_pending").fetchone():
                raise ValueError("Есть неразрешённый запрос. Повторите его перед новой операцией.")
            conn.execute("INSERT INTO payroll_pending VALUES(?,?)", (body["operation_id"], history.encode(body)))
            conn.commit()
        finally:
            conn.close()
        send_saved()

    def clear_pending():
        remote = app.request_expense_api("GET", "/sync/payroll")
        cache(app, remote["events"])
        conn = app.get_db_connection()
        try:
            row = conn.execute("SELECT * FROM payroll_pending").fetchone()
            if row is None:
                raise ValueError("Нет сохранённого запроса.")
            already_applied = any(r["operation_id"] == row["operation_id"] for r in remote["events"])
            explanation = ("Сервер уже применил операцию; история обновлена." if already_applied else
                           "Сервер пока не подтвердил операцию. Проверяйте историю перед повторным вводом.")
            if QMessageBox.question(dialog, "Снять локальный запрос", explanation +
                                   "\nУдалить только локальный запрос? Это не отменяет серверную операцию.",
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
                conn.execute("DELETE FROM payroll_pending WHERE operation_id=?", (row["operation_id"],))
                conn.commit()
                pending.clear()
                window.load_salary_table_template()
                output.setPlainText(explanation)
        finally:
            conn.close()

    def audit():
        remote = app.request_expense_api("GET", "/sync/payroll")
        cache(app, remote["events"])
        parts = ["Журнал зарплаты. Прежние версии не удаляются; записи «Баланса» здесь не создаются."]
        for row in remote["events"]:
            event = json.loads(row["event_json"])
            snapshot = event.get("snapshot")
            if event.get("employee", snapshot["employee"] if snapshot else None) != employee.currentText():
                continue
            parts.append(f"\n#{row['seq']} · {row['created_at']} · {row['actor']} · {event['kind']}")
            if snapshot:
                parts.append(f"{snapshot['date_from']} — {snapshot['date_to']} · версия {snapshot['revision']} · "
                             f"начислено {number(snapshot['amounts']['taxable_gross'])} · "
                             f"к выплате {number(snapshot['amounts']['net_pay'])}")
            if event.get("kind") == "rate":
                parts.append(f"С {event['effective_from']}: {number(event['rate'])} SEK/ч")
            if "difference" in event:
                parts.append("Изменение к выплате: " + number(event["difference"]["net_pay"]))
            if event.get("reason"):
                parts.append("Причина: "+event["reason"])
        output.setPlainText("\n".join(parts))

    def safe(action):
        try:
            action()
        except (ValueError, KeyError, RuntimeError, app.sqlite3.Error, app.requests.RequestException) as error:
            QMessageBox.warning(dialog, "История зарплаты", str(error))

    for index, (label, action) in enumerate((
        ("Просмотр", preview), ("Ставка с даты", lambda: perform("rate")),
        ("Зона объекта", lambda: perform("zone")), ("Подтвердить", lambda: perform("confirm")),
        ("Закрыть зарплату", lambda: perform("close")), ("Корректировка", lambda: perform("adjust")),
        ("Сверка выплаты", lambda: perform("payment-status")), ("Повтор запроса", send_saved),
        ("Снять запрос", clear_pending), ("Журнал", audit),
    )):
        if index == 5:
            actions = QHBoxLayout()
            layout.addLayout(actions)
        button = QPushButton(label)
        button.clicked.connect(lambda checked=False, action=action: safe(action))
        actions.addWidget(button)
    dialog.exec()


def write_pdf(path, items, font, bold):
    if items and items[0].get("mode") == "management":
        return write_management_pdf(path, items, font, bold)
    style = ParagraphStyle("payroll", fontName=font, fontSize=9, leading=13)
    heading = ParagraphStyle("payroll-heading", parent=style, fontName=bold, fontSize=14, spaceAfter=10)
    story = []
    labels = dict(base_salary="Grundlön inklusive OB", vacation_pay="Semesterersättning", atf_pay="ATF/KLS",
                  sick_pay="Sjuklön", taxable_gross="Bruttolön", tax="Preliminär skatt",
                  net_pay="Nettolön", employer_fee="Arbetsgivaravgifter", employer_total_cost="Total arbetskostnad")
    for index, report in enumerate(items):
        if index:
            story.append(PageBreak())
        def p(text):
            return Paragraph(escape(str(text)), style)
        story.extend([report_heading(Paragraph("Löneunderlag", heading)), p(report["employee"]),
                      p(f"{report['date_from']} — {report['date_to']}"), p(status(report)),
                      p(f"Beräkningsversion: {report['rules_version']} · Revision: {report.get('revision', 'utkast')}"),
                      p("Löneberäkning är inte en utbetalning. Balans ändras inte."), Spacer(1, 12)])
        hours = {kind: sum(line["hours"] for line in report["lines"] if line["kind"] == kind)
                 for kind in ("work", "ob", *ABSENCE_KEYS)}
        story.append(p(" · ".join(f"{label}: {hours[kind]:g} tim" for kind, label in (
            ("work", "Arbete"), ("ob", "OB"), ("atf", "ATF"), ("sick", "Sjukfrånvaro"),
            ("vacation", "Semestertimmar"), ("holiday", "Röda dagar")))))
        if hours[UNPAID_LEAVE]:
            story.append(p(f"{UNPAID_LEAVE_NAME} (P1003): {hours[UNPAID_LEAVE]:g} tim"))
        if "overtime_hours" in report:
            story.append(p(f"Сверх нормы, ч: {report['overtime_hours']:g}"))
        rows = [[p(v) for v in ("Datum / post", "Tim", "Timlön", "Faktor", "Belopp SEK")]]
        for line in report["lines"]:
            for s in line["segments"]:
                label = UNPAID_LEAVE_NAME if line["kind"] == UNPAID_LEAVE else line["kind"]
                rate_text = "—" if line["kind"] == UNPAID_LEAVE else number(s["rate"])
                rows.append([p(f"{s['date']} · {label}"), p(f"{s['hours']:g}"), p(rate_text),
                             p(f"{s['multiplier']:g}"), p(number(s["amount"]))])
            for warning in line["warnings"]:
                rows.append([p(warning), "", "", "", ""])
        rows += [[p(label), "", "", "", p(number(report["amounts"][key] if report["amounts"] else None))]
                 for key, label in labels.items()]
        table = LongTable(rows, colWidths=[200, 40, 100, 45, 140], repeatRows=1)
        table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                                   ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8edf2")),
                                   ("GRID", (0, 0), (-1, -1), .3, colors.lightgrey)]))
        story.append(table)
    # Landscape keeps explicit unknown values legible without converting them to zero.
    SimpleDocTemplate(path if hasattr(path, "write") else str(path), pagesize=(A4[1], A4[0]), leftMargin=30, rightMargin=30,
                      topMargin=25, bottomMargin=25).build(story)


def write_management_pdf(path, items, font, bold):
    style = ParagraphStyle("management", fontName=font, fontSize=9, leading=11,
                           splitLongWords=False)
    header_style = ParagraphStyle("management-header", parent=style, fontName=bold)
    heading = ParagraphStyle("management-heading", parent=style, fontName=bold, fontSize=13, leading=16, keepWithNext=True)
    def p(text):
        return Paragraph(escape(str(text)), style)
    def header_cell(text):
        return Paragraph(escape(text).replace("\n", "<br/>"), header_style)
    sources = items
    items = [payable_report(r) for r in sources]
    report = items[0]
    has_overtime = any(sum(r.get("overtime", {}).values()) for r in items)
    absences = [ABSENCE_START+i for i, key in enumerate(ABSENCE_KEYS)
                if any(r["absence"].get(key, 0) for r in items)]
    # The breakdown below still lists overtime when all the absence columns are needed.
    columns = [*range(11), *([-1] if has_overtime and len(absences) < 4 else []), *absences]
    headers = ["Övertid,\nч" if i == -1 else MANAGEMENT_HEADERS[i] for i in columns]
    if len(absences) < 4:
        headers[3] = ordinary_header(items)
    rows = [[header_cell(header) for header in headers]]
    entries = [*items, summary_total(items)]
    values = [summary_values(entry) for entry in entries]
    for entry, row in zip(entries, values):
        overtime = "—" if entry.get("payable_unresolved") else f"{sum(entry.get('overtime', {}).values()):g}"
        rows.append([p(overtime if i == -1 else row[i]) for i in columns])
    margin = 12
    width = A4[1]-2*margin-12  # The document frame adds six points on each side.
    widths = [max(stringWidth(word, bold, 9) for word in header.split())+8.01 for header in headers]
    for column in (1, 9):
        widths[column] = max(widths[column], max(stringWidth(word, font, 9)
                             for row in values for word in row[column].split())+8)
    # Give names room to wrap at a space before widening supplementary-hour columns.
    widths[0] += min(90-widths[0], max(0, width-sum(widths)))
    preferred = [max(120 if i == 0 else 60 if i == 1 else 80 if i == 9 else 0,
                     max(stringWidth(line, bold, 9) for line in header.splitlines())+8)
                 for i, header in zip(columns, headers)]
    growth = [max(0, target-minimum) for target, minimum in zip(preferred, widths)]
    available = width-sum(widths)
    scale = min(1, max(0, available)/sum(growth)) if sum(growth) else 0
    widths = [minimum+delta*scale for minimum, delta in zip(widths, growth)]
    widths[0] += max(0, width-sum(widths))
    table = LongTable(rows, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8edf2")),
                               ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#e8edf2")),
                               ("FONTNAME", (0, -1), (-1, -1), bold),
                               ("GRID", (0, 0), (-1, -1), .3, colors.lightgrey),
                               ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 4),
                               ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                               ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]))
    story = [report_heading(Paragraph("Зарплата за период — сводка", heading)),
             p(f"{report['date_from']} — {report['date_to']} · Всего отработано: {entries[-1]['worked']:g} ч"),
             p(management.NOTICE),
             p(norm_description(report) + ". Сверх нормы — часы сверх нормы выбранного периода."),
             *[p(note) for note in schedule_notes(items)],
             p("OB · " + "   |   ".join(h.replace(", ч", "").replace("\n", " ") for h in MANAGEMENT_HEADERS[4:8])),
             p("Сверхурочные · " + "   |   ".join(h.replace(", ч", "").replace("\n", " ") for h in MANAGEMENT_HEADERS[11:15])),
             Spacer(1, 5), table, Spacer(1, 5), p("OB и Övertid входят в отработанные часы и не складываются за один час. "
             "Privat — без доплат. Официальное начисление — Fortnox."),
             p("Övertid в будни — дополнительные интервалы при отработанном обычном дне по графику. "
               "Расчёт по предоставленной памятке; актуальность соглашения отдельно не проверена.")]
    if any(r["absence"].get(UNPAID_LEAVE, 0) for r in items):
        story.append(p("За свой счёт · P1003 · Obetald ledighet. Оплата за эти часы — 0 SEK."))
    if has_overtime:
        ot_rows = [[header_cell("Сотрудник"), *[header_cell(label) for label in MANAGEMENT_HEADERS[11:15]]]]
        for entry, row in zip(entries, values):
            ot_rows.append([p(entry["employee"]), *[p(value) for value in row[11:15]]])
        ot_table = LongTable(ot_rows, colWidths=[width*.36, *[width*.16]*4], repeatRows=1)
        ot_table.setStyle(TableStyle([("VALIGN", (0,0), (-1,-1), "TOP"),
            ("GRID", (0,0), (-1,-1), .3, colors.lightgrey),
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#e8edf2")),
            ("TOPPADDING", (0,0), (-1,-1), 7), ("BOTTOMPADDING", (0,0), (-1,-1), 7)]))
        story.extend([Spacer(1, 10), Paragraph("Сверхурочные — часть общего времени", heading), ot_table])
    decisions = [(r, lines) for r in sources if (lines := decision_lines(r))]
    if decisions:
        story.extend([Spacer(1, 10), Paragraph("Подготовка часов для Fortnox", heading),
                      p("В сводке показаны часы и суммы к оплате с учётом сохранённых решений.")])
        for r, lines in decisions:
            story.extend([header_cell(f"{r['employee']} · Отработано {r['worked']:g} ч"), *[p(line) for line in lines]])
    warnings = []
    if any(r["categories"]["unknown"] for r in items):
        hours = sum(r["categories"]["unknown"] for r in items)
        base_only = sum(r["categories"]["unknown"] for r in items if r["rate"] is not None)
        if base_only:
            warnings.append(f"{base_only:g} ч — OB не определён, учтена только базовая оплата.")
        warnings.append(f"Предварительно, без OB за {hours:g} ч; нет точных временных данных. "
                        "Распределение по сотрудникам — в колонке «OB не определён».")
    if any(r["total"] is None and not r.get("payable_unresolved") for r in items):
        warnings.append("«Не определено»: не задана базовая зарплатная ставка; выгружены часы без суммы.")
    overrides = [f"{r['employee']}: {r['norm']:g} ч" for r in items if r["norm_override"]]
    if overrides:
        warnings.append("Индивидуальная норма: " + "; ".join(overrides))
    if any("Зона" in w for r in items for l in r["lines"] for w in l["warnings"]):
        warnings.append("Зона объекта не подтверждена; разбивка по местному времени предварительная.")
    story.extend(p(warning) for warning in warnings)
    SimpleDocTemplate(path if hasattr(path, "write") else str(path), pagesize=(A4[1], A4[0]),
                      leftMargin=margin, rightMargin=margin, topMargin=18, bottomMargin=18).build(story)


def export_issues(items):
    issues = []
    for report in items:
        employee = report["employee"]
        if report.get("mode") == "management":
            for line in report["lines"]:
                issues.extend(f"{employee} · {line['date']} · {line['object_name']} · запись {line['sync_id']}: {w}"
                              for w in line["warnings"])
            continue
        if report["status"] == "overlap":
            issues.append(f"{employee}: выберите точные границы сохранённого зарплатного периода.")
        elif report["status"] == "draft":
            issues.append(f"{employee}: расчёт за {report['date_from']} — {report['date_to']} не подтверждён.")
        if report.get("source_changed"):
            issues.append(f"{employee}: смены изменились; показана сохранённая версия, нужна отдельная корректировка.")
        for line in report["lines"]:
            source = line["source"]
            prefix = f"{employee} · {source['date']} · {source['object_name']} · запись {line['sync_id']}"
            issues.extend(f"{prefix}: {warning}" for warning in line["warnings"])
    return list(dict.fromkeys(issues))


def include_receipts(window):
    checkbox = getattr(window, "sal_include_receipts", None)
    return checkbox is not None and checkbox.isChecked()


def receipt_attachment(window, app):
    if not include_receipts(window):
        return b""
    import requests
    from sync_dataset import HEADER, require_response_dataset
    token = None if app.ISOLATED_CANDIDATE else app.desktop_auth.current_token()
    if not token:
        raise ValueError("Для получения чеков войдите в рабочий профиль. Для отчёта только по часам снимите галочку чеков.")
    headers = {"Authorization": f"Bearer {token}"}
    expected = app.sync_headers().get(HEADER)
    if expected:
        headers[HEADER] = expected
    params = {"start": window.sal_date_from.text(), "end": window.sal_date_to.text(),
              "employee": window.sal_employee_filter.currentData() or ""}

    def fetch(_update):
        response = requests.get(app.CLOUD_URL.rstrip("/") + "/api/employee-outlays/report",
                                headers=headers, params=params, timeout=(5, 65), allow_redirects=False)
        require_response_dataset(response, expected)
        if response.status_code == 204:
            return b""
        if response.status_code != 200 or not response.content.startswith(b"%PDF-"):
            raise ValueError(f"Сервер не предоставил ведомость чеков (HTTP {response.status_code}).")
        return response.content

    result = []
    loop = QEventLoop()
    def done(_, data, error):
        result.append((data, error))
        loop.quit()
    task = app.ObjectPackageTask(0, fetch)
    task.signals.completed.connect(done)
    progress = QProgressDialog("Получаем подтверждённые чеки…", "", 0, 0, window)
    progress.setCancelButton(None)
    progress.setWindowModality(Qt.WindowModality.ApplicationModal)
    progress.show()
    QThreadPool.globalInstance().start(task)
    loop.exec()
    progress.close()
    data, error = result[0]
    if error:
        raise ValueError(f"Не удалось проверить возмещения. {error}\nДля отчёта только по часам снимите галочку чеков.")
    return data


def save_payroll_pdf(path, salary, receipts):
    from pypdf import PdfWriter
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        target = Path(folder) / "report.pdf"
        if salary and receipts:
            with PdfWriter() as writer:
                writer.append(BytesIO(salary))
                writer.append(BytesIO(receipts))
                writer.write(target)
        else:
            target.write_bytes(salary or receipts)
        target.replace(path)


def write_payroll_package(path, items, app, receipts):
    salary = BytesIO()
    if items:
        write_pdf(salary, items, app.DEFAULT_FONT, app.DEFAULT_FONT_BOLD)
    save_payroll_pdf(path, salary.getvalue(), receipts)


def preview(window, app, *, enable_mail=False):
    try:
        items = selected_reports(window, app)
        receipts = receipt_attachment(window, app)
        if not items and not receipts:
            QMessageBox.warning(window, "Предпросмотр PDF", "Нет данных для выбранного периода.")
            return
        filename = f"{'Timmar' if management_mode(window) else 'Loneunderlag'}_{window.sal_date_from.text()}_till_{window.sal_date_to.text()}.pdf"
        from payroll_preview import open_preview
        with tempfile.TemporaryDirectory(prefix="SmartReport-payroll-preview-") as folder:
            path = Path(folder)/filename
            write_payroll_package(path, items, app, receipts)
            logger.info("Salary PDF preview generated: %s; employees=%d", path, len(items))
            period = f"{window.sal_date_from.text()} – {window.sal_date_to.text()}"

            def send(dialog):
                from accountant_mail_ui import compose
                try:
                    if include_receipts(window) and receipt_attachment(window, app) != receipts:
                        raise ValueError("Список возмещений изменился. Откройте предпросмотр заново перед отправкой.")
                    compose(dialog, None, period, path, app)
                except (ValueError, RuntimeError, OSError, sqlite3.Error) as error:
                    QMessageBox.warning(dialog, "Отправка бухгалтеру", str(error))

            open_preview(path, (Path(app.REPORTS_DIR)/filename).resolve(), window,
                         send_to_accountant=send if enable_mail else None)
    except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error, LayoutError) as error:
        logger.exception("Salary PDF preview failed")
        QMessageBox.critical(window, "Ошибка предпросмотра PDF",
                             f"Не удалось открыть зарплатный PDF:\n{error}\n"
                             "Подтверждать ставки, закрывать период или отмечать выплату не нужно. «Баланс» не изменён.")


def export(window, app):
    path = None
    try:
        items = selected_reports(window, app)
        receipts = receipt_attachment(window, app)
        if not items and not receipts:
            QMessageBox.warning(window, "Löneunderlag", "Нет данных для выбранного периода.")
            return
        issues = export_issues(items)
        filename = f"{'Timmar' if management_mode(window) else 'Loneunderlag'}_{window.sal_date_from.text()}_till_{window.sal_date_to.text()}.pdf"
        suggested = (Path(app.REPORTS_DIR) / filename).resolve()
        title = "Сохранить предварительный расчёт зарплаты" if issues else "Сохранить расчёт зарплаты"
        selected, _ = QFileDialog.getSaveFileName(window, title, str(suggested), "PDF (*.pdf)")
        if not selected:
            logger.info("Salary PDF export cancelled for %s — %s",
                        window.sal_date_from.text(), window.sal_date_to.text())
            return
        path = Path(selected).resolve()
        if not path.suffix:
            path = path.with_suffix(".pdf")
        path.parent.mkdir(parents=True, exist_ok=True)
        write_payroll_package(path, items, app, receipts)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error, LayoutError) as error:
        logger.exception("Salary PDF export failed; destination=%s", path)
        QMessageBox.critical(window, "Ошибка экспорта зарплаты",
                             f"Не удалось сформировать PDF.\n{error}\n" +
                             (f"Файл: {path}\n" if path else "") +
                             "Выплату отмечать не нужно. «Баланс» не изменён.")
        return
    logger.info("Salary PDF saved: %s; preliminary=%s; employees=%d", path, bool(issues), len(items))
    message = f"PDF сохранён:\n{path}"
    if management_mode(window):
        message += f"\n\n{management.NOTICE}. Официальное начисление — в Fortnox."
    if issues:
        message += ("\n\nЭкспорт разрешён без подтверждения выплаты.\n"
                    "Уточнения (не блокируют экспорт часов):\n" + "\n".join(issues))
    message += "\n\n«Баланс» и отметки выплаты не изменены."
    QMessageBox.information(window, "Зарплата — PDF сохранён", message)
