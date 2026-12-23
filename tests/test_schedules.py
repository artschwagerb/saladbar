from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from unittest import skipUnless
from unittest.mock import patch

from celery import Celery
from django.test import SimpleTestCase, override_settings
from django_celery_beat.models import (
    ClockedSchedule, CrontabSchedule, IntervalSchedule, PeriodicTask, SolarSchedule,
)

from saladbar.schedules import next_due, schedule_window
from saladbar.views import _get_periodic_health, _get_stale_tasks

UTC = timezone.utc


def utc(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


@override_settings(USE_TZ=True, TIME_ZONE="UTC")
class ScheduleHealthTests(SimpleTestCase):
    def setUp(self):
        app = Celery("schedule-tests", set_as_current=False)
        app.conf.timezone = "UTC"
        patcher = patch("saladbar.schedules.get_celery_app", return_value=app)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(app.close)

    def task(self, **kwargs):
        # Use actual Beat models/schedule objects, with no database writes.
        return PeriodicTask(name="Scheduled job", task="app.job", **kwargs)

    def cron(self, **kwargs):
        return CrontabSchedule(pk=1, timezone="UTC", **kwargs)

    def test_weekly_task_is_healthy_between_runs(self):
        task = self.task(crontab=self.cron(minute="0", hour="9", day_of_week="mon"),
                         last_run_at=utc(2026, 9, 14, 9))
        now = utc(2026, 9, 20, 12)
        window = schedule_window(task, now)
        self.assertEqual(window.previous, utc(2026, 9, 14, 9))
        self.assertEqual(window.due, utc(2026, 9, 21, 9))
        self.assertEqual(_get_stale_tasks([task], now), [])
        self.assertEqual(_get_periodic_health([task], now), (1, 0, 0))

    def test_calendar_fields_and_ranges_use_beat_semantics(self):
        cases = [
            ({"minute": "0", "hour": "9", "day_of_month": "1"},
             utc(2026, 1, 1, 9), utc(2026, 2, 1, 9)),
            ({"minute": "0", "hour": "9", "day_of_month": "1", "month_of_year": "1,7"},
             utc(2026, 7, 1, 9), utc(2027, 1, 1, 9)),
            ({"minute": "0", "hour": "9", "day_of_month": "29", "month_of_year": "2"},
             utc(2024, 2, 29, 9), utc(2028, 2, 29, 9)),
            ({"minute": "0-30/10", "hour": "9-17", "day_of_week": "mon-fri"},
             utc(2026, 9, 18, 17, 30), utc(2026, 9, 21, 9)),
            # Keep all cron restrictions, including weekday + month day.
            ({"minute": "0", "hour": "9", "day_of_month": "1", "day_of_week": "mon"},
             utc(2026, 6, 1, 9), utc(2027, 2, 1, 9)),
        ]
        for fields, last_run, due in cases:
            with self.subTest(fields=fields):
                task = self.task(crontab=self.cron(**fields), last_run_at=last_run)
                window = schedule_window(task, last_run + timedelta(days=1))
                self.assertEqual(window.previous, last_run)
                self.assertEqual(window.due, due)
                self.assertEqual(_get_periodic_health([task], due - timedelta(minutes=1)), (1, 0, 0))

    def test_timezone_and_dst_keep_local_schedule_time(self):
        cron = CrontabSchedule(pk=1, minute="0", hour="9", timezone="America/New_York")
        for last_run, due in [
            (utc(2026, 3, 7, 14), utc(2026, 3, 8, 13)),
            (utc(2026, 10, 31, 13), utc(2026, 11, 1, 14)),
        ]:
            with self.subTest(last_run=last_run):
                task = self.task(crontab=cron, last_run_at=last_run)
                window = schedule_window(task, due)
                self.assertEqual(window.previous, last_run)
                self.assertEqual(window.due, due)

    def test_delayed_dispatch_does_not_change_calendar_due_time(self):
        task = self.task(crontab=self.cron(minute="0", hour="9", day_of_week="mon"),
                         last_run_at=utc(2026, 9, 14, 10))
        window = schedule_window(task, utc(2026, 9, 20))
        self.assertEqual(window.previous, utc(2026, 9, 14, 9))
        self.assertEqual(window.due, utc(2026, 9, 21, 9))

    def test_old_last_run_does_not_skip_same_day_occurrences(self):
        task = self.task(crontab=self.cron(minute="*/5", hour="*"),
                         last_run_at=utc(2026, 9, 1, 9, 10))
        window = schedule_window(task, utc(2026, 9, 20))
        self.assertEqual(window.due, utc(2026, 9, 1, 9, 15))

    def test_grace_multipliers_apply_to_actual_weekly_spacing(self):
        task = self.task(crontab=self.cron(minute="0", hour="9", day_of_week="mon"),
                         last_run_at=utc(2026, 9, 7, 9))
        now = utc(2026, 9, 22, 10)
        self.assertEqual(_get_periodic_health([task], now), (0, 1, 0))
        self.assertEqual(_get_stale_tasks([task], now)[0]["reason"], "Overdue")
        with override_settings(SALADBAR_STALE_MULTIPLIER=3):
            self.assertEqual(_get_stale_tasks([task], now), [])

    def test_interval_units_and_grace(self):
        last_run = utc(2026, 9, 20, 9)
        for period, every, delta in [
            ("microseconds", 500000, timedelta(microseconds=500000)),
            ("minutes", 5, timedelta(minutes=5)),
            ("hours", 1, timedelta(hours=1)),
            ("days", 7, timedelta(days=7)),
        ]:
            with self.subTest(period=period):
                task = self.task(interval=IntervalSchedule(pk=1, every=every, period=period), last_run_at=last_run)
                window = schedule_window(task, last_run)
                self.assertEqual(window.due, last_run + delta)
                self.assertEqual(_get_stale_tasks([task], last_run + delta), [])
                self.assertEqual(len(_get_stale_tasks([task], last_run + delta * 3)), 1)

    def test_never_run_waits_for_its_first_due_window(self):
        task = self.task(crontab=self.cron(minute="0", hour="9", day_of_week="mon"),
                         date_changed=utc(2026, 9, 15))
        self.assertEqual(_get_stale_tasks([task], utc(2026, 9, 20)), [])
        self.assertEqual(_get_periodic_health([task], utc(2026, 9, 20)), (1, 0, 0))
        self.assertEqual(_get_stale_tasks([task], utc(2026, 9, 29))[0]["reason"], "Never executed")
        self.assertEqual(_get_periodic_health([task], utc(2026, 9, 29)), (0, 0, 1))

    def test_clocked_task_before_due_overdue_and_completed(self):
        due = utc(2026, 9, 21, 9)
        task = self.task(clocked=ClockedSchedule(pk=1, clocked_time=due), one_off=True,
                         date_changed=utc(2026, 8, 1))
        self.assertEqual(_get_periodic_health([task], due - timedelta(minutes=1)), (1, 0, 0))
        self.assertEqual(_get_stale_tasks([task], due - timedelta(minutes=1)), [])
        self.assertEqual(_get_periodic_health([task], due + timedelta(minutes=1)), (0, 0, 1))
        self.assertEqual(len(_get_stale_tasks([task], due + timedelta(minutes=1))), 1)
        task.total_run_count = 1
        self.assertIsNone(schedule_window(task, due + timedelta(days=2)))

    def test_inactive_schedules_are_not_reported_as_stale(self):
        now = utc(2026, 9, 20)
        for extra in [
            {"enabled": False}, {"start_time": now + timedelta(days=1)},
            {"expires": now - timedelta(days=1)}, {"one_off": True, "total_run_count": 1},
        ]:
            with self.subTest(extra=extra):
                task = self.task(interval=IntervalSchedule(pk=1, every=1, period="hours"),
                                 last_run_at=now - timedelta(days=30), **extra)
                self.assertEqual(_get_stale_tasks([task], now), [])
                self.assertEqual(_get_periodic_health([task], now), (0, 0, 0))

    def test_invalid_schedule_is_unknown_and_read_only(self):
        task = self.task(crontab=self.cron(minute="invalid", hour="9"))
        with self.assertLogs("saladbar", level="WARNING"), patch.object(task, "save") as save:
            self.assertIsNone(schedule_window(task, utc(2026, 9, 20)))
        save.assert_not_called()
        self.assertTrue(task.enabled)

    @override_settings(USE_TZ=False)
    def test_naive_datetimes_follow_beats_utc_convention(self):
        last_run = datetime(2026, 9, 20, 9)
        task = self.task(interval=IntervalSchedule(pk=1, every=1, period="hours"), last_run_at=last_run)
        self.assertEqual(_get_periodic_health([task], last_run + timedelta(minutes=30)), (1, 0, 0))
        self.assertEqual(len(_get_stale_tasks([task], last_run + timedelta(hours=3))), 1)

    def test_start_time_prevents_alerts_from_before_task_was_scheduled_to_start(self):
        start = utc(2026, 9, 21, 9)
        task = self.task(crontab=self.cron(minute="0", hour="9", day_of_week="mon"),
                         last_run_at=utc(2026, 8, 3, 9), start_time=start)
        window = schedule_window(task, start + timedelta(minutes=1))
        self.assertEqual(window.due, start)
        self.assertEqual(_get_stale_tasks([task], start + timedelta(minutes=1)), [])

    def test_first_interval_run_can_be_due_at_start_time(self):
        start = utc(2026, 9, 21, 9)
        task = self.task(interval=IntervalSchedule(pk=1, every=1, period="hours"),
                         date_changed=start - timedelta(days=1), start_time=start)
        self.assertEqual(schedule_window(task, start).due, start)

    @skipUnless(find_spec("ephem"), "Celery solar schedules require the optional ephem package")
    def test_solar_schedule_uses_actual_sunrise(self):
        solar = SolarSchedule(pk=1, event="sunrise", latitude=40.7128, longitude=-74.0060)
        last_run = next_due(solar.schedule, utc(2026, 9, 18))
        task = self.task(solar=solar, last_run_at=last_run + timedelta(seconds=1))
        now = utc(2026, 9, 19, 8)
        window = schedule_window(task, now)
        self.assertIsNotNone(window)
        self.assertLess(abs((window.previous - last_run).total_seconds()), 1)
        self.assertGreater(window.due, now)
        self.assertEqual(window.due.date(), now.date())
        self.assertEqual(_get_stale_tasks([task], now), [])
        self.assertEqual(_get_periodic_health([task], now), (1, 0, 0))
