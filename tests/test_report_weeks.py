import unittest
from datetime import date, datetime

from report_weeks import period_text, swedish_weeks, with_weeks


class SwedishReportWeekTests(unittest.TestCase):
    def test_inclusive_period(self):
        self.assertEqual(period_text("2026-12-14", "2026-12-20"),
                         "Period: 2026-12-14 – 2026-12-20 | Vecka 51")
        self.assertEqual(swedish_weeks(date(2026, 12, 13), datetime(2026, 12, 14)), "Veckor 50–51")
        self.assertEqual(swedish_weeks("2026-12-14", "2026-12-14"), "Vecka 51")

    def test_calendar_and_week_years(self):
        self.assertEqual(swedish_weeks("2024-12-30", "2025-01-05"), "Vecka 1")
        self.assertEqual(swedish_weeks("2026-12-28", "2027-01-03"), "Vecka 53")
        self.assertEqual(swedish_weeks("2026-12-21", "2027-01-03"), "Veckor 52–53")
        self.assertEqual(swedish_weeks("2026-12-28", "2027-01-10"), "Vecka 53 (2026) – vecka 1 (2027)")
        self.assertEqual(swedish_weeks("2025-01-01", "2026-01-01"), "Vecka 1 (2025) – vecka 1 (2026)")

    def test_no_invented_weeks(self):
        for start, end in [(None, None), ("", "2026-10-25"), ("bad", "2026-01-01"),
                           ("2026-11-21", "2026-11-20")]:
            self.assertEqual(with_weeks("Hela projektet", start, end), "Hela projektet")
