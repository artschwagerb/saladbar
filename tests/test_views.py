import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, RequestFactory, override_settings
from django.utils import timezone
from django_celery_beat.models import CrontabSchedule, IntervalSchedule, PeriodicTask
from django_celery_results.models import TaskResult

from saladbar.models import SaladBarPermissions

User = get_user_model()


def _get_or_create_permissions():
    """Ensure saladbar permissions exist for tests."""
    ct, _ = ContentType.objects.get_or_create(app_label="saladbar", model="saladbarpermissions")
    view_perm, _ = Permission.objects.get_or_create(
        codename="can_view_saladbar",
        content_type=ct,
        defaults={"name": "Can view Salad Bar dashboard"},
    )
    manage_perm, _ = Permission.objects.get_or_create(
        codename="can_manage_saladbar",
        content_type=ct,
        defaults={"name": "Can manage tasks and purge queues"},
    )
    return view_perm, manage_perm


class ViewPermissionTests(TestCase):
    def setUp(self):
        self.view_perm, self.manage_perm = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.admin = User.objects.create_user(username="admin", password="testpass")
        self.admin.user_permissions.add(self.view_perm, self.manage_perm)
        self.anon_user = None

    def test_dashboard_requires_login(self):
        response = self.client.get("/saladbar/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_dashboard_requires_permission(self):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/")
        self.assertEqual(response.status_code, 403)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_accessible_with_permission(self, mock_infra):
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/")
        self.assertEqual(response.status_code, 200)

    def test_task_list_requires_login(self):
        response = self.client.get("/saladbar/tasks/")
        self.assertEqual(response.status_code, 302)

    def test_task_list_requires_permission(self):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/tasks/")
        self.assertEqual(response.status_code, 403)

    def test_result_list_requires_permission(self):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/results/")
        self.assertEqual(response.status_code, 403)

    def test_queue_purge_requires_manage_permission(self):
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")
        response = self.client.post("/saladbar/queue/purge/")
        self.assertEqual(response.status_code, 403)

    @patch("saladbar.views.get_celery_app")
    def test_queue_purge_allowed_with_manage_permission(self, mock_app):
        mock_app.return_value = MagicMock()
        self.client.login(username="admin", password="testpass")
        response = self.client.post("/saladbar/queue/purge/")
        self.assertEqual(response.status_code, 302)

    def test_task_run_get_redirects(self):
        self.client.login(username="admin", password="testpass")
        response = self.client.get("/saladbar/tasks/999/run/")
        self.assertEqual(response.status_code, 302)

    @patch("saladbar.views.get_celery_app")
    def test_task_status_api_requires_permission(self, mock_app):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/api/task-status/fake-id/")
        self.assertEqual(response.status_code, 403)

    @patch("saladbar.views.get_celery_app")
    def test_task_status_api_returns_json(self, mock_app):
        mock_result = MagicMock()
        mock_result.status = "SUCCESS"
        mock_result.result = "done"
        mock_app.return_value = MagicMock()

        with patch("saladbar.views.AsyncResult", return_value=mock_result):
            self.user.user_permissions.add(self.view_perm)
            self.client.login(username="viewer", password="testpass")
            response = self.client.get("/saladbar/api/task-status/fake-id/")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["status"], "SUCCESS")
            self.assertEqual(data["task_id"], "fake-id")

    @patch("saladbar.views.get_celery_app")
    def test_task_status_result_truncated(self, mock_app):
        mock_result = MagicMock()
        mock_result.status = "SUCCESS"
        mock_result.result = "x" * 500
        mock_app.return_value = MagicMock()

        with patch("saladbar.views.AsyncResult", return_value=mock_result):
            self.user.user_permissions.add(self.view_perm)
            self.client.login(username="viewer", password="testpass")
            response = self.client.get("/saladbar/api/task-status/fake-id/")
            data = response.json()
            self.assertLessEqual(len(data["result"]), 200)


class DashboardEmptyStateTests(TestCase):
    """Test that the dashboard renders gracefully with no task data."""

    def setUp(self):
        self.view_perm, self.manage_perm = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_empty_state_no_chart_js_errors(self, mock_infra):
        """Dashboard with zero TaskResults should not render chart canvases."""
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # Chart canvas should NOT be rendered when there's no data
        self.assertNotIn('id="flowChart"', content)
        self.assertNotIn('id="hourlyChart"', content)
        self.assertNotIn('id="dailyChart"', content)
        self.assertNotIn('id="queueDepthChart"', content)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_empty_state_shows_no_data_messages(self, mock_infra):
        """Dashboard with zero TaskResults should show empty-state placeholders."""
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No task data in last 24 hours")
        self.assertContains(response, "No queue activity in this window.")
        self.assertContains(response, "All clear")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_empty_state_stats_show_zero(self, mock_infra):
        """Stat cards should show 0 values, not blank, when there's no data."""
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/")
        self.assertEqual(response.status_code, 200)
        context = response.context
        self.assertEqual(context["total_24h"], 0)
        self.assertEqual(context["success_rate_24h"], 0)
        self.assertEqual(context["failure_24h"], 0)
        self.assertEqual(context["avg_runtime_s"], 0)
        self.assertEqual(context["throughput"], 0.0)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_empty_state_context_flags(self, mock_infra):
        """Context should include has_*_data flags set to False when empty."""
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/")
        self.assertEqual(response.status_code, 200)
        context = response.context
        self.assertFalse(context["has_flow_data"])
        self.assertEqual(context["task_rows"], [])
        self.assertEqual(context["attention_items"], [])


class TaskListViewTests(TestCase):
    def setUp(self):
        self.view_perm, self.manage_perm = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)

    def test_task_list_renders(self):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/tasks/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Periodic Tasks")

    def test_result_list_renders(self):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/results/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Task Logs")


class TaskListFilterTests(TestCase):
    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")

        interval = IntervalSchedule.objects.create(every=10, period="seconds")
        crontab = CrontabSchedule.objects.create(minute="*/5", hour="*")

        self.task_a = PeriodicTask.objects.create(
            name="Task A", task="app.task_a", enabled=True, interval=interval,
        )
        self.task_b = PeriodicTask.objects.create(
            name="Task B", task="app.task_b", enabled=False, crontab=crontab,
        )
        self.task_c = PeriodicTask.objects.create(
            name="Cleanup Job", task="app.cleanup", enabled=True, interval=interval,
        )

    def test_no_filters_returns_all(self):
        response = self.client.get("/saladbar/tasks/")
        self.assertEqual(response.status_code, 200)
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 3)

    def test_filter_enabled_true(self):
        response = self.client.get("/saladbar/tasks/", {"enabled": "true"})
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 2)
        self.assertTrue(all(t.enabled for t in tasks))

    def test_filter_enabled_false(self):
        response = self.client.get("/saladbar/tasks/", {"enabled": "false"})
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].name, "Task B")

    def test_filter_search(self):
        response = self.client.get("/saladbar/tasks/", {"search": "cleanup"})
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].name, "Cleanup Job")

    def test_filter_search_case_insensitive(self):
        response = self.client.get("/saladbar/tasks/", {"search": "TASK"})
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 2)

    def test_filter_type_interval(self):
        response = self.client.get("/saladbar/tasks/", {"type": "interval"})
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 2)
        self.assertTrue(all(t.interval is not None for t in tasks))

    def test_filter_type_crontab(self):
        response = self.client.get("/saladbar/tasks/", {"type": "crontab"})
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].name, "Task B")

    def test_combined_filters(self):
        response = self.client.get("/saladbar/tasks/", {"enabled": "true", "type": "interval"})
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 2)

    def test_filters_passed_to_context(self):
        response = self.client.get("/saladbar/tasks/", {"enabled": "true", "search": "foo", "type": "crontab"})
        self.assertEqual(response.context["filter_enabled"], "true")
        self.assertEqual(response.context["filter_search"], "foo")
        self.assertEqual(response.context["filter_type"], "crontab")

    def test_empty_result_with_filters(self):
        response = self.client.get("/saladbar/tasks/", {"search": "nonexistent"})
        tasks = response.context["tasks"]
        self.assertEqual(len(tasks), 0)
        self.assertContains(response, "No periodic tasks")


class ResultListFilterTests(TestCase):
    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")

        now = timezone.now()
        TaskResult.objects.create(
            task_id="id-1", task_name="app.send_email", status="SUCCESS",
            date_done=now - timedelta(hours=1), date_created=now - timedelta(hours=1, minutes=5),
        )
        TaskResult.objects.create(
            task_id="id-2", task_name="app.send_email", status="FAILURE",
            date_done=now - timedelta(hours=2), date_created=now - timedelta(hours=2, minutes=5),
        )
        TaskResult.objects.create(
            task_id="id-3", task_name="app.process_order", status="SUCCESS",
            date_done=now - timedelta(days=3), date_created=now - timedelta(days=3, minutes=10),
        )

    def test_no_filters_returns_all(self):
        response = self.client.get("/saladbar/results/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["results"]), 3)

    def test_filter_status_success(self):
        response = self.client.get("/saladbar/results/", {"status": "SUCCESS"})
        results = list(response.context["results"])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.status == "SUCCESS" for r in results))

    def test_filter_status_failure(self):
        response = self.client.get("/saladbar/results/", {"status": "FAILURE"})
        results = list(response.context["results"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].task_id, "id-2")

    def test_filter_task_name(self):
        response = self.client.get("/saladbar/results/", {"task_name": "send_email"})
        results = list(response.context["results"])
        self.assertEqual(len(results), 2)

    def test_filter_task_name_case_insensitive(self):
        response = self.client.get("/saladbar/results/", {"task_name": "PROCESS"})
        results = list(response.context["results"])
        self.assertEqual(len(results), 1)

    def test_filter_date_from_excludes_old(self):
        # A date_from in the future should exclude everything
        future = (timezone.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        response = self.client.get("/saladbar/results/", {"date_from": future})
        results = list(response.context["results"])
        self.assertEqual(len(results), 0)

    def test_filter_date_to_excludes_recent(self):
        # A date_to far in the past should exclude everything
        distant_past = (timezone.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        response = self.client.get("/saladbar/results/", {"date_to": distant_past})
        results = list(response.context["results"])
        self.assertEqual(len(results), 0)

    def test_filter_date_range_includes_all(self):
        # A broad date range should include everything
        past = (timezone.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        future = (timezone.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        response = self.client.get("/saladbar/results/", {"date_from": past, "date_to": future})
        results = list(response.context["results"])
        self.assertEqual(len(results), 3)

    def test_combined_filters(self):
        response = self.client.get("/saladbar/results/", {"status": "SUCCESS", "task_name": "send_email"})
        results = list(response.context["results"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].task_id, "id-1")

    def test_filters_passed_to_context(self):
        response = self.client.get("/saladbar/results/", {
            "status": "FAILURE", "task_name": "foo", "date_from": "2024-01-01", "date_to": "2024-12-31",
        })
        self.assertEqual(response.context["filter_status"], "FAILURE")
        self.assertEqual(response.context["filter_task_name"], "foo")
        self.assertEqual(response.context["filter_date_from"], "2024-01-01")
        self.assertEqual(response.context["filter_date_to"], "2024-12-31")
        self.assertContains(response, "status: FAILURE")
        self.assertContains(response, "×")

    def test_query_replace_template_tag(self):
        from django.template import Context, Template
        request = RequestFactory().get("/saladbar/results/?status=FAILURE&task_name=a&page=2")
        rendered = Template(
            "{% load saladbar_tags %}{% query_replace status=None task_name='b' %}"
        ).render(Context({"request": request}))
        self.assertEqual(rendered, "?task_name=b")

    def test_individual_filter_chips_and_dashboard_scope_link(self):
        response = self.client.get("/saladbar/results/", {
            "status": "FAILURE", "task_name": "send_email", "queue": "bulk",
            "worker": "worker-a",
        })
        self.assertContains(response, "task: send_email ×")
        self.assertContains(response, "queue: bulk ×")
        self.assertContains(response, "worker: worker-a ×")
        self.assertEqual(
            response.context["dashboard_url"],
            "/saladbar/?task=send_email&queue=bulk&worker=worker-a",
        )

    def test_empty_result_with_filters(self):
        response = self.client.get("/saladbar/results/", {"task_name": "nonexistent"})
        results = list(response.context["results"])
        self.assertEqual(len(results), 0)
        self.assertContains(response, "No task results.")

    def test_invalid_status_returns_empty(self):
        response = self.client.get("/saladbar/results/", {"status": "INVALID"})
        results = list(response.context["results"])
        self.assertEqual(len(results), 0)


class RetryTrackingDashboardTests(TestCase):
    """Test that retry tracking data is computed and passed to the dashboard."""

    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")

        now = timezone.now()
        # Create some RETRY results
        for i in range(3):
            TaskResult.objects.create(
                task_id=f"retry-a-{i}", task_name="app.flaky_task", status="RETRY",
                date_done=now - timedelta(hours=1), date_created=now - timedelta(hours=1, minutes=5),
            )
        TaskResult.objects.create(
            task_id="retry-b-1", task_name="app.other_task", status="RETRY",
            date_done=now - timedelta(hours=2), date_created=now - timedelta(hours=2, minutes=1),
        )
        # A SUCCESS and FAILURE to make sure they're not counted as retries
        TaskResult.objects.create(
            task_id="success-1", task_name="app.flaky_task", status="SUCCESS",
            date_done=now - timedelta(minutes=30), date_created=now - timedelta(minutes=35),
        )
        TaskResult.objects.create(
            task_id="failure-1", task_name="app.flaky_task", status="FAILURE",
            date_done=now - timedelta(minutes=15), date_created=now - timedelta(minutes=20),
        )

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_retry_tasks_in_context(self, mock_infra):
        response = self.client.get("/saladbar/")
        self.assertEqual(response.status_code, 200)
        rows = {row["task_name"]: row for row in response.context["task_rows"]}
        self.assertEqual(set(rows), {"app.flaky_task", "app.other_task"})
        self.assertEqual(rows["app.flaky_task"]["retries"], 3)
        self.assertEqual(rows["app.flaky_task"]["runs"], 5)
        self.assertEqual(rows["app.flaky_task"]["retry_rate"], 60.0)
        self.assertEqual(rows["app.other_task"]["retries"], 1)
        self.assertEqual(rows["app.other_task"]["runs"], 1)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_total_retries_24h(self, mock_infra):
        response = self.client.get("/saladbar/")
        self.assertEqual(response.context["total_retries_24h"], 4)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_renders_retry_section(self, mock_infra):
        response = self.client.get("/saladbar/")
        self.assertContains(response, "app.flaky_task")
        self.assertContains(response, "60.0%")
        self.assertContains(response, "4 retries in last 24 hours")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_no_retries_hides_section(self, mock_infra):
        TaskResult.objects.filter(status="RETRY").delete()
        response = self.client.get("/saladbar/")
        self.assertNotContains(response, "Tasks with Retries")
        self.assertNotContains(response, "retries in last 24 hours")
        self.assertEqual(response.context["total_retries_24h"], 0)


class RetryTrackingTaskDetailTests(TestCase):
    """Test that retry count is computed on the task detail page."""

    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")

        interval = IntervalSchedule.objects.create(every=10, period="seconds")
        self.task = PeriodicTask.objects.create(
            name="Flaky Task", task="app.flaky_task", enabled=True, interval=interval,
        )

        now = timezone.now()
        TaskResult.objects.create(
            task_id="r1", task_name="app.flaky_task", status="RETRY",
            date_done=now - timedelta(hours=1), date_created=now - timedelta(hours=1, minutes=1),
        )
        TaskResult.objects.create(
            task_id="r2", task_name="app.flaky_task", status="RETRY",
            date_done=now - timedelta(hours=2), date_created=now - timedelta(hours=2, minutes=1),
        )
        TaskResult.objects.create(
            task_id="s1", task_name="app.flaky_task", status="SUCCESS",
            date_done=now - timedelta(minutes=30), date_created=now - timedelta(minutes=35),
        )

    def test_task_detail_retry_count(self):
        response = self.client.get(f"/saladbar/tasks/{self.task.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["retry_count"], 2)

    def test_task_detail_retry_count_zero_when_none(self):
        TaskResult.objects.filter(status="RETRY").delete()
        response = self.client.get(f"/saladbar/tasks/{self.task.pk}/")
        self.assertEqual(response.context["retry_count"], 0)


class ResultListDateRangeTests(TestCase):
    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")
        tz = timezone.get_current_timezone()
        on_end = TaskResult.objects.create(
            task_id="on-end-date", task_name="app.job", status="SUCCESS",
        )
        next_day = TaskResult.objects.create(
            task_id="next-day", task_name="app.job", status="SUCCESS",
        )
        # date_done uses auto_now_add, so override it after creation.
        TaskResult.objects.filter(pk=on_end.pk).update(
            date_done=datetime(2026, 6, 15, 23, 30, tzinfo=tz),
            date_created=datetime(2026, 6, 15, 23, 29, tzinfo=tz),
        )
        TaskResult.objects.filter(pk=next_day.pk).update(
            date_done=datetime(2026, 6, 16, 0, 1, tzinfo=tz),
            date_created=datetime(2026, 6, 16, 0, 0, tzinfo=tz),
        )

    def test_date_to_includes_whole_end_date(self):
        response = self.client.get("/saladbar/results/", {
            "date_from": "2026-06-15", "date_to": "2026-06-15",
        })
        results = list(response.context["results"])
        self.assertEqual([r.task_id for r in results], ["on-end-date"])

    def test_invalid_date_filter_is_ignored(self):
        response = self.client.get("/saladbar/results/", {"date_to": "not-a-date"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["results"]), 2)


class DashboardUsabilityTests(TestCase):
    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_slowest_tasks_ignores_single_run_tasks(self, mock_infra):
        now = timezone.now()
        for i, secs in enumerate([300, 200]):
            TaskResult.objects.create(
                task_id=f"once-{i}", task_name=f"app.one_off_{i}", status="SUCCESS",
                date_created=now - timedelta(seconds=secs, minutes=1),
                date_done=now - timedelta(minutes=1),
            )
        for i, secs in enumerate([30, 30]):
            TaskResult.objects.create(
                task_id=f"repeat-{i}", task_name="app.recurring", status="SUCCESS",
                date_created=now - timedelta(seconds=secs, minutes=1 + i),
                date_done=now - timedelta(minutes=1 + i),
            )
        response = self.client.get("/saladbar/", {"sort": "avg_runtime"})
        rows = response.context["task_rows"]
        self.assertEqual(rows[0]["task_name"], "app.recurring")
        self.assertEqual(rows[0]["runs"], 2)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_dashboard_links_task_names_and_shows_refresh(self, mock_infra):
        now = timezone.now()
        TaskResult.objects.create(
            task_id="linked-1", task_name="app.linked_task", status="SUCCESS",
            date_created=now - timedelta(seconds=5), date_done=now,
        )
        response = self.client.get("/saladbar/")
        self.assertContains(response, "/saladbar/tasks/app.linked_task/")
        self.assertContains(response, "Updated")
        self.assertContains(response, "Refresh")

    @patch("saladbar.views._get_infra_cached")
    def test_running_tasks_show_elapsed_runtime_without_history(self, mock_infra):
        now = timezone.now()
        worker = {
            "name": "celery@worker-1",
            "active_task_list": [{
                "id": "abcdef123456", "name": "app.running_task",
                "time_start": now.timestamp() - 95,
            }],
            "reserved_task_list": [],
        }
        mock_infra.return_value = ([worker], {"connected": False})
        response = self.client.get("/saladbar/")
        self.assertContains(response, "Currently Running")
        self.assertContains(response, "app.running_task")
        self.assertContains(response, "running-elapsed")
        active = response.context["active_tasks"]
        self.assertEqual(len(active), 1)
        self.assertGreaterEqual(active[0]["running_seconds"], 94)
        self.assertNotIn("avg_runtime", active[0])

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_running_section_renders_empty_state(self, mock_infra):
        response = self.client.get("/saladbar/")
        self.assertContains(response, "Currently Running")
        self.assertContains(response, "No tasks currently running.")

    @patch("saladbar.views.get_celery_app")
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_queue_stats_use_celery_default_queue(self, mock_infra, mock_app):
        mock_app.return_value.conf.task_default_queue = "celery"
        now = timezone.now()
        TaskResult.objects.create(
            task_id="q-1", task_name="app.unrouted", status="SUCCESS",
            date_created=now - timedelta(seconds=5), date_done=now,
        )
        response = self.client.get("/saladbar/")
        self.assertEqual([q["name"] for q in response.context["queue_summary"]], ["celery"])


class DashboardScopeAndOperationsTests(TestCase):
    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_range_filter_scopes_stats_and_rows(self, mock_infra):
        now = timezone.now()
        old = TaskResult.objects.create(task_id="old", task_name="app.old", status="SUCCESS")
        TaskResult.objects.filter(pk=old.pk).update(
            date_done=now - timedelta(days=3), date_created=now - timedelta(days=3, seconds=5),
        )
        TaskResult.objects.create(task_id="new", task_name="app.new", status="SUCCESS")
        recent = self.client.get("/saladbar/", {"range": "24h"})
        self.assertEqual(recent.context["total"], 1)
        self.assertEqual([r["task_name"] for r in recent.context["task_rows"]], ["app.new"])
        weekly = self.client.get("/saladbar/", {"range": "7d"})
        self.assertEqual(weekly.context["total"], 2)
        self.assertEqual(
            {r["task_name"] for r in weekly.context["task_rows"]}, {"app.new", "app.old"}
        )
        self.assertContains(recent, "Last 24 hours")
        self.assertContains(weekly, "Last 7 days")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_task_filter_scopes_stats_and_rows(self, mock_infra):
        TaskResult.objects.create(task_id="a", task_name="app.send_email", status="SUCCESS")
        TaskResult.objects.create(task_id="b", task_name="app.send_email", status="FAILURE")
        TaskResult.objects.create(task_id="c", task_name="app.process", status="SUCCESS")
        response = self.client.get("/saladbar/", {"task": "send_email"})
        self.assertEqual(response.context["total"], 2)
        self.assertEqual(response.context["failures"], 1)
        self.assertEqual([r["task_name"] for r in response.context["task_rows"]], ["app.send_email"])

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_sort_failures_orders_task_rows(self, mock_infra):
        for i in range(3):
            TaskResult.objects.create(task_id=f"f-{i}", task_name="app.failing", status="FAILURE")
        TaskResult.objects.create(task_id="s-1", task_name="app.ok", status="SUCCESS")
        response = self.client.get("/saladbar/", {"sort": "failures"})
        self.assertEqual(response.context["task_rows"][0]["task_name"], "app.failing")
        self.assertEqual(response.context["task_rows"][0]["failures"], 3)

    @patch("saladbar.views._get_infra_cached")
    def test_live_queues_merge_depth_and_active_tasks(self, mock_infra):
        worker = {
            "name": "celery@worker-1",
            "active_task_list": [{
                "id": "abc", "name": "app.routed", "time_start": timezone.now().timestamp(),
                "delivery_info": {"routing_key": "bulk"},
            }],
            "reserved_task_list": [],
        }
        mock_infra.return_value = (
            [worker],
            {"connected": True, "queue_lengths": {"bulk": 5}, "total_queued": 5,
             "version": "7", "used_memory_human": "1M", "ops_per_sec": 1,
             "connected_clients": 2, "uptime_days": 1},
        )
        with override_settings(CELERY_TASK_ROUTES={"app.*": {"queue": "bulk"}}):
            TaskResult.objects.create(task_id="r1", task_name="app.routed", status="SUCCESS")
            response = self.client.get("/saladbar/")
        queues = {q["name"]: q for q in response.context["live_queues"]}
        self.assertEqual(queues["bulk"]["depth"], 5)
        self.assertEqual(queues["bulk"]["active_count"], 1)
        self.assertEqual(queues["bulk"]["total"], 1)
        self.assertContains(response, "5 messages queued in broker")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_error_group_counts_match_total_when_more_than_100_failures(self, mock_infra):
        TaskResult.objects.bulk_create([
            TaskResult(task_id=f"bulk-fail-{i}", task_name="app.bulk_fail", status="FAILURE",
                       result="ValueError: bad")
            for i in range(120)
        ])
        response = self.client.get("/saladbar/")
        self.assertEqual(response.context["failures"], 120)
        groups = response.context["error_groups"]
        self.assertEqual(sum(g["count"] for g in groups), 120)
        self.assertFalse(response.context["failure_groups_capped"])

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_failure_adds_attention_item_linking_to_failures(self, mock_infra):
        TaskResult.objects.create(task_id="bad", task_name="app.bad", status="FAILURE")
        response = self.client.get("/saladbar/")
        titles = [item["title"] for item in response.context["attention_items"]]
        self.assertIn("1 failure in last 24 hours", titles)
        self.assertContains(response, 'href="#failures"')

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_json_failure_payload_is_parsed_and_names_fallback(self, mock_infra):
        import json
        result = json.dumps({
            "exc_type": "NotRegistered",
            "exc_message": ["notifications.tasks.alert_on_failed_run"],
        })
        TaskResult.objects.create(
            task_id="json-fail", task_name=None, status="FAILURE", result=result,
        )
        response = self.client.get("/saladbar/")
        groups = response.context["error_groups"]
        self.assertEqual(groups[0]["exception"], "NotRegistered")
        self.assertIn("notifications.tasks.alert_on_failed_run", groups[0]["message"])
        failure = response.context["recent_failures"][0]
        self.assertEqual(failure["display_task_name"], "notifications.tasks.alert_on_failed_run")
        self.assertNotContains(response, "/saladbar/tasks/None/")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_stale_schedule_is_not_double_counted_as_missed(self, mock_infra):
        task = PeriodicTask.objects.create(
            name="Overdue", task="app.overdue",
            interval=IntervalSchedule.objects.create(every=5, period="minutes"),
            last_run_at=timezone.now() - timedelta(hours=1),
        )
        TaskResult.objects.create(task_id="overdue-run", task_name=task.task, status="SUCCESS")
        response = self.client.get("/saladbar/")
        titles = [item["title"] for item in response.context["attention_items"]]
        schedule_titles = [t for t in titles if "periodic task" in t]
        self.assertEqual(schedule_titles, ["1 periodic task stale"])
        row = next(r for r in response.context["task_rows"] if r["task_name"] == task.task)
        self.assertTrue(row["next_due_overdue"])
        self.assertContains(response, "due ")

    @patch("saladbar.views._get_infra_cached")
    def test_idle_backlog_queue_is_flagged(self, mock_infra):
        mock_infra.return_value = (
            [],
            {"connected": True, "queue_lengths": {"celery": 1628}, "total_queued": 1628,
             "version": "7", "used_memory_human": "1M", "ops_per_sec": 1,
             "connected_clients": 2, "uptime_days": 1},
        )
        response = self.client.get("/saladbar/")
        queue = response.context["live_queues"][0]
        self.assertTrue(queue["idle_backlog"])
        self.assertContains(response, "no consumer active")
        self.assertContains(response, "no in-flight tasks on celery")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_aligned_flow_buckets_have_unique_labels(self, mock_infra):
        start = response_start = None
        from saladbar.views import _range_start, DASHBOARD_RANGES
        now = timezone.now()
        start = _range_start(now, DASHBOARD_RANGES["24h"])
        first = TaskResult.objects.create(task_id="first", task_name="app.job", status="SUCCESS")
        TaskResult.objects.filter(pk=first.pk).update(
            date_done=start + timedelta(minutes=1), date_created=start,
        )
        TaskResult.objects.create(task_id="last", task_name="app.job", status="SUCCESS")
        response = self.client.get("/saladbar/", {"range": "24h"})
        labels = json.loads(response.context["flow_labels"])
        self.assertGreaterEqual(len(labels), 2)
        self.assertEqual(len(labels), len(set(labels)))
        self.assertNotEqual(labels[0], labels[-1])

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_recent_failures_are_grouped_and_errors_normalized(self, mock_infra):
        import json
        result = json.dumps({
            "exc_type": "requests.exceptions.SSLError",
            "exc_message": ["handshake failed"],
        })
        for i in range(3):
            TaskResult.objects.create(
                task_id=f"ssl-{i}", task_name="app.fetch", status="FAILURE", result=result,
            )
        other = json.dumps({"exc_type": "ssl.SSLError", "exc_message": ["certificate expired"]})
        TaskResult.objects.create(
            task_id="ssl-4", task_name="app.fetch", status="FAILURE", result=other,
        )
        response = self.client.get("/saladbar/")
        groups = response.context["error_groups"]
        self.assertEqual(groups[0]["exception"], "SSLError")
        self.assertEqual(groups[0]["count"], 4)
        self.assertEqual(groups[0]["affected_tasks"], 1)
        recent = response.context["recent_failure_groups"]
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["count"], 4)
        self.assertContains(response, "× 4")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_queue_filter_scopes_dashboard_and_result_logs(self, mock_infra):
        with override_settings(CELERY_TASK_ROUTES={"app.bulk.*": {"queue": "bulk"}}):
            for i in range(2):
                TaskResult.objects.create(
                    task_id=f"bulk-{i}", task_name="app.bulk.job", status="SUCCESS",
                )
            TaskResult.objects.create(task_id="other", task_name="app.other", status="SUCCESS")
            response = self.client.get("/saladbar/", {"queue": "bulk"})
            self.assertEqual(response.context["total"], 2)
            self.assertEqual([r["task_name"] for r in response.context["task_rows"]], ["app.bulk.job"])
            logs = self.client.get("/saladbar/results/", {"queue": "bulk"})
            self.assertEqual(len(logs.context["results"]), 2)
            self.assertEqual(logs.context["filter_queue"], "bulk")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_worker_filter_scopes_results_and_running_tasks(self, mock_infra):
        TaskResult.objects.create(
            task_id="w1", task_name="app.job", status="SUCCESS", worker="celery@worker-a",
        )
        TaskResult.objects.create(
            task_id="w2", task_name="app.job", status="SUCCESS", worker="celery@worker-b",
        )
        response = self.client.get("/saladbar/", {"worker": "worker-a"})
        self.assertEqual(response.context["total"], 1)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_task_presets_filter_rows(self, mock_infra):
        now = timezone.now()
        slow = TaskResult.objects.create(task_id="slow-1", task_name="app.slow", status="SUCCESS")
        TaskResult.objects.filter(pk=slow.pk).update(
            date_created=now - timedelta(seconds=120), date_done=now,
        )
        TaskResult.objects.create(
            task_id="fail-1", task_name="app.failing", status="FAILURE", result="ValueError: bad",
        )
        TaskResult.objects.create(task_id="ok-1", task_name="app.ok", status="SUCCESS")
        slow_rows = self.client.get("/saladbar/", {"preset": "slow"}).context["task_rows"]
        self.assertEqual([r["task_name"] for r in slow_rows], ["app.slow"])
        failing_rows = self.client.get("/saladbar/", {"preset": "failing"}).context["task_rows"]
        self.assertEqual([r["task_name"] for r in failing_rows], ["app.failing"])
        adhoc_rows = self.client.get("/saladbar/", {"preset": "adhoc"}).context["task_rows"]
        self.assertEqual(len(adhoc_rows), 3)

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_flow_peaks_and_accessible_table_rendered(self, mock_infra):
        TaskResult.objects.create(task_id="f-1", task_name="app.job", status="SUCCESS")
        TaskResult.objects.create(task_id="f-2", task_name="app.job", status="FAILURE")
        response = self.client.get("/saladbar/")
        self.assertIsNotNone(response.context["flow_peak_failure"])
        self.assertTrue(response.context["flow_table_rows"])
        self.assertContains(response, "View chart data as table")
        self.assertContains(response, "Prior period:")

    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_schedule_timeline_lives_on_periodic_tasks_page(self, mock_infra):
        crontab = CrontabSchedule.objects.create(minute="*/5", hour="*")
        PeriodicTask.objects.create(name="Frequent", task="app.frequent", crontab=crontab)
        dashboard = self.client.get("/saladbar/")
        self.assertNotContains(dashboard, "24-Hour Schedule Timeline")
        task_list = self.client.get("/saladbar/tasks/")
        self.assertContains(task_list, "Today's Schedule Timeline")
        self.assertGreater(task_list.context["schedule_execution_count"], 0)


class TaskDetailHealthTests(TestCase):
    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")
        self.task = PeriodicTask.objects.create(
            name="Hourly Job", task="app.hourly",
            interval=IntervalSchedule.objects.create(every=1, period="hours"),
            last_run_at=timezone.now() - timedelta(minutes=5),
        )

    def test_task_detail_shows_next_due_and_health(self):
        response = self.client.get(f"/saladbar/tasks/{self.task.pk}/")
        self.assertIsNotNone(response.context["next_due"])
        self.assertEqual(response.context["task_health"], "on_schedule")
        self.assertContains(response, "Next Due")
        self.assertContains(response, "on schedule")

    def test_overdue_task_is_marked_missed(self):
        PeriodicTask.objects.filter(pk=self.task.pk).update(
            last_run_at=timezone.now() - timedelta(hours=1, minutes=50),
        )
        response = self.client.get(f"/saladbar/tasks/{self.task.pk}/")
        self.assertEqual(response.context["task_health"], "missed")
        self.assertContains(response, "missed window")

    def test_disabled_task_has_no_health(self):
        PeriodicTask.objects.filter(pk=self.task.pk).update(enabled=False)
        response = self.client.get(f"/saladbar/tasks/{self.task.pk}/")
        self.assertIsNone(response.context["task_health"])
        self.assertIsNone(response.context["next_due"])

    def test_overdue_next_due_is_shown_as_overdue(self):
        PeriodicTask.objects.filter(pk=self.task.pk).update(
            last_run_at=timezone.now() - timedelta(hours=1),
        )
        response = self.client.get(f"/saladbar/tasks/{self.task.pk}/")
        self.assertTrue(response.context["next_due_overdue"])
        self.assertContains(response, "due ")
        self.assertContains(response, "ago")


class TaskStatusFalsyResultTests(TestCase):
    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)
        self.client.login(username="viewer", password="testpass")

    def test_zero_result_is_serialized(self):
        mock_result = MagicMock(status="SUCCESS", result=0)
        with patch("saladbar.views.get_celery_app"), \
                patch("saladbar.views.AsyncResult", return_value=mock_result):
            response = self.client.get("/saladbar/api/task-status/fake-id/")
        self.assertEqual(response.json()["result"], "0")


class PrometheusMetricsTests(TestCase):
    def setUp(self):
        self.view_perm, _ = _get_or_create_permissions()
        self.user = User.objects.create_user(username="viewer", password="testpass")
        self.user.user_permissions.add(self.view_perm)

        now = timezone.now()
        TaskResult.objects.create(
            task_id="s1", task_name="app.task_a", status="SUCCESS",
            date_done=now - timedelta(hours=1), date_created=now - timedelta(hours=1, minutes=2),
        )
        TaskResult.objects.create(
            task_id="f1", task_name="app.task_a", status="FAILURE",
            date_done=now - timedelta(hours=2), date_created=now - timedelta(hours=2, minutes=1),
        )

    def test_metrics_disabled_by_default(self):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/metrics/")
        self.assertEqual(response.status_code, 404)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    def test_metrics_requires_auth_when_no_token(self, _):
        response = self.client.get("/saladbar/metrics/")
        self.assertEqual(response.status_code, 401)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_metrics_accessible_with_login(self, _infra, _enabled):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/metrics/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; version=0.0.4; charset=utf-8")

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_metrics_contains_task_counts(self, _infra, _enabled):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/metrics/")
        body = response.content.decode()
        self.assertIn("saladbar_tasks_total", body)
        self.assertIn('status="SUCCESS"', body)
        self.assertIn('status="FAILURE"', body)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_metrics_contains_queue_depth(self, _infra, _enabled):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/metrics/")
        body = response.content.decode()
        self.assertIn("saladbar_queue_depth", body)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_metrics_contains_worker_count(self, _infra, _enabled):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/metrics/")
        body = response.content.decode()
        self.assertIn("saladbar_workers_active 0", body)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": True, "queue_lengths": {"celery": 5}, "connected_clients": 3, "used_memory_human": "1.5M"}))
    def test_metrics_contains_redis_info(self, _infra, _enabled):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/metrics/")
        body = response.content.decode()
        self.assertIn("saladbar_redis_connected 1", body)
        self.assertIn("saladbar_redis_connected_clients 3", body)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_metrics_contains_avg_runtime(self, _infra, _enabled):
        self.client.login(username="viewer", password="testpass")
        response = self.client.get("/saladbar/metrics/")
        body = response.content.decode()
        self.assertIn("saladbar_task_avg_runtime_seconds", body)
        self.assertIn('task="app.task_a"', body)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views.get_metrics_token", return_value="secret-token")
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_metrics_token_auth_valid(self, _infra, _token, _enabled):
        response = self.client.get("/saladbar/metrics/", HTTP_AUTHORIZATION="Bearer secret-token")
        self.assertEqual(response.status_code, 200)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views.get_metrics_token", return_value="secret-token")
    def test_metrics_token_auth_invalid(self, _token, _enabled):
        response = self.client.get("/saladbar/metrics/", HTTP_AUTHORIZATION="Bearer wrong-token")
        self.assertEqual(response.status_code, 401)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views.get_metrics_token", return_value="secret-token")
    def test_metrics_token_auth_missing(self, _token, _enabled):
        response = self.client.get("/saladbar/metrics/")
        self.assertEqual(response.status_code, 401)

    @patch("saladbar.views.get_metrics_enabled", return_value=True)
    @patch("saladbar.views._get_infra_cached", return_value=([], {"connected": False}))
    def test_metrics_forbidden_without_permission(self, _infra, _enabled):
        unprivileged = User.objects.create_user(username="noperm", password="testpass")
        self.client.login(username="noperm", password="testpass")
        response = self.client.get("/saladbar/metrics/")
        self.assertEqual(response.status_code, 403)
