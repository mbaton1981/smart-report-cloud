"""Daily SmartReport facts for payroll reconciliation, independent of Fortnox codes."""
from collections import defaultdict
from datetime import date, timedelta

import payroll_auto as automatic
from service_categories import ABSENCE_TYPES


def employee_sheet(report, settings, holidays, employee_id, payable):
    entries = defaultdict(list)
    warnings = defaultdict(set)
    for line in report["lines"]:
        for segment in line["segments"]:
            day = segment["date"]
            entries[day].append({
                "shift_id": line["sync_id"], "shift_date": line["date"], "category": segment["category"],
                "hours": segment["hours"], "start": segment.get("start_time"),
                "end": segment.get("end_time"), "object": line["object_name"],
                "company": line["company"],
            })
            warnings[day].update(line["warnings"])

    days = []
    current = date.fromisoformat(report["date_from"])
    last = date.fromisoformat(report["date_to"])
    holiday_dates = {d for year in range(current.year, last.year + 1) for d in holidays(year)}
    while current <= last:
        day = current.isoformat()
        schedule = automatic.schedule_for(settings, report["employee"], day)
        scheduled = current.weekday() in schedule["days"] and current not in holiday_dates
        planned = len(automatic.schedule_minutes(schedule)) / 60 if scheduled else 0
        segments = entries[day]
        worked = round(sum(s["hours"] for s in segments if s["category"] not in ABSENCE_TYPES), 6)
        absence = round(sum(s["hours"] for s in segments if s["category"] in ABSENCE_TYPES), 6)
        issues = sorted(warnings[day])
        missing = round(max(0, planned - worked - absence), 6)
        if missing:
            issues.append(f"Уточнить {missing:g} ч по графику" if segments else "По графику рабочий день, записей нет")
        if absence and worked + absence > planned + 0.00001:
            issues.append("Сверить часы отсутствия с графиком и работой")
        if any(s["category"] == "unknown" for s in segments):
            issues.append("Не определён вид часов")
        status = "review" if issues else "recorded" if segments else "off_schedule"
        days.append(dict(date=day, status=status, scheduled_hours=round(planned, 6), worked_hours=worked,
                         absence_hours=absence, unexplained_hours=missing,
                         schedule=schedule if scheduled else None, segments=segments, issues=issues))
        current += timedelta(days=1)

    def transfer(record):
        return {key: record.get(key) for key in ("start", "end", "target", "moved")} | {
            "destination": "bonus" if "bonus" in record else "payroll"}

    return dict(employee=report["employee"], smartreport_employee_id=employee_id, days=days,
                worked_hours=round(report["worked"], 6), period_norm_hours=report["norm"],
                period_issues=report["decision_warnings"],
                payable_by_category=None if report["decision_warnings"] else
                dict(payable["categories"], **payable["overtime"]),
                outgoing=transfer(report["decision"]) if report["decision"] else None,
                incoming=[transfer(r) for r in report["incoming"]])
