from datetime import datetime, timezone as dt_timezone
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.utils import timezone
from django_celery_beat.models import CrontabSchedule, PeriodicTask

import saladbar.views as views_module
from saladbar.views import (
    _expand_crontab,
    _get_error_groups,
    _get_redis_client,
    _parse_cron_field,
    _parse_schedule_timeline,
)

UTC = dt_timezone.utc


class ParseCronFieldTests(TestCase):
    def test_wildcard(self):
        self.assertEqual(_parse_cron_field("*", 60), list(range(60)))

    def test_single_value(self):
        self.assertEqual(_parse_cron_field("5", 60), [5])

    def test_comma_separated(self):
        self.assertEqual(_parse_cron_field("1,15,30", 60), [1, 15, 30])

    def test_range(self):
        self.assertEqual(_parse_cron_field("1-5", 24), [1, 2, 3, 4, 5])

    def test_step(self):
        self.assertEqual(_parse_cron_field("*/5", 60), [0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55])

    def test_step_with_base(self):
        self.assertEqual(_parse_cron_field("10/15", 60), [10, 25, 40, 55])

    def test_range_with_step(self):
        self.assertEqual(
            _parse_cron_field("3-59/5", 60),
            [3, 8, 13, 18, 23, 28, 33, 38, 43, 48, 53, 58],
        )

    def test_range_with_step_stops_at_range_end(self):
        self.assertEqual(_parse_cron_field("3-17/5", 60), [3, 8, 13])

    def test_zero(self):
        self.assertEqual(_parse_cron_field("0", 60), [0])

    def test_step_hours(self):
        self.assertEqual(_parse_cron_field("*/6", 24), [0, 6, 12, 18])

    # -- Bounds validation tests --

    def test_out_of_range_single_value(self):
        """A value >= max_val should be dropped."""
        self.assertEqual(_parse_cron_field("90", 24), [])

    def test_out_of_range_large_step(self):
        """*/500 with max_val=60 should return only [0]."""
        self.assertEqual(_parse_cron_field("*/500", 60), [0])

    def test_range_partially_out_of_bounds(self):
        """25-30 with max_val=24 should return only values < 24."""
        self.assertEqual(_parse_cron_field("22-30", 24), [22, 23])

    def test_negative_value_dropped(self):
        """Negative values should be dropped."""
        self.assertEqual(_parse_cron_field("-1", 60), [])

    def test_comma_with_mixed_valid_invalid(self):
        """Valid and invalid values in a comma list; only valid ones kept."""
        self.assertEqual(_parse_cron_field("5,70,10", 60), [5, 10])

    def test_zero_step_skipped(self):
        """A step of 0 should not cause an infinite loop."""
        self.assertEqual(_parse_cron_field("*/0", 60), [])

    def test_valid_inputs_unchanged(self):
        """Existing valid inputs should not be affected by bounds checking."""
        self.assertEqual(_parse_cron_field("0", 60), [0])
        self.assertEqual(_parse_cron_field("59", 60), [59])
        self.assertEqual(_parse_cron_field("0-23", 24), list(range(24)))
        self.assertEqual(_parse_cron_field("*/15", 60), [0, 15, 30, 45])


class ExpandCrontabTests(TestCase):
    def test_wildcard_hour_and_step_minute(self):
        ct = MagicMock()
        ct.hour = "*"
        ct.minute = "*/5"
        hours, minutes = _expand_crontab(ct)
        self.assertEqual(hours, list(range(24)))
        self.assertEqual(minutes, [0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55])

    def test_specific_hours_and_single_minute(self):
        ct = MagicMock()
        ct.hour = "6,12,18"
        ct.minute = "0"
        hours, minutes = _expand_crontab(ct)
        self.assertEqual(hours, [6, 12, 18])
        self.assertEqual(minutes, [0])

    def test_range_hour_and_range_minute(self):
        ct = MagicMock()
        ct.hour = "9-17"
        ct.minute = "0,30"
        hours, minutes = _expand_crontab(ct)
        self.assertEqual(hours, list(range(9, 18)))
        self.assertEqual(minutes, [0, 30])

    def test_single_values(self):
        ct = MagicMock()
        ct.hour = "3"
        ct.minute = "45"
        hours, minutes = _expand_crontab(ct)
        self.assertEqual(hours, [3])
        self.assertEqual(minutes, [45])

    def test_returns_same_as_direct_parse_cron_field(self):
        """Verify _expand_crontab is consistent with direct _parse_cron_field calls."""
        ct = MagicMock()
        ct.hour = "*/8"
        ct.minute = "15,45"
        hours, minutes = _expand_crontab(ct)
        self.assertEqual(hours, _parse_cron_field("*/8", 24))
        self.assertEqual(minutes, _parse_cron_field("15,45", 60))


class GetErrorGroupsTests(TestCase):
    def test_groups_by_exception_type(self):
        failures = [
            {"traceback": "Traceback ...\nValueError: bad value", "task_name": "a", "date_done": timezone.now(), "id": 1, "result": ""},
            {"traceback": "Traceback ...\nValueError: other", "task_name": "b", "date_done": timezone.now(), "id": 2, "result": ""},
            {"traceback": "Traceback ...\nKeyError: 'x'", "task_name": "c", "date_done": timezone.now(), "id": 3, "result": ""},
        ]
        groups = _get_error_groups(failures)
        by_exc = {g["exception"]: g for g in groups}
        self.assertEqual(by_exc["ValueError"]["count"], 2)
        self.assertEqual(by_exc["KeyError"]["count"], 1)

    def test_empty_failures(self):
        self.assertEqual(_get_error_groups([]), [])

    def test_no_traceback(self):
        failures = [
            {"traceback": "", "result": "", "task_name": "a", "date_done": timezone.now(), "id": 1},
        ]
        groups = _get_error_groups(failures)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["exception"], "Unknown Error")


@override_settings(TIME_ZONE="UTC")
class ParseScheduleTimelineTests(TestCase):
    def make_task(self, name="test-task", task_name="app.tasks.test", **cron_fields):
        cron_fields.setdefault("timezone", "UTC")
        return PeriodicTask.objects.create(
            name=name, task=task_name,
            crontab=CrontabSchedule.objects.create(**cron_fields),
        )

    def test_simple_crontab(self):
        task = self.make_task(minute="0", hour="6,12")
        now = datetime(2026, 9, 21, 12, tzinfo=UTC)

        timeline = _parse_schedule_timeline([task], now)
        self.assertEqual(len(timeline), 2)
        self.assertEqual(timeline[0]["hour"], 6)
        self.assertEqual(timeline[1]["hour"], 12)

    def test_high_frequency_collapsed(self):
        task = self.make_task(name="frequent-task", task_name="app.tasks.frequent",
                              minute="*/5", hour="0")
        now = datetime(2026, 9, 21, 12, tzinfo=UTC)

        timeline = _parse_schedule_timeline([task], now)
        self.assertEqual(len(timeline), 1)
        self.assertTrue(timeline[0]["collapsed"])
        self.assertEqual(timeline[0]["freq_label"], "every 5 min")
        self.assertEqual(timeline[0]["runs"], 12)

    def test_range_step_crontab_collapsed(self):
        task = self.make_task(name="offset-frequent-task", task_name="app.tasks.offset_frequent",
                              minute="3-59/5", hour="0")
        now = datetime(2026, 9, 21, 12, tzinfo=UTC)

        with self.assertNoLogs("saladbar.views", level="WARNING"):
            timeline = _parse_schedule_timeline([task], now)

        self.assertEqual(len(timeline), 1)
        self.assertTrue(timeline[0]["collapsed"])
        self.assertEqual(timeline[0]["freq_label"], "every 5 min")

    def test_disabled_task_excluded(self):
        task = self.make_task(minute="0", hour="6")
        task.enabled = False
        timeline = _parse_schedule_timeline([task])
        self.assertEqual(len(timeline), 0)

    def test_no_crontab_excluded(self):
        task = PeriodicTask(name="no-cron", task="app.tasks.none")
        timeline = _parse_schedule_timeline([task])
        self.assertEqual(len(timeline), 0)

    def test_task_timezone_converted_to_display_timezone(self):
        task = self.make_task(name="ny-task", minute="0", hour="9", timezone="America/New_York")
        # 2026-07-01 15:00 UTC is 11:00 EDT; 09:00 EDT is 13:00 UTC.
        now = datetime(2026, 7, 1, 15, tzinfo=UTC)
        timeline = _parse_schedule_timeline([task], now)
        self.assertEqual(len(timeline), 1)
        self.assertEqual(timeline[0]["hour"], 13)
        self.assertEqual(timeline[0]["minute"], 0)

    @override_settings(TIME_ZONE="America/New_York")
    def test_occurrence_across_midnight_in_display_timezone(self):
        task = self.make_task(name="utc-task", minute="0", hour="2", timezone="UTC")
        # 2026-07-01 12:00 EDT is 16:00 UTC. 02:00 UTC next day is 22:00 EDT today.
        now = datetime(2026, 7, 1, 16, tzinfo=UTC)
        timeline = _parse_schedule_timeline([task], now)
        self.assertEqual(len(timeline), 1)
        self.assertEqual(timeline[0]["hour"], 22)

    def test_weekday_restriction_hides_task_other_days(self):
        task = self.make_task(minute="0", hour="9", day_of_week="mon")
        monday = datetime(2026, 9, 21, 12, tzinfo=UTC)
        tuesday = datetime(2026, 9, 22, 12, tzinfo=UTC)
        self.assertEqual(len(_parse_schedule_timeline([task], monday)), 1)
        self.assertEqual(len(_parse_schedule_timeline([task], tuesday)), 0)

    def test_day_of_month_restriction(self):
        task = self.make_task(minute="0", hour="9", day_of_month="15")
        self.assertEqual(len(_parse_schedule_timeline(
            [task], datetime(2026, 9, 21, 12, tzinfo=UTC))), 0)
        self.assertEqual(len(_parse_schedule_timeline(
            [task], datetime(2026, 9, 15, 12, tzinfo=UTC))), 1)


class RedisConnectionPoolTests(TestCase):
    def setUp(self):
        # Reset the module-level pool before each test
        self._original_pool = views_module._redis_pool
        views_module._redis_pool = None

    def tearDown(self):
        views_module._redis_pool = self._original_pool

    @patch("saladbar.views.redis.ConnectionPool.from_url")
    def test_pool_created_on_first_call(self, mock_from_url):
        mock_pool = MagicMock()
        mock_from_url.return_value = mock_pool

        client = _get_redis_client()
        mock_from_url.assert_called_once()
        self.assertIsNotNone(views_module._redis_pool)

    @patch("saladbar.views.redis.ConnectionPool.from_url")
    def test_pool_reused_on_second_call(self, mock_from_url):
        mock_pool = MagicMock()
        mock_from_url.return_value = mock_pool

        _get_redis_client()
        _get_redis_client()
        # from_url should only be called once — the pool is reused
        mock_from_url.assert_called_once()

    @patch("saladbar.views.redis.ConnectionPool.from_url")
    def test_client_uses_shared_pool(self, mock_from_url):
        mock_pool = MagicMock()
        mock_from_url.return_value = mock_pool

        client1 = _get_redis_client()
        client2 = _get_redis_client()
        # Both clients should use the same pool
        self.assertIs(client1.connection_pool, client2.connection_pool)
