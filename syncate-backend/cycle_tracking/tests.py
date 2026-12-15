from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from .models import CycleProfile, PeriodLog
from .services import build_calendar_for_user, build_dashboard_for_user, calculate_cycle_dashboard


class CycleCalendarLogicTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="calendar-user")
        self.profile = CycleProfile.objects.create(
            user=self.user,
            cycle_length_days=28,
            cycle_length_confidence=CycleProfile.EstimateConfidence.EXACT,
            period_length_days=5,
            period_length_confidence=CycleProfile.EstimateConfidence.EXACT,
        )

    def calendar_day(self, value: str):
        year = int(value[:4])
        calendar = build_calendar_for_user(self.user, year)
        return next(day for day in calendar["days"] if day["date"] == value)

    def test_early_actual_period_replaces_old_estimated_period_anchor(self):
        PeriodLog.objects.create(
            user=self.user,
            start_date=date(2026, 8, 8),
            end_date=date(2026, 8, 12),
        )

        # Before the correction, Sep 5 is cycle day 1 from the Aug 8 anchor.
        before = self.calendar_day("2026-09-05")
        self.assertEqual(before["phase"], "menstrual")
        self.assertEqual(before["source"], "estimated")

        # The user actually starts on Aug 29, earlier than the Sep 5 estimate.
        PeriodLog.objects.create(
            user=self.user,
            start_date=date(2026, 8, 29),
        )

        self.assertEqual(self.calendar_day("2026-08-29")["source"], "logged")

        # The usual 5-day duration is estimated from the new real start.
        for value in ("2026-08-30", "2026-08-31", "2026-09-01", "2026-09-02"):
            day = self.calendar_day(value)
            self.assertEqual(day["phase"], "menstrual")
            self.assertEqual(day["source"], "estimated")

        # The old Sep 5 menstrual estimate is gone because Aug 29 is now
        # the governing cycle anchor.
        after = self.calendar_day("2026-09-05")
        self.assertNotEqual(after["phase"], "menstrual")
        self.assertEqual(after["source"], "estimated")

    def test_extending_same_period_does_not_restart_another_five_day_window(self):
        period = PeriodLog.objects.create(
            user=self.user,
            start_date=date(2026, 8, 29),
        )

        # The user is still bleeding Sep 3, so the same row gets an end date.
        period.end_date = date(2026, 9, 3)
        period.save()

        sep_3 = self.calendar_day("2026-09-03")
        self.assertEqual(sep_3["phase"], "menstrual")
        self.assertEqual(sep_3["source"], "logged")

        # Critically, Sep 3 did not become a NEW cycle start. Sep 4 therefore
        # follows the Aug 29 cycle rather than receiving another 5-day block.
        sep_4 = self.calendar_day("2026-09-04")
        self.assertNotEqual(sep_4["phase"], "menstrual")
        self.assertEqual(sep_4["source"], "estimated")
        self.assertEqual(PeriodLog.objects.filter(user=self.user).count(), 1)

    def test_calendar_uses_saved_period_duration_instead_of_hard_coded_five_days(self):
        self.profile.period_length_days = 7
        self.profile.save()

        PeriodLog.objects.create(
            user=self.user,
            start_date=date(2026, 8, 29),
        )

        sep_4 = self.calendar_day("2026-09-04")
        self.assertEqual(sep_4["phase"], "menstrual")
        self.assertEqual(sep_4["source"], "estimated")

        sep_5 = self.calendar_day("2026-09-05")
        self.assertNotEqual(sep_5["phase"], "menstrual")

    def test_dashboard_phase_uses_saved_period_duration_too(self):
        dashboard = calculate_cycle_dashboard(
            last_period_start_date=date(2026, 8, 29),
            cycle_length=28,
            period_length=7,
            today=date(2026, 9, 4),
        )

        self.assertEqual(dashboard["cycle_day"], 7)
        self.assertEqual(dashboard["phase"]["key"], "menstrual")


class PeriodCorrectionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="period-correction")
        CycleProfile.objects.create(user=self.user, cycle_length_days=28, period_length_days=5)

    def log(self, start, end=None):
        return PeriodLog.objects.create(user=self.user, start_date=start, end_date=end)

    def menstrual_days(self, start, count):
        end = start + timedelta(days=count)
        return [
            (day["date"], day["source"])
            for year in range(start.year, end.year + 1)
            for day in build_calendar_for_user(self.user, year)["days"]
            if start.isoformat() <= day["date"] < end.isoformat()
            and day["phase"] == "menstrual"
        ]

    def test_saved_correction_removes_both_estimated_edges(self):
        self.log(date(2026, 11, 12))
        period = self.log(date(2026, 12, 10), date(2026, 12, 15))
        period.start_date = date(2026, 12, 12)
        period.save()
        self.assertEqual(self.menstrual_days(date(2026, 12, 9), 10), [
            (f"2026-12-{day}", "logged") for day in range(12, 16)
        ])
        self.assertEqual(self.menstrual_days(date(2027, 1, 7), 8), [
            (date(2027, 1, day).isoformat(), "estimated") for day in range(9, 14)
        ])

    def test_five_day_delay_replaces_whole_predicted_window(self):
        self.log(date(2025, 11, 12))
        self.log(date(2025, 12, 15), date(2025, 12, 19))
        self.assertEqual(self.menstrual_days(date(2025, 12, 10), 11), [
            (f"2025-12-{day}", "logged") for day in range(15, 20)
        ])

    def test_delayed_start_only_across_month_keeps_usual_duration(self):
        self.log(date(2025, 1, 2))
        self.log(date(2025, 2, 1))
        self.assertEqual(self.menstrual_days(date(2025, 1, 30), 8), [
            ("2025-02-01", "logged"),
            *[(f"2025-02-0{day}", "estimated") for day in range(2, 6)],
        ])

    def test_january_confirmation_replaces_december_prediction(self):
        self.log(date(2024, 12, 2))
        self.log(date(2025, 1, 2), date(2025, 1, 2))
        self.assertEqual(self.menstrual_days(date(2024, 12, 30), 9),
                         [("2025-01-02", "logged")])

    def test_skipped_cycle_keeps_intervening_window_and_real_history(self):
        self.log(date(2025, 1, 1), date(2025, 1, 2))
        self.log(date(2025, 2, 28))
        self.log(date(2025, 3, 25))
        self.assertEqual(self.menstrual_days(date(2025, 1, 1), 2),
                         [("2025-01-01", "logged"), ("2025-01-02", "logged")])
        self.assertEqual(len(self.menstrual_days(date(2025, 1, 29), 5)), 5)
        self.assertEqual(self.menstrual_days(date(2025, 2, 26), 2), [])
        self.assertEqual(self.menstrual_days(date(2025, 3, 25), 1),
                         [("2025-03-25", "logged")])

    def test_distant_confirmation_preserves_unrelated_estimate(self):
        self.log(date(2025, 1, 1))
        self.log(date(2025, 2, 16))
        self.assertEqual(len(self.menstrual_days(date(2025, 1, 29), 5)), 5)

    def test_dashboard_and_calendar_agree_after_short_end_and_next_cycle(self):
        self.log(date(2025, 1, 1), date(2025, 1, 3))
        for day, expected in [(4, "follicular"), (29, "menstrual")]:
            today = date(2025, 1, day)
            with patch("cycle_tracking.services.timezone.localdate", return_value=today):
                dashboard = build_dashboard_for_user(self.user)
            self.assertEqual(dashboard["phase"]["key"], expected)
            self.assertEqual(bool(self.menstrual_days(today, 1)), expected == "menstrual")

    def test_dashboard_honors_extended_logged_range(self):
        self.log(date(2025, 1, 1), date(2025, 1, 8))
        with patch("cycle_tracking.services.timezone.localdate", return_value=date(2025, 1, 8)):
            self.assertEqual(build_dashboard_for_user(self.user)["phase"]["key"], "menstrual")
        self.assertEqual(self.menstrual_days(date(2025, 1, 8), 2), [("2025-01-08", "logged")])
