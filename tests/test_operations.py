import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from celery import Celery
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_celery_beat.models import IntervalSchedule, PeriodicTask
from django_celery_results.models import TaskResult

from tests.test_views import _get_or_create_permissions

# A distinct app lets these tests catch accidental dispatch through current_app.
celery_app = Celery("saladbar-manual-run-tests", broker="memory://", set_as_current=False)


@override_settings(SALADBAR_CELERY_APP="tests.test_operations.celery_app")
class ManualRunTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        view_perm, manage_perm = _get_or_create_permissions()
        cls.viewer = get_user_model().objects.create_user("read-only")
        cls.viewer.user_permissions.add(view_perm)
        cls.manager = get_user_model().objects.create_user("manager")
        cls.manager.user_permissions.add(view_perm, manage_perm)
        cls.task = PeriodicTask.objects.create(
            name="Send report", task="test_app.send_report",
            interval=IntervalSchedule.objects.create(every=1, period="hours"),
            args='["daily"]', kwargs='{"recipients": ["team"]}',
            queue="reports", exchange="reporting", routing_key="report.daily",
            priority=0, expire_seconds=120,
            headers='{"correlation": "report-123", "periodic_task_name": "wrong-name"}',
        )

    def setUp(self):
        self.client.force_login(self.manager)

    def run_url(self):
        return f"/saladbar/tasks/{self.task.pk}/run/"

    @patch.object(celery_app, "send_task")
    def test_manual_run_uses_selected_app_and_all_delivery_options(self, send_task):
        response = self.client.post(self.run_url())
        self.assertEqual(response.status_code, 302)
        send_task.assert_called_once()
        args, options = send_task.call_args
        self.assertEqual(args[:3], (self.task.task, ("daily",), {"recipients": ["team"]}))
        self.assertEqual({key: options[key] for key in (
            "queue", "exchange", "routing_key", "priority", "expires", "headers",
        )}, {
            "queue": "reports", "exchange": "reporting", "routing_key": "report.daily",
            "priority": 0, "expires": 120,
            "headers": {"correlation": "report-123", "periodic_task_name": self.task.name},
        })
        self.task.refresh_from_db()
        self.assertIsNone(self.task.last_run_at)
        self.assertEqual(self.task.total_run_count, 0)
        self.assertEqual(json.loads(self.task.headers)["periodic_task_name"], "wrong-name")

    @patch.object(celery_app, "send_task")
    def test_absolute_expiry_is_preserved(self, send_task):
        expires = timezone.now() + timedelta(hours=1)
        PeriodicTask.objects.filter(pk=self.task.pk).update(expire_seconds=None, expires=expires)
        self.client.post(self.run_url())
        self.assertEqual(send_task.call_args.kwargs["expires"], expires)

    @patch.object(celery_app, "send_task")
    def test_unspecified_delivery_options_leave_app_routing_in_control(self, send_task):
        PeriodicTask.objects.filter(pk=self.task.pk).update(
            queue=None, exchange=None, routing_key=None, priority=None, expire_seconds=None,
        )
        self.client.post(self.run_url())
        for name in ("queue", "exchange", "routing_key", "priority", "expires"):
            self.assertNotIn(name, send_task.call_args.kwargs)

    @patch.object(celery_app, "send_task")
    def test_invalid_delivery_json_does_not_publish_or_disable_schedule(self, send_task):
        for field, value in [("args", "broken"), ("args", "{}"), ("kwargs", "[]"), ("headers", "[]")]:
            with self.subTest(field=field, value=value):
                PeriodicTask.objects.filter(pk=self.task.pk).update(args="[]", kwargs="{}", headers="{}")
                PeriodicTask.objects.filter(pk=self.task.pk).update(**{field: value})
                response = self.client.post(self.run_url())
                self.assertTrue(any("Failed to queue task" in str(m) for m in get_messages(response.wsgi_request)))
                self.task.refresh_from_db()
                self.assertTrue(self.task.enabled)
        send_task.assert_not_called()

    @patch.object(celery_app, "send_task")
    def test_viewer_cannot_run_task_or_see_run_controls(self, send_task):
        self.client.force_login(self.viewer)
        for url in ("/saladbar/tasks/", f"/saladbar/tasks/{self.task.pk}/"):
            self.assertNotContains(self.client.get(url), self.run_url())
        self.assertEqual(self.client.post(self.run_url()).status_code, 403)
        send_task.assert_not_called()

    def test_manager_sees_run_controls(self):
        for url in ("/saladbar/tasks/", f"/saladbar/tasks/{self.task.pk}/"):
            self.assertContains(self.client.get(url), self.run_url())


class PaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        view_perm, _ = _get_or_create_permissions()
        cls.viewer = get_user_model().objects.create_user("pagination-viewer")
        cls.viewer.user_permissions.add(view_perm)
        interval = IntervalSchedule.objects.create(every=1, period="hours")
        PeriodicTask.objects.bulk_create([
            PeriodicTask(name=f"Report & audit {n:03}", task=f"test_app.job_{n:03}", interval=interval)
            for n in range(55)
        ])
        TaskResult.objects.bulk_create([
            TaskResult(task_id=f"result-{task}-{n}", task_name=f"test_app.job_{task:03}",
                       status="SUCCESS" if n % 2 else "FAILURE", result="large payload" * 1000)
            for task in (0, 1, 54) for n in range(125)
        ])
        # Make ties intentional so pagination/history must use pk as a tie-breaker.
        TaskResult.objects.update(date_done=timezone.now())

    def setUp(self):
        self.client.force_login(self.viewer)

    def test_periodic_tasks_are_paginated_and_filters_survive_navigation(self):
        response = self.client.get("/saladbar/tasks/", {"search": "Report & audit", "enabled": "true"})
        self.assertEqual(len(response.context["tasks"]), 50)
        self.assertEqual(response.context["page_obj"].paginator.count, 55)
        next_url = response.context["next_page_url"]
        self.assertEqual(parse_qs(urlsplit(next_url).query), {
            "search": ["Report & audit"], "enabled": ["true"], "page": ["2"],
        })
        second = self.client.get("/saladbar/tasks/" + next_url)
        self.assertEqual(len(second.context["tasks"]), 5)
        self.assertIsNotNone(second.context["previous_page_url"])
        self.assertIsNone(second.context["next_page_url"])

    def test_history_query_only_materializes_ten_results_per_visible_task(self):
        with patch.object(TaskResult, "from_db", wraps=TaskResult.from_db) as from_db:
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get("/saladbar/tasks/")
        self.assertEqual(from_db.call_count, 20)  # Two visible names with history; third is on page 2.
        result_queries = [q["sql"] for q in queries if "django_celery_results_taskresult" in q["sql"]]
        self.assertEqual(len(result_queries), 1)
        self.assertIn("ROW_NUMBER() OVER", result_queries[0])
        self.assertNotIn('"result"', result_queries[0])
        for task in response.context["tasks"][:2]:
            latest = TaskResult.objects.filter(task_name=task.task).order_by("-date_done", "-pk")[:10]
            self.assertEqual(task.run_history, [r.status for r in latest])
            self.assertEqual(task.latest_result.pk, latest[0].pk)

    def test_result_pages_are_bounded_and_stably_ordered(self):
        first = self.client.get("/saladbar/results/", {"all": "1", "task_name": "job_000"})
        second = self.client.get("/saladbar/results/" + first.context["next_page_url"])
        self.assertEqual(len(first.context["results"]), 50)
        self.assertEqual(len(second.context["results"]), 50)
        self.assertEqual(first.context["page_obj"].paginator.count, 125)
        self.assertNotIn("all=", first.context["next_page_url"])
        first_ids = [r.pk for r in first.context["results"]]
        second_ids = [r.pk for r in second.context["results"]]
        expected = list(TaskResult.objects.filter(task_name="test_app.job_000")
                        .order_by("-date_done", "-pk").values_list("pk", flat=True)[:100])
        self.assertEqual(first_ids + second_ids, expected)
        self.assertIn("result", first.context["results"][0].get_deferred_fields())

    def test_invalid_page_parameters_and_empty_results(self):
        for path, last_page in [("/saladbar/tasks/", 2), ("/saladbar/results/", 8)]:
            for value, expected in [("bad", 1), ("0", last_page), ("99999", last_page)]:
                with self.subTest(path=path, value=value):
                    response = self.client.get(path, {"page": value})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.context["page_obj"].number, expected)
        response = self.client.get("/saladbar/results/", {"task_name": "does.not.exist"})
        self.assertEqual(response.context["page_obj"].paginator.count, 0)
        self.assertContains(response, "No task results.")
