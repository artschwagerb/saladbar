import fnmatch
import json
import logging
import re
import time as _time
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import redis
from celery.result import AsyncResult
from celery.utils.time import maybe_make_aware
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db.models import Count, F, Max, Q, Window
from django.db.models.functions import RowNumber, TruncDate, TruncHour, TruncMinute
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme
from django_celery_beat.models import PeriodicTask
from django_celery_results.models import TaskResult

from .conf import (
    get_api_result_truncation,
    get_base_template,
    get_broker_url,
    get_cache_ttl,
    get_celery_app,
    get_long_running_multiplier,
    get_max_result_records,
    get_max_runtime_records,
    get_metrics_enabled,
    get_metrics_token,
    get_on_schedule_multiplier,
    get_queue_names,
    get_stale_multiplier,
    get_task_history_limit,
)
from .schedules import schedule_window

# In-memory cache for expensive Celery inspector + Redis calls
_infra_cache = {"data": None, "ts": 0}

# Module-level Redis connection pool — shared across requests within a process.
# Lazily initialized on first use. The pool handles reconnection automatically.
_redis_pool = None

logger = logging.getLogger("saladbar")


def _ctx(extra=None):
    """Return a context dict with the base template and any extras merged in."""
    ctx = {"saladbar_base_template": get_base_template()}
    if extra:
        ctx.update(extra)
    return ctx


def _pagination_context(request, page):
    params = request.GET.copy()
    params.pop("page", None)
    params.pop("all", None)  # Legacy unpaginated results links still work.

    def page_url(number):
        params["page"] = number
        return "?" + params.urlencode()

    return {
        "page_obj": page,
        "previous_page_url": page_url(page.previous_page_number()) if page.has_previous() else None,
        "next_page_url": page_url(page.next_page_number()) if page.has_next() else None,
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_infra_cached(ttl=None):
    """Return cached (workers, redis_info) to avoid repeated inspector/Redis calls.

    Celery inspector issues 4 network RPCs (ping, active, reserved, stats)
    each with a 1s timeout — this is the single biggest latency source on
    the dashboard.  Cache the result for *ttl* seconds so back-to-back or
    auto-refresh page loads are fast.
    """
    if ttl is None:
        ttl = get_cache_ttl()
    now = _time.monotonic()
    if _infra_cache["data"] and (now - _infra_cache["ts"]) < ttl:
        return _infra_cache["data"]
    result = (_get_worker_info(), _get_redis_info())
    _infra_cache["data"] = result
    _infra_cache["ts"] = now
    return result


def _get_redis_client():
    """Return a Redis client backed by a shared connection pool.

    The pool is created once per process and reused across all requests,
    avoiding the overhead of opening/closing a connection on every call.
    """
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = redis.ConnectionPool.from_url(get_broker_url())
    return redis.Redis(connection_pool=_redis_pool)


def _get_redis_info():
    """Get Redis broker info for queue inspection."""
    try:
        r = _get_redis_client()
        info = r.info()
        # Check known Celery queue names directly instead of scanning all keys
        queue_lengths = {}
        for queue_name in get_queue_names():
            try:
                length = r.llen(queue_name)
                if length > 0:
                    queue_lengths[queue_name] = length
            except Exception:
                pass
        # Hit rate
        hits = info.get("keyspace_hits", 0)
        misses = info.get("keyspace_misses", 0)
        hit_rate = round(hits / (hits + misses) * 100, 1) if (hits + misses) else None

        # Memory headroom
        maxmemory = info.get("maxmemory", 0)
        used_memory = info.get("used_memory", 0)
        maxmemory_human = info.get("maxmemory_human", "")
        if maxmemory and used_memory:
            memory_pct = round(used_memory / maxmemory * 100, 1)
        else:
            memory_pct = None

        return {
            "connected": True,
            "version": info.get("redis_version", ""),
            "used_memory_human": info.get("used_memory_human", ""),
            "used_memory_bytes": info.get("used_memory", 0),
            "used_memory_peak_bytes": info.get("used_memory_peak", 0),
            "used_memory_peak_human": info.get("used_memory_peak_human", ""),
            "maxmemory_human": maxmemory_human,
            "memory_pct": memory_pct,
            "connected_clients": info.get("connected_clients", 0),
            "maxclients": info.get("maxclients", 0),
            "uptime_days": info.get("uptime_in_days", 0),
            "ops_per_sec": info.get("instantaneous_ops_per_sec", 0),
            "total_commands_processed": info.get("total_commands_processed", 0),
            "hit_rate": hit_rate,
            "evicted_keys": info.get("evicted_keys", 0),
            "rejected_connections": info.get("rejected_connections", 0),
            "total_connections_received": info.get("total_connections_received", 0),
            "queue_lengths": queue_lengths,
            "total_queued": sum(queue_lengths.values()),
        }
    except Exception:
        return {"connected": False}


def _get_worker_info():
    """Get active Celery worker info via inspect."""
    celery_app = get_celery_app()
    try:
        inspector = celery_app.control.inspect(timeout=1)
        ping = inspector.ping() or {}
        if not ping:
            return []
        active = inspector.active() or {}
        reserved = inspector.reserved() or {}
        stats = inspector.stats() or {}
        try:
            # Best-effort and shorter timeout so queue bindings don't slow the inspector.
            active_queues = celery_app.control.inspect(timeout=0.5).active_queues() or {}
        except Exception:
            active_queues = {}

        workers = []
        for name in set(list(active.keys()) + list(stats.keys()) + list(ping.keys())):
            w_stats = stats.get(name, {})
            pool = w_stats.get("pool", {})
            concurrency = pool.get("max-concurrency", 0) if isinstance(pool, dict) else 0
            active_count = len(active.get(name, []))
            utilization = round(active_count / concurrency * 100) if concurrency else 0
            workers.append({
                "name": name,
                "active_tasks": active_count,
                "active_task_list": active.get(name, []),
                "reserved_tasks": len(reserved.get(name, [])),
                "reserved_task_list": reserved.get(name, []),
                "concurrency": concurrency,
                "utilization": utilization,
                "pool_type": pool.get("implementation", "").rsplit(".", 1)[-1] if isinstance(pool, dict) else "",
                "prefetch_count": w_stats.get("prefetch_count", 0),
                "total_tasks": w_stats.get("total", {}) if isinstance(w_stats.get("total"), dict) else {},
                "queues": [
                    q.get("name") for q in active_queues.get(name, [])
                    if isinstance(q, dict) and q.get("name")
                ],
                "online": name in ping,
            })
        return workers
    except Exception:
        return []


def _get_in_flight_tasks(workers):
    """Extract all active and reserved tasks across workers."""
    active = []
    reserved = []
    for w in workers:
        for t in w.get("active_task_list", []):
            t["worker_name"] = w["name"]
            t["name"] = t.get("name") or t.get("type", "")
            t["type"] = t.get("type") or t["name"]
            active.append(t)
        for t in w.get("reserved_task_list", []):
            t["worker_name"] = w["name"]
            t["name"] = t.get("name") or t.get("type", "")
            t["type"] = t.get("type") or t["name"]
            reserved.append(t)
    return active, reserved


def _expand_crontab(ct):
    """Expand a crontab's hour and minute fields into sorted integer lists.

    Returns:
        tuple: (hours: list[int], minutes: list[int])

    Raises:
        ValueError: If the cron fields cannot be parsed.
    """
    hours = _parse_cron_field(ct.hour, 24)
    minutes = _parse_cron_field(ct.minute, 60)
    return hours, minutes


def _get_stale_tasks(periodic_tasks, now, windows=None):
    """Find tasks whose next expected dispatch has exceeded its grace period."""
    now = maybe_make_aware(now)
    stale_multiplier = get_stale_multiplier()
    stale = []
    for task in periodic_tasks:
        window = windows[task.pk] if windows is not None else schedule_window(task, now)
        if window is None or now <= window.deadline(stale_multiplier):
            continue
        stale.append({
            "task": task,
            "reason": "Overdue" if task.last_run_at else "Never executed",
            "overdue_hours": round((now - window.due).total_seconds() / 3600, 1),
        })
    return stale


def _get_periodic_health(periodic_tasks, now, windows=None):
    """Classify current schedule health without a fixed 24-hour cutoff."""
    now = maybe_make_aware(now)
    on_schedule_multiplier = get_on_schedule_multiplier()
    on_schedule = 0
    missed = 0
    never_run = 0
    for task in periodic_tasks:
        window = windows[task.pk] if windows is not None else schedule_window(task, now)
        if window is None:
            continue
        if not task.last_run_at:
            if now > window.deadline(on_schedule_multiplier):
                never_run += 1
            else:
                on_schedule += 1
        elif now <= window.deadline(on_schedule_multiplier):
            on_schedule += 1
        else:
            missed += 1
    return on_schedule, missed, never_run


def _parse_failure_exception(failure):
    """Return (exception type, message) from a Celery failure payload."""
    raw = failure.get("traceback") or failure.get("result") or ""
    raw = raw.strip() if isinstance(raw, str) else str(raw)
    message = ""

    # Celery's JSON result serialization stores {"exc_type", "exc_message"}.
    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            payload = None
        if isinstance(payload, dict) and payload.get("exc_type"):
            exc_type = str(payload["exc_type"])
            exc_message = payload.get("exc_message")
            if isinstance(exc_message, (list, tuple)):
                exc_message = ": ".join(str(part) for part in exc_message)
            message = str(exc_message)[:200] if exc_message else ""
            return exc_type, message

    exc_type = "Unknown Error"
    lines = raw.splitlines() if raw else []
    if lines:
        last_line = lines[-1].strip()
        match = re.match(r"^([\w.]+(?:Error|Exception|Warning|Timeout|Refused))", last_line)
        if match:
            exc_type = match.group(1)
            rest = last_line[match.end():].lstrip(": ").strip()
            message = rest[:200]
        elif ":" in last_line:
            head, _, tail = last_line.partition(":")
            exc_type = head.strip() or "Unknown Error"
            message = tail.strip()[:200]
    return exc_type, message


def _normalize_exception_name(exc_type):
    """Use the short class name so equivalent exceptions group together."""
    return exc_type.rsplit(".", 1)[-1] if "." in exc_type else exc_type


def _failure_display_name(failure):
    if failure.get("task_name"):
        return failure["task_name"]
    if failure.get("periodic_task_name"):
        return failure["periodic_task_name"]
    raw = failure.get("result") or ""
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if isinstance(payload, dict) and payload.get("exc_type") == "NotRegistered":
        exc_message = payload.get("exc_message")
        if isinstance(exc_message, (list, tuple)) and exc_message:
            return str(exc_message[0])
        if isinstance(exc_message, str):
            return exc_message
    return "Unknown task"


def _get_error_groups(failures):
    """Group failures by normalized exception type parsed from JSON or tracebacks."""
    groups = defaultdict(lambda: {
        "count": 0, "latest": None, "latest_id": None, "task_names": set(),
        "message": "", "full_exceptions": set(),
    })
    for f in failures:
        exc_type, message = _parse_failure_exception(f)
        short_name = _normalize_exception_name(exc_type)
        group = groups[short_name]
        group["count"] += 1
        group["full_exceptions"].add(exc_type)
        task_label = _failure_display_name(f)
        group["task_names"].add(task_label)
        if not group["message"] and message:
            group["message"] = message
        if group["latest"] is None or (f.get("date_done") and f["date_done"] > group["latest"]):
            group["latest"] = f.get("date_done")
            group["latest_id"] = f.get("id")

    result = []
    for exc_type, data in groups.items():
        full = sorted(data["full_exceptions"])
        result.append({
            "exception": exc_type,
            "full_exception": full[0] if len(full) == 1 and full[0] != exc_type else "",
            "message": data["message"],
            "count": data["count"],
            "affected_tasks": len(data["task_names"]),
            "latest": data["latest"],
            "latest_id": data["latest_id"],
        })
    return sorted(result, key=lambda x: -x["count"])


def _group_recent_failures(failures):
    """Collapse repeated failures by task and exception."""
    groups = {}
    for f in failures:
        exc_type, message = _parse_failure_exception(f)
        short_name = _normalize_exception_name(exc_type)
        display_name = f.get("display_task_name") or _failure_display_name(f)
        key = (display_name, short_name)
        group = groups.get(key)
        if group is None:
            group = {
                "display_task_name": display_name,
                "task_name": f.get("task_name") or "",
                "exception": short_name,
                "message": message,
                "count": 0,
                "latest": f.get("date_done"),
                "first": f.get("date_done"),
                "latest_id": f.get("id"),
            }
            groups[key] = group
        group["count"] += 1
        if not group["message"] and message:
            group["message"] = message
        done = f.get("date_done")
        if done and (group["latest"] is None or done > group["latest"]):
            group["latest"] = done
            group["latest_id"] = f.get("id")
        if done and (group["first"] is None or done < group["first"]):
            group["first"] = done
    return sorted(groups.values(), key=lambda g: g["latest"] or timezone.now(), reverse=True)


def _make_queue_resolver():
    """Return a task_name -> queue resolver based on Celery routing/config."""
    routing = getattr(settings, "CELERY_TASK_ROUTES", {})
    try:
        default_queue = get_celery_app().conf.task_default_queue or "celery"
    except Exception:
        default_queue = "celery"
    cache = {}

    def resolve(task_name):
        if task_name in cache:
            return cache[task_name]
        queue = default_queue
        for pattern, route in (routing or {}).items():
            if fnmatch.fnmatch(task_name, pattern):
                queue = route.get("queue", default_queue) if isinstance(route, dict) else default_queue
                break
        cache[task_name] = queue
        return queue

    return resolve


def _filter_results_by_queue(qs, queue):
    resolver = _make_queue_resolver()
    task_names = [
        name for name in qs.exclude(task_name__isnull=True).exclude(task_name="")
        .values_list("task_name", flat=True).distinct()
        if resolver(name) == queue
    ]
    return qs.filter(task_name__in=task_names)


def _format_age(delta):
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def _as_timezone(tz):
    if tz is None:
        return timezone.get_current_timezone()
    if isinstance(tz, str):
        return ZoneInfo(tz)
    return tz


def _parse_schedule_timeline(periodic_tasks, now=None):
    """Parse crontab schedules into a 24-hour timeline for the local day.

    Occurrences are evaluated in each task's own crontab timezone, honoring
    calendar restrictions (weekday, month day, month), then converted to the
    active Django timezone for display. High-frequency tasks (>2 runs per
    hour) are collapsed into a single entry per hour while retaining the
    actual run count in ``runs``.
    """
    now = timezone.localtime(now or timezone.now())
    display_tz = timezone.get_current_timezone()
    display_day = now.date()
    timeline = []
    for task in periodic_tasks:
        if not task.enabled or not task.crontab:
            continue
        try:
            schedule = task.schedule
            tz = _as_timezone(getattr(schedule, "tz", None))
            hours = sorted(schedule.hour)
            minutes = sorted(schedule.minute)
            day_of_week = set(schedule.day_of_week)
            day_of_month = set(schedule.day_of_month)
            month_of_year = set(schedule.month_of_year)
        except Exception:
            continue
        if not hours or not minutes:
            continue

        # Check adjacent task-local dates so offset shifts across midnight
        # still land in the displayed local day.
        slots_by_hour = defaultdict(list)
        for offset in (-1, 0, 1):
            task_day = display_day + timedelta(days=offset)
            if task_day.month not in month_of_year:
                continue
            if task_day.day not in day_of_month or (task_day.isoweekday() % 7) not in day_of_week:
                continue
            for h in hours:
                for m in minutes:
                    slot = datetime.combine(task_day, time(h, m), tzinfo=tz)
                    local_slot = slot.astimezone(display_tz)
                    if local_slot.date() == display_day:
                        slots_by_hour[local_slot.hour].append(local_slot.minute)

        runs_per_hour = len(minutes)
        minute_field = str(task.crontab.minute).strip()
        if runs_per_hour > 2:
            if minute_field == "*":
                freq_label = "every min"
            elif "/" in minute_field:
                freq_label = f"every {minute_field.split('/')[1]} min"
            else:
                freq_label = f"{runs_per_hour}x/hr"
            for h, mins in sorted(slots_by_hour.items()):
                timeline.append({
                    "name": task.name,
                    "task": task.task,
                    "pk": task.pk,
                    "hour": h,
                    "minute": 0,
                    "time_minutes": h * 60,
                    "collapsed": True,
                    "freq_label": freq_label,
                    "runs": len(mins),
                })
        else:
            for h, mins in sorted(slots_by_hour.items()):
                for m in sorted(mins):
                    timeline.append({
                        "name": task.name,
                        "task": task.task,
                        "pk": task.pk,
                        "hour": h,
                        "minute": m,
                        "time_minutes": h * 60 + m,
                        "collapsed": False,
                        "runs": 1,
                    })
    return sorted(timeline, key=lambda x: x["time_minutes"])


def _parse_cron_field(field, max_val):
    """Parse a crontab field like '0', '*/5', '1,15', or '3-59/5'.

    All returned values are guaranteed to be in the range [0, max_val).
    Out-of-bounds values from malformed crontab entries are silently dropped.
    """
    field = str(field).strip()
    if field == "*":
        return list(range(max_val))

    values = set()
    for part in field.split(","):
        part = part.strip()
        try:
            if "/" in part:
                base, step = part.split("/", 1)
                step = int(step)
                if step <= 0:
                    continue
                if base == "*":
                    start, end = 0, max_val - 1
                elif "-" in base:
                    start, end = (int(value) for value in base.split("-", 1))
                else:
                    start, end = int(base), max_val - 1
                values.update(range(start, end + 1, step))
            elif "-" in part:
                start, end = part.split("-", 1)
                values.update(range(int(start), int(end) + 1))
            else:
                values.add(int(part))
        except (ValueError, TypeError):
            logger.warning("Cron field part %r could not be parsed, skipping", part)
            continue

    # Filter to valid range [0, max_val)
    valid = sorted(v for v in values if 0 <= v < max_val)
    if len(valid) < len(values):
        logger.warning(
            "Cron field %r produced %d out-of-bounds value(s) (max_val=%d), dropped",
            field, len(values) - len(valid), max_val,
        )
    return valid


DASHBOARD_RANGES = {
    "1h": {"hours": 1, "bucket": "minute", "buckets": 60, "label": "Last 1 hour", "short": "1h"},
    "6h": {"hours": 6, "bucket": "hour", "buckets": 6, "label": "Last 6 hours", "short": "6h"},
    "24h": {"hours": 24, "bucket": "hour", "buckets": 24, "label": "Last 24 hours", "short": "24h"},
    "7d": {"hours": 168, "bucket": "day", "buckets": 7, "label": "Last 7 days", "short": "7d"},
}


def _range_start(now, conf):
    """Align the window start to the current bucket so chart labels are unique."""
    local = timezone.localtime(now)
    if conf["bucket"] == "minute":
        current = local.replace(second=0, microsecond=0)
        return current - timedelta(minutes=conf["buckets"] - 1)
    if conf["bucket"] == "hour":
        current = local.replace(minute=0, second=0, microsecond=0)
        return current - timedelta(hours=conf["buckets"] - 1)
    current = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return current - timedelta(days=conf["buckets"] - 1)


def _format_seconds(value):
    if value is None:
        return "—"
    if value == 0:
        return "0s"
    if value < 0.1:
        return "<0.1s"
    if value < 60:
        return f"{value:.1f}s"
    minutes, seconds = divmod(value, 60)
    return f"{int(minutes)}m {seconds:.1f}s"
DASHBOARD_SORTS = ("runs", "failures", "avg_runtime", "retries", "name")
DASHBOARD_PRESETS = ("all", "failing", "slow", "retrying", "schedule", "adhoc")
DASHBOARD_SLOW_SECONDS = 60


def _task_schedule_status(task, window, now):
    """Classify a single task's schedule health, matching dashboard counts."""
    if window is None:
        return None
    if not task.last_run_at and now > window.deadline(get_on_schedule_multiplier()):
        return "never_run"
    if now > window.deadline(get_stale_multiplier()):
        return "stale"
    if now > window.deadline(get_on_schedule_multiplier()):
        return "missed"
    return "on_schedule"


def _delta_meta(current, prior, higher_is_better=True, points=False):
    """Return display text/class comparing current to the prior window."""
    current = current or 0
    if not prior:
        if not current:
            return {"text": "no change vs prior", "class": "text-muted"}
        return {"text": "new in this window", "class": "text-muted"}
    change = current - prior
    if abs(change) < 1e-9:
        return {"text": "no change vs prior", "class": "text-muted"}
    sign = "+" if change > 0 else ""
    if points:
        text = f"{sign}{round(change, 1)} pts vs prior"
    else:
        pct = round(change / abs(prior) * 100, 1)
        text = f"{sign}{pct}% vs prior"
    if higher_is_better is None:
        css = "text-muted"
    elif (change > 0) == higher_is_better:
        css = "text-success"
    else:
        css = "text-danger"
    return {"text": text, "class": css}


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


@login_required
@permission_required("saladbar.can_view_saladbar", raise_exception=True)
def dashboard(request):
    now = timezone.now()
    current_tz = timezone.get_current_timezone()
    range_key = request.GET.get("range", "24h")
    if range_key not in DASHBOARD_RANGES:
        range_key = "24h"
    range_conf = DASHBOARD_RANGES[range_key]
    sort_key = request.GET.get("sort", "runs")
    if sort_key not in DASHBOARD_SORTS:
        sort_key = "runs"
    filter_task = request.GET.get("task", "").strip()
    filter_queue = request.GET.get("queue", "").strip()
    filter_worker = request.GET.get("worker", "").strip()
    preset_key = request.GET.get("preset", "all")
    if preset_key not in DASHBOARD_PRESETS:
        preset_key = "all"
    start = _range_start(now, range_conf)

    def task_scope(qs):
        if filter_task:
            qs = qs.filter(task_name__icontains=filter_task)
        if filter_worker:
            qs = qs.filter(worker__icontains=filter_worker)
        if filter_queue:
            qs = _filter_results_by_queue(qs, filter_queue)
        return qs

    results_qs = task_scope(TaskResult.objects.filter(date_done__gte=start))
    stats = results_qs.aggregate(
        total=Count("id"),
        successes=Count("id", filter=Q(status="SUCCESS")),
        failures=Count("id", filter=Q(status="FAILURE")),
        retries=Count("id", filter=Q(status="RETRY")),
    )
    total = stats["total"]
    successes = stats["successes"]
    failures = stats["failures"]
    retries = stats["retries"]
    success_rate = round(successes / total * 100, 1) if total else 0
    failure_rate = round(failures / total * 100, 1) if total else 0

    task_runtimes = defaultdict(list)
    all_runtimes = []
    for created, done, name in (
        results_qs.filter(status="SUCCESS", date_created__isnull=False, date_done__isnull=False)
        .order_by("-date_done")
        .values_list("date_created", "date_done", "task_name")[:get_max_runtime_records()]
    ):
        if done and created:
            secs = (done - created).total_seconds()
            task_runtimes[name].append(secs)
            all_runtimes.append(secs)
    avg_runtime_s = round(sum(all_runtimes) / len(all_runtimes), 1) if all_runtimes else 0

    last_1h = now - timedelta(hours=1)
    one_hour_qs = task_scope(TaskResult.objects.filter(date_done__gte=last_1h))
    total_1h = one_hour_qs.count()
    throughput = round(total_1h / 60, 1)

    window_length = now - start
    prior_start = start - window_length
    prior_qs = task_scope(
        TaskResult.objects.filter(date_done__gte=prior_start, date_done__lt=start)
    )
    prior_stats = prior_qs.aggregate(
        total=Count("id"),
        successes=Count("id", filter=Q(status="SUCCESS")),
        failures=Count("id", filter=Q(status="FAILURE")),
        retries=Count("id", filter=Q(status="RETRY")),
    )
    prior_total = prior_stats["total"]
    prior_success_rate = (
        round(prior_stats["successes"] / prior_total * 100, 1) if prior_total else 0
    )
    prior_rows = (
        prior_qs.filter(status="SUCCESS", date_created__isnull=False, date_done__isnull=False)
        .order_by("-date_done")
        .values_list("date_created", "date_done")[:get_max_runtime_records()]
    )
    prior_runtimes = [
        (done - created).total_seconds() for created, done in prior_rows if done and created
    ]
    prior_avg_runtime = (
        round(sum(prior_runtimes) / len(prior_runtimes), 1) if prior_runtimes else 0
    )
    prior_1h = task_scope(
        TaskResult.objects.filter(
            date_done__gte=last_1h - timedelta(hours=1), date_done__lt=last_1h
        )
    )
    prior_throughput = round(prior_1h.count() / 60, 1)

    resolve_queue = _make_queue_resolver()

    periodic_tasks = list(
        PeriodicTask.objects.select_related("interval", "crontab", "solar", "clocked")
        .order_by("name")
    )
    enabled_count = sum(1 for t in periodic_tasks if t.enabled)
    disabled_count = sum(1 for t in periodic_tasks if not t.enabled)
    windows = {task.pk: schedule_window(task, now) for task in periodic_tasks}
    stale_tasks = _get_stale_tasks(periodic_tasks, now, windows)
    periodic_on_schedule, periodic_missed, periodic_never_run = _get_periodic_health(
        periodic_tasks, now, windows
    )
    schedule_info = {}
    periodic_by_task = {}
    status_tasks = defaultdict(list)
    for task in periodic_tasks:
        window = windows[task.pk]
        status = _task_schedule_status(task, window, now)
        if status:
            status_tasks[status].append(task)
        schedule_info[task.pk] = {
            "status": status,
            "next_due": window.due if window else None,
        }
        periodic_by_task.setdefault(task.task, task)

    task_count_rows = (
        results_qs.exclude(task_name__isnull=True).exclude(task_name="")
        .values("task_name")
        .annotate(
            runs=Count("id"),
            successes=Count("id", filter=Q(status="SUCCESS")),
            failures=Count("id", filter=Q(status="FAILURE")),
            retries=Count("id", filter=Q(status="RETRY")),
            last_failure=Max("date_done", filter=Q(status="FAILURE")),
        )
    )
    prior_task_stats = {
        row["task_name"]: row
        for row in prior_qs.exclude(task_name__isnull=True).exclude(task_name="")
        .values("task_name")
        .annotate(runs=Count("id"), failures=Count("id", filter=Q(status="FAILURE")))
    }

    task_rows = []
    for row in task_count_rows:
        name = row["task_name"]
        runs = row["runs"] or 0
        failure_rate_row = round(row["failures"] / runs * 100, 1) if runs else 0
        retry_rate_row = round(row["retries"] / runs * 100, 1) if runs else 0
        times = task_runtimes.get(name)
        avg_s = round(sum(times) / len(times), 1) if times else None
        prior = prior_task_stats.get(name)
        if prior and prior["runs"]:
            prior_failure_rate = round(prior["failures"] / prior["runs"] * 100, 1)
            if failure_rate_row > prior_failure_rate + 2:
                trend = "worsening"
            elif failure_rate_row < prior_failure_rate - 2:
                trend = "improving"
            else:
                trend = "stable"
        else:
            trend = "new"
        periodic = periodic_by_task.get(name)
        sched = schedule_info.get(periodic.pk) if periodic else None
        next_due = sched["next_due"] if sched else None
        task_rows.append({
            "task_name": name,
            "runs": runs,
            "successes": row["successes"],
            "failures": row["failures"],
            "retries": row["retries"],
            "failure_rate": failure_rate_row,
            "retry_rate": retry_rate_row,
            "avg_runtime": avg_s,
            "avg_runtime_display": _format_seconds(avg_s),
            "last_failure": row["last_failure"],
            "trend": trend,
            "queue": resolve_queue(name),
            "periodic_pk": periodic.pk if periodic else None,
            "periodic_name": periodic.name if periodic else None,
            "schedule_status": sched["status"] if sched else None,
            "next_due": next_due,
            "next_due_overdue": bool(next_due and next_due <= now),
        })

    if preset_key == "failing":
        task_rows = [r for r in task_rows if r["failures"] > 0]
    elif preset_key == "slow":
        task_rows = [
            r for r in task_rows
            if r["avg_runtime"] is not None and r["avg_runtime"] >= DASHBOARD_SLOW_SECONDS
        ]
    elif preset_key == "retrying":
        task_rows = [r for r in task_rows if r["retries"] > 0]
    elif preset_key == "schedule":
        task_rows = [
            r for r in task_rows
            if r["schedule_status"] in ("missed", "stale", "never_run")
        ]
    elif preset_key == "adhoc":
        task_rows = [r for r in task_rows if not r["periodic_pk"]]

    if sort_key == "failures":
        task_rows.sort(key=lambda r: (-r["failures"], -r["failure_rate"], -r["runs"], r["task_name"]))
    elif sort_key == "avg_runtime":
        # Prefer tasks with at least two runs so one-off jobs don't top "slowest".
        task_rows.sort(key=lambda r: (
            r["runs"] < 2, r["avg_runtime"] is None, -(r["avg_runtime"] or 0),
            -r["runs"], r["task_name"],
        ))
    elif sort_key == "retries":
        task_rows.sort(key=lambda r: (-r["retries"], -r["runs"], r["task_name"]))
    elif sort_key == "name":
        task_rows.sort(key=lambda r: r["task_name"].lower())
    else:
        task_rows.sort(key=lambda r: (-r["runs"], -r["failures"], r["task_name"]))
    task_row_total = len(task_rows)
    task_rows = task_rows[:25]

    queue_stats = defaultdict(lambda: {"total": 0, "success": 0, "failure": 0, "runtimes": []})
    for name, created, done, status in results_qs.values_list(
        "task_name", "date_created", "date_done", "status"
    )[:get_max_result_records()]:
        if not name:
            continue
        queue = resolve_queue(name)
        queue_stats[queue]["total"] += 1
        if status == "SUCCESS":
            queue_stats[queue]["success"] += 1
        elif status == "FAILURE":
            queue_stats[queue]["failure"] += 1
        if created and done and status == "SUCCESS":
            queue_stats[queue]["runtimes"].append((done - created).total_seconds())

    queue_summary = []
    for q_name, q_data in sorted(queue_stats.items()):
        rt = q_data["runtimes"]
        queue_summary.append({
            "name": q_name,
            "total": q_data["total"],
            "success": q_data["success"],
            "failure": q_data["failure"],
            "success_rate": round(q_data["success"] / q_data["total"] * 100, 1) if q_data["total"] else 0,
            "avg_runtime": round(sum(rt) / len(rt), 1) if rt else 0,
            "avg_runtime_display": _format_seconds(round(sum(rt) / len(rt), 1) if rt else 0),
        })

    workers, redis_info = _get_infra_cached()
    active_tasks, reserved_tasks = _get_in_flight_tasks(workers)
    if filter_worker:
        worker_needle = filter_worker.lower()
        active_tasks = [
            t for t in active_tasks
            if worker_needle in (t.get("worker_name") or "").lower()
        ]
        reserved_tasks = [
            t for t in reserved_tasks
            if worker_needle in (t.get("worker_name") or "").lower()
        ]

    long_running_multiplier = get_long_running_multiplier()
    for t in active_tasks:
        task_name = t.get("name") or t.get("type", "")
        avg_times = task_runtimes.get(task_name)
        time_start = t.get("time_start")
        if time_start:
            running_secs = max(0.0, now.timestamp() - time_start)
            t["running_seconds"] = round(running_secs, 1)
        if avg_times:
            avg_secs = sum(avg_times) / len(avg_times)
            t["avg_runtime"] = round(avg_secs, 1)
            if (time_start and t["running_seconds"] > avg_secs * long_running_multiplier
                    and avg_secs > 5):
                t["long_running"] = True

    queue_active = Counter()
    for t in active_tasks + reserved_tasks:
        routing_key = (t.get("delivery_info") or {}).get("routing_key")
        if routing_key:
            queue_active[routing_key] += 1

    queue_lengths = redis_info.get("queue_lengths", {}) if redis_info.get("connected") else {}
    queue_by_name = {q["name"]: q for q in queue_summary}
    live_queues = []
    for name in sorted(set(queue_by_name) | set(queue_lengths)):
        q = queue_by_name.get(name)
        depth = queue_lengths.get(name, 0)
        active_count = queue_active.get(name, 0)
        live_queues.append({
            "name": name,
            "depth": depth,
            "active_count": active_count,
            "idle_backlog": depth > 0 and active_count == 0,
            "total": q["total"] if q else 0,
            "success_rate": q["success_rate"] if q else 0,
            "avg_runtime": q["avg_runtime"] if q else 0,
            "avg_runtime_display": q["avg_runtime_display"] if q else "—",
            "failures": q["failure"] if q else 0,
        })

    bucket = range_conf["bucket"]

    def trunc_expr(field):
        if bucket == "minute":
            return TruncMinute(field, tzinfo=current_tz)
        if bucket == "hour":
            return TruncHour(field, tzinfo=current_tz)
        return TruncDate(field, tzinfo=current_tz)

    flow_rows = {
        row["bucket"]: row
        for row in results_qs.annotate(bucket=trunc_expr("date_done")).values("bucket").annotate(
            successes=Count("id", filter=Q(status="SUCCESS")),
            failures=Count("id", filter=Q(status="FAILURE")),
            retries=Count("id", filter=Q(status="RETRY")),
        ).order_by("bucket")
    }
    created_qs = task_scope(
        TaskResult.objects.filter(date_created__gte=start, date_created__lte=now)
    )
    created_rows = {
        row["bucket"]: row["created"]
        for row in created_qs.annotate(bucket=trunc_expr("date_created")).values("bucket")
        .annotate(created=Count("id")).order_by("bucket")
    }
    flow_buckets = sorted(set(flow_rows) | set(created_rows))
    flow_labels, flow_success, flow_failure, flow_retries, flow_created = [], [], [], [], []
    flow_table_rows = []
    for flow_bucket in flow_buckets:
        row = flow_rows.get(flow_bucket, {})
        if bucket == "day":
            label = flow_bucket.strftime("%b %d")
        else:
            label = timezone.localtime(flow_bucket).strftime("%H:%M")
        success_count = row.get("successes", 0)
        failure_count = row.get("failures", 0)
        retry_count = row.get("retries", 0)
        created_count = created_rows.get(flow_bucket, 0)
        flow_labels.append(label)
        flow_success.append(success_count)
        flow_failure.append(failure_count)
        flow_retries.append(retry_count)
        flow_created.append(created_count)
        flow_table_rows.append({
            "label": label,
            "successes": success_count,
            "failures": failure_count,
            "retries": retry_count,
            "created": created_count,
            "net_gap": created_count - (success_count + failure_count + retry_count),
        })
    has_flow_data = bool(flow_labels)
    flow_partial = False
    if flow_buckets:
        now_local = timezone.localtime(now)
        if bucket == "minute":
            current_bucket = now_local.replace(second=0, microsecond=0)
        elif bucket == "hour":
            current_bucket = now_local.replace(minute=0, second=0, microsecond=0)
        else:
            current_bucket = now_local.date()
        flow_partial = flow_buckets[-1] == current_bucket
    flow_peak_failure = None
    if flow_failure and max(flow_failure) > 0:
        idx = max(range(len(flow_failure)), key=lambda i: flow_failure[i])
        flow_peak_failure = {
            "index": idx,
            "label": flow_labels[idx],
            "value": flow_failure[idx],
        }
    flow_peak_gap = None
    if flow_table_rows:
        idx = max(range(len(flow_table_rows)), key=lambda i: flow_table_rows[i]["net_gap"])
        if flow_table_rows[idx]["net_gap"] > 0:
            flow_peak_gap = {
                "index": idx,
                "label": flow_labels[idx],
                "value": flow_table_rows[idx]["net_gap"],
            }

    failure_limit = get_max_result_records()
    recent_failure_qs = list(
        results_qs.filter(status="FAILURE").order_by("-date_done")[:failure_limit]
        .values("id", "task_name", "periodic_task_name", "date_done", "result", "traceback")
    )
    failure_groups_capped = failures > len(recent_failure_qs)

    for failure in recent_failure_qs:
        failure["display_task_name"] = _failure_display_name(failure)
    error_groups = _get_error_groups(recent_failure_qs)
    recent_failures = recent_failure_qs[:10]
    recent_failure_groups = _group_recent_failures(recent_failure_qs)[:12]

    logs_url = reverse("saladbar:result-list")

    def logs_link(**extra):
        params = {}
        if filter_task:
            params["task_name"] = filter_task
        if filter_queue:
            params["queue"] = filter_queue
        if filter_worker:
            params["worker"] = filter_worker
        params.update({k: v for k, v in extra.items() if v is not None and v != ""})
        return logs_url + ("?" + urlencode(params) if params else "")

    attention_items = []
    schedule_labels = {
        "stale": ("danger", "stale"),
        "missed": ("warning", "missed a window"),
        "never_run": ("warning", "never ran and are overdue"),
    }
    for status_key, (severity, label) in schedule_labels.items():
        tasks_for_status = status_tasks.get(status_key, [])
        if not tasks_for_status:
            continue
        detail = ", ".join(task.name for task in tasks_for_status[:3])
        if len(tasks_for_status) > 3:
            detail += f" +{len(tasks_for_status) - 3} more"
        overdue_ages = [
            (now - windows[task.pk].due)
            for task in tasks_for_status
            if windows.get(task.pk) and windows[task.pk].due <= now
        ]
        if overdue_ages:
            detail += f" · max overdue {_format_age(max(overdue_ages))}"
        count = len(tasks_for_status)
        attention_items.append({
            "severity": severity,
            "title": f"{count} periodic task{'' if count == 1 else 's'} {label}",
            "detail": detail,
            "url": reverse("saladbar:task-list"),
        })
    if failures:
        groups_text = ""
        if error_groups:
            groups_text = f" across {len(error_groups)} error group{'' if len(error_groups) == 1 else 's'}: " + ", ".join(
                g["exception"] for g in error_groups[:3]
            )
        attention_items.append({
            "severity": "danger",
            "title": f"{failures} failure{'' if failures == 1 else 's'} in {range_conf['label'].lower()}",
            "detail": groups_text.strip(" :"),
            "url": "#failures",
        })
    if retries:
        attention_items.append({
            "severity": "warning",
            "title": f"{retries} retr{'y' if retries == 1 else 'ies'} in {range_conf['label'].lower()}",
            "detail": f"{round(retries / total * 100, 1) if total else 0}% of executions",
            "url": logs_link(status="RETRY"),
        })
    if redis_info.get("connected") and redis_info.get("total_queued"):
        queued = redis_info["total_queued"]
        idle_queues = [q for q in live_queues if q["idle_backlog"]]
        detail = ", ".join(f"{k}: {v}" for k, v in queue_lengths.items())
        if idle_queues:
            idle_parts = []
            for q in idle_queues:
                part = q["name"]
                if q["total"] == 0:
                    part += " (0 executions in range)"
                idle_parts.append(part)
            detail += " — no in-flight tasks on " + ", ".join(idle_parts)
        attention_items.append({
            "severity": "danger" if (queued > 100 or idle_queues) else "warning",
            "title": f"{queued} message{'' if queued == 1 else 's'} queued in broker",
            "detail": detail,
            "url": "#live-ops",
        })
    long_running_active = [t for t in active_tasks if t.get("long_running")]
    if long_running_active:
        attention_items.append({
            "severity": "warning",
            "title": f"{len(long_running_active)} long-running task{'' if len(long_running_active) == 1 else 's'}",
            "detail": ", ".join(t.get("name", "") for t in long_running_active[:3]),
            "url": "#currently-running",
        })

    for row in task_rows:
        try:
            row["detail_url"] = reverse("saladbar:task-detail-by-name", args=[row["task_name"]])
        except Exception:
            row["detail_url"] = logs_link(task_name=row["task_name"])

    date_from = timezone.localtime(start).date().isoformat()
    start_local = timezone.localtime(start)
    context = _ctx({
        "range_key": range_key,
        "range_label": range_conf["label"],
        "range_bucket": range_conf["bucket"],
        "range_window_label": f"{start_local.strftime('%b %d %H:%M')} – now",
        "range_note": (
            f"{range_conf['label']} uses {range_conf['buckets']} aligned {range_conf['bucket']} "
            f"buckets ending at the current {range_conf['bucket']}: "
            f"{start_local.strftime('%b %d %H:%M')} – now."
        ),
        "range_tabs": [
            {"key": key, "short": conf["short"], "label": conf["label"]}
            for key, conf in DASHBOARD_RANGES.items()
        ],
        "filter_task": filter_task,
        "filter_queue": filter_queue,
        "filter_worker": filter_worker,
        "preset_key": preset_key,
        "preset_options": [
            ("all", "All"),
            ("failing", "Failing"),
            ("slow", f"Slow (≥{DASHBOARD_SLOW_SECONDS}s)"),
            ("retrying", "Retrying"),
            ("schedule", "Schedule issues"),
            ("adhoc", "Ad-hoc"),
        ],
        "prior_total": prior_total,
        "prior_success_rate": prior_success_rate,
        "prior_failures": prior_stats["failures"],
        "prior_retries": prior_stats["retries"],
        "prior_avg_runtime": prior_avg_runtime,
        "prior_throughput": prior_throughput,
        "sort_key": sort_key,
        "sort_options": [
            ("runs", "Runs"),
            ("failures", "Failures"),
            ("avg_runtime", "Avg runtime"),
            ("retries", "Retries"),
            ("name", "Name"),
        ],
        "total": total,
        "successes": successes,
        "failures": failures,
        "retries": retries,
        "success_rate": success_rate,
        "failure_rate": failure_rate,
        "avg_runtime_s": avg_runtime_s,
        "throughput": throughput,
        "delta_tasks": _delta_meta(total, prior_total, higher_is_better=None),
        "delta_success": _delta_meta(success_rate, prior_success_rate, True, points=True),
        "delta_failures": _delta_meta(failures, prior_stats["failures"], False),
        "delta_retries": _delta_meta(retries, prior_stats["retries"], False),
        "delta_avg_runtime": _delta_meta(avg_runtime_s, prior_avg_runtime, False),
        "delta_throughput": _delta_meta(throughput, prior_throughput, True),
        # Backwards-compatible context keys used by older tests/integrations.
        "total_24h": total,
        "success_rate_24h": success_rate,
        "failure_24h": failures,
        "total_retries_24h": retries,
        "task_rows": task_rows,
        "task_row_total": task_row_total,
        "periodic_task_count": len(periodic_tasks),
        "enabled_count": enabled_count,
        "disabled_count": disabled_count,
        "periodic_on_schedule": periodic_on_schedule,
        "periodic_missed": periodic_missed,
        "periodic_never_run": periodic_never_run,
        "stale_tasks": stale_tasks,
        "attention_items": attention_items,
        "flow_labels": json.dumps(flow_labels),
        "flow_success": json.dumps(flow_success),
        "flow_failure": json.dumps(flow_failure),
        "flow_retries": json.dumps(flow_retries),
        "flow_created": json.dumps(flow_created),
        "flow_table_rows": flow_table_rows,
        "flow_peak_failure": flow_peak_failure,
        "flow_peak_gap": flow_peak_gap,
        "has_flow_data": has_flow_data,
        "flow_partial": flow_partial,
        "error_groups": error_groups,
        "recent_failures": recent_failures,
        "recent_failure_groups": recent_failure_groups,
        "failure_groups_capped": failure_groups_capped,
        "failure_groups_scanned": len(recent_failure_qs),
        "failure_limit": failure_limit,
        "workers": workers,
        "active_tasks": active_tasks,
        "reserved_tasks": reserved_tasks,
        "long_running_multiplier": long_running_multiplier,
        "redis_info": redis_info,
        "queue_summary": queue_summary,
        "live_queues": live_queues,
        "logs_all_url": logs_link(date_from=date_from),
        "logs_success_url": logs_link(status="SUCCESS", date_from=date_from),
        "logs_failure_url": logs_link(status="FAILURE", date_from=date_from),
        "logs_retry_url": logs_link(status="RETRY", date_from=date_from),
        "logs_task_base_url": logs_link(),
        "updated_at": now,
        "display_timezone": timezone.get_current_timezone_name(),
    })
    return render(request, "saladbar/dashboard.html", context)


@login_required
@permission_required("saladbar.can_view_saladbar", raise_exception=True)
def task_list(request):
    qs = PeriodicTask.objects.select_related("interval", "crontab", "solar", "clocked").order_by("name", "pk")

    # Server-side filters
    filter_enabled = request.GET.get("enabled", "")
    filter_search = request.GET.get("search", "")
    filter_type = request.GET.get("type", "")

    if filter_enabled == "true":
        qs = qs.filter(enabled=True)
    elif filter_enabled == "false":
        qs = qs.filter(enabled=False)

    if filter_search:
        qs = qs.filter(name__icontains=filter_search)

    if filter_type == "interval":
        qs = qs.filter(interval__isnull=False)
    elif filter_type == "crontab":
        qs = qs.filter(crontab__isnull=False)
    elif filter_type == "solar":
        qs = qs.filter(solar__isnull=False)
    elif filter_type == "clocked":
        qs = qs.filter(clocked__isnull=False)

    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    tasks = list(page.object_list)

    # Bulk-fetch latest result and run history to avoid N+1 queries
    task_names = {task.task for task in tasks}
    latest_results = {}
    run_histories = defaultdict(list)

    if task_names:
        for result in (
            TaskResult.objects.filter(task_name__in=task_names)
            .only("task_name", "status", "date_done")
            .annotate(history_rank=Window(
                expression=RowNumber(),
                partition_by=[F("task_name")],
                order_by=[F("date_done").desc(), F("pk").desc()],
            ))
            .filter(history_rank__lte=10)
            .order_by("task_name", "-date_done", "-pk")
        ):
            name = result.task_name
            if name not in latest_results:
                latest_results[name] = result
            if len(run_histories[name]) < 10:
                run_histories[name].append(result.status)

    for task in tasks:
        task.latest_result = latest_results.get(task.task)
        task.run_history = run_histories.get(task.task, [])

    # Today's schedule timeline now lives with periodic tasks.
    now = timezone.now()
    timeline_tasks = list(
        PeriodicTask.objects.select_related("interval", "crontab", "solar", "clocked")
        .order_by("name")
    )
    schedule_timeline = _parse_schedule_timeline(timeline_tasks, now)
    timeline_by_hour = defaultdict(list)
    for entry in schedule_timeline:
        timeline_by_hour[entry["hour"]].append(entry)
    timeline_hours = [
        {
            "hour": h,
            "label": f"{h:02d}:00",
            "tasks": timeline_by_hour.get(h, []),
            "count": len(timeline_by_hour.get(h, [])),
        }
        for h in range(24)
    ]

    return render(request, "saladbar/task_list.html", _ctx({
        "tasks": tasks,
        "filter_enabled": filter_enabled,
        "filter_search": filter_search,
        "filter_type": filter_type,
        "schedule_timeline": schedule_timeline,
        "schedule_execution_count": sum(entry.get("runs", 1) for entry in schedule_timeline),
        "timeline_hours": timeline_hours,
        "current_hour": timezone.localtime(now).hour,
        "display_timezone": timezone.get_current_timezone_name(),
        **_pagination_context(request, page),
    }))


@login_required
@permission_required("saladbar.can_view_saladbar", raise_exception=True)
def task_detail(request, pk):
    task = get_object_or_404(PeriodicTask.objects.select_related("interval", "crontab", "solar", "clocked"), pk=pk)
    return _render_task_detail(request, task)


@login_required
@permission_required("saladbar.can_view_saladbar", raise_exception=True)
def task_detail_by_name(request, task_name):
    task = get_object_or_404(PeriodicTask.objects.select_related("interval", "crontab", "solar", "clocked"), task=task_name)
    return _render_task_detail(request, task)


def _render_task_detail(request, task):
    now = timezone.now()
    results = list(
        TaskResult.objects.filter(task_name=task.task)
        .order_by("-date_done")[:get_task_history_limit()]
    )

    # Runtime stats + chart data
    runtimes = []
    runtime_chart_labels = []
    runtime_chart_data = []
    for r in reversed(results):  # Oldest first for chart
        if r.date_created and r.date_done and r.status == "SUCCESS":
            secs = round((r.date_done - r.date_created).total_seconds(), 1)
            runtimes.append(secs)
            runtime_chart_labels.append(timezone.localtime(r.date_done).strftime("%m/%d %H:%M"))
            runtime_chart_data.append(secs)
        elif r.status == "FAILURE":
            runtime_chart_labels.append(
                timezone.localtime(r.date_done).strftime("%m/%d %H:%M") if r.date_done else "?"
            )
            runtime_chart_data.append(None)  # Gap in line

    avg_runtime = round(sum(runtimes) / len(runtimes), 1) if runtimes else 0
    min_runtime = round(min(runtimes), 1) if runtimes else 0
    max_runtime = round(max(runtimes), 1) if runtimes else 0

    success_count = sum(1 for r in results if r.status == "SUCCESS")
    failure_count = sum(1 for r in results if r.status == "FAILURE")
    retry_count = sum(1 for r in results if r.status == "RETRY")

    window = schedule_window(task, now)
    next_due = window.due if window else None
    next_due_overdue = bool(next_due and next_due <= now)
    task_health = _task_schedule_status(task, window, now)

    return render(request, "saladbar/task_detail.html", _ctx({
        "task": task,
        "results": results,
        "avg_runtime": avg_runtime,
        "min_runtime": min_runtime,
        "max_runtime": max_runtime,
        "success_count": success_count,
        "failure_count": failure_count,
        "retry_count": retry_count,
        "next_due": next_due,
        "next_due_overdue": next_due_overdue,
        "task_health": task_health,
        "runtime_chart_labels": json.dumps(runtime_chart_labels),
        "runtime_chart_data": json.dumps(runtime_chart_data),
    }))


@login_required
@permission_required("saladbar.can_manage_saladbar", raise_exception=True)
def task_run(request, pk):
    if request.method != "POST":
        return redirect("saladbar:dashboard")

    task = get_object_or_404(PeriodicTask, pk=pk)
    try:
        args = json.loads(task.args or "[]")
        kwargs = json.loads(task.kwargs or "{}")
        headers = json.loads(task.headers or "{}")
        if not isinstance(args, list) or not isinstance(kwargs, dict) or not isinstance(headers, dict):
            raise ValueError("Task args must be a JSON list; kwargs and headers must be JSON objects")
        # Match Beat's delivery options without constructing a ModelEntry,
        # which can modify the schedule when it encounters invalid data.
        options = {
            name: getattr(task, name)
            for name in ("queue", "exchange", "routing_key", "priority")
            if getattr(task, name) is not None
        }
        if task.expires_ is not None:
            options["expires"] = task.expires_
        headers["periodic_task_name"] = task.name
        options["headers"] = headers
        celery_app = get_celery_app()
        celery_app.signature(task.task, args=args, kwargs=kwargs).apply_async(**options)
        messages.success(request, f"Task '{task.name}' has been queued.")
    except Exception as e:
        messages.error(request, f"Failed to queue task: {e}")

    next_url = request.POST.get("next", "")
    if not next_url or not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect("saladbar:task-list")
    return redirect(next_url)


@login_required
@permission_required("saladbar.can_manage_saladbar", raise_exception=True)
def task_revoke(request, task_id):
    """Revoke a running or queued task."""
    if request.method != "POST":
        return redirect("saladbar:dashboard")
    celery_app = get_celery_app()
    terminate = request.POST.get("terminate") == "1"
    try:
        celery_app.control.revoke(task_id, terminate=terminate)
        messages.success(request, f"Task {task_id[:12]}... has been revoked{' (terminated)' if terminate else ''}.")
    except Exception as e:
        messages.error(request, f"Failed to revoke task: {e}")

    next_url = request.POST.get("next", "")
    if not next_url or not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect("saladbar:dashboard")
    return redirect(next_url)


@login_required
@permission_required("saladbar.can_view_saladbar", raise_exception=True)
def result_list(request):
    qs = TaskResult.objects.only(
        "task_name", "task_id", "status", "date_created", "date_done", "worker"
    ).order_by("-date_done", "-pk")

    # Server-side filters
    filter_status = request.GET.get("status", "")
    filter_task_name = request.GET.get("task_name", "")
    filter_date_from = request.GET.get("date_from", "")
    filter_date_to = request.GET.get("date_to", "")
    filter_queue = request.GET.get("queue", "").strip()
    filter_worker = request.GET.get("worker", "").strip()

    def day_start(day):
        naive = datetime.combine(day, time.min)
        if settings.USE_TZ:
            return timezone.make_aware(naive, timezone.get_current_timezone())
        return naive

    if filter_status:
        qs = qs.filter(status=filter_status)
    if filter_task_name:
        qs = qs.filter(task_name__icontains=filter_task_name)
    if filter_worker:
        qs = qs.filter(worker__icontains=filter_worker)
    if filter_queue:
        qs = _filter_results_by_queue(qs, filter_queue)
    if filter_date_from:
        date_from = parse_date(filter_date_from)
        if date_from:
            qs = qs.filter(date_done__gte=day_start(date_from))
    if filter_date_to:
        date_to = parse_date(filter_date_to)
        if date_to:
            # Include the whole end date in the active timezone.
            qs = qs.filter(date_done__lt=day_start(date_to + timedelta(days=1)))

    page = Paginator(qs, 50).get_page(request.GET.get("page"))

    dashboard_params = {}
    if filter_task_name:
        dashboard_params["task"] = filter_task_name
    if filter_queue:
        dashboard_params["queue"] = filter_queue
    if filter_worker:
        dashboard_params["worker"] = filter_worker
    dashboard_url = reverse("saladbar:dashboard")
    if dashboard_params:
        dashboard_url += "?" + urlencode(dashboard_params)

    return render(request, "saladbar/result_list.html", _ctx({
        "results": page.object_list,
        "dashboard_url": dashboard_url,
        **_pagination_context(request, page),
        "filter_status": filter_status,
        "filter_task_name": filter_task_name,
        "filter_date_from": filter_date_from,
        "filter_date_to": filter_date_to,
        "filter_queue": filter_queue,
        "filter_worker": filter_worker,
    }))


@login_required
@permission_required("saladbar.can_view_saladbar", raise_exception=True)
def result_detail(request, pk):
    result = get_object_or_404(TaskResult, pk=pk)

    duration = None
    if result.date_created and result.date_done:
        delta = result.date_done - result.date_created
        total_secs = delta.total_seconds()
        if total_secs >= 60:
            mins = int(total_secs // 60)
            secs = round(total_secs % 60, 1)
            duration = f"{mins}m {secs}s"
        else:
            duration = f"{round(total_secs, 2)}s"

    result_pretty = result.result
    try:
        result_pretty = json.dumps(json.loads(result.result), indent=2)
    except (json.JSONDecodeError, TypeError):
        pass

    return render(request, "saladbar/result_detail.html", _ctx({
        "result": result,
        "duration": duration,
        "result_pretty": result_pretty,
    }))


@login_required
@permission_required("saladbar.can_manage_saladbar", raise_exception=True)
def queue_purge(request):
    if request.method != "POST":
        return redirect("saladbar:dashboard")
    celery_app = get_celery_app()
    try:
        celery_app.control.purge()
        messages.success(request, "Celery queue has been purged.")
    except Exception as e:
        messages.error(request, f"Failed to purge queue: {e}")
    return redirect("saladbar:dashboard")


@login_required
@permission_required("saladbar.can_view_saladbar", raise_exception=True)
def task_status(request, task_id):
    celery_app = get_celery_app()
    result = AsyncResult(task_id, app=celery_app)
    return JsonResponse({
        "task_id": task_id,
        "status": result.status,
        "result": (
            str(result.result)[:get_api_result_truncation()]
            if result.result is not None else None
        ),
    })


def prometheus_metrics(request):
    """Prometheus text exposition format endpoint.

    Authentication: If SALADBAR_METRICS_TOKEN is set, the request must include
    an ``Authorization: Bearer <token>`` header. Otherwise, standard Django
    login + ``can_view_saladbar`` permission is required.

    Returns 404 when SALADBAR_METRICS_ENABLED is False (default).
    """
    from django.http import Http404, HttpResponse

    if not get_metrics_enabled():
        raise Http404

    # Auth: token-based or Django session
    token = get_metrics_token()
    if token:
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if auth_header != f"Bearer {token}":
            return HttpResponse("Unauthorized", status=401)
    else:
        if not request.user.is_authenticated:
            return HttpResponse("Unauthorized", status=401)
        if not request.user.has_perm("saladbar.can_view_saladbar"):
            return HttpResponse("Forbidden", status=403)

    now = timezone.now()
    last_24h = now - timedelta(hours=24)
    lines = []

    # -- Task counts by status (24h) --
    status_counts = (
        TaskResult.objects.filter(date_done__gte=last_24h)
        .values("status")
        .annotate(count=Count("id"))
    )
    lines.append("# HELP saladbar_task_results_24h Task results in the last 24h by status")
    lines.append("# TYPE saladbar_task_results_24h gauge")
    for row in status_counts:
        lines.append(f'saladbar_task_results_24h{{status="{row["status"]}"}} {row["count"]}')
    lines.append("# HELP saladbar_tasks_total Deprecated alias for saladbar_task_results_24h")
    lines.append("# TYPE saladbar_tasks_total gauge")
    for row in status_counts:
        lines.append(f'saladbar_tasks_total{{status="{row["status"]}"}} {row["count"]}')

    # -- Queue depth --
    workers, redis_info = _get_infra_cached()
    queue_lengths = redis_info.get("queue_lengths", {})
    lines.append("# HELP saladbar_queue_depth Current number of messages in queue")
    lines.append("# TYPE saladbar_queue_depth gauge")
    for queue_name in get_queue_names():
        depth = queue_lengths.get(queue_name, 0)
        lines.append(f'saladbar_queue_depth{{queue="{queue_name}"}} {depth}')

    # -- Workers --
    lines.append("# HELP saladbar_workers_active Number of active workers")
    lines.append("# TYPE saladbar_workers_active gauge")
    lines.append(f"saladbar_workers_active {len(workers)}")

    lines.append("# HELP saladbar_worker_pool_utilization Worker pool utilization percentage")
    lines.append("# TYPE saladbar_worker_pool_utilization gauge")
    for w in workers:
        name = w["name"].replace('"', '\\"')
        lines.append(f'saladbar_worker_pool_utilization{{worker="{name}"}} {w["utilization"]}')

    # -- Periodic tasks: stale count --
    periodic_tasks = list(
        PeriodicTask.objects.select_related("interval", "crontab", "solar", "clocked").filter(enabled=True)
    )
    stale_tasks = _get_stale_tasks(periodic_tasks, now)
    lines.append("# HELP saladbar_periodic_tasks_stale Number of stale periodic tasks")
    lines.append("# TYPE saladbar_periodic_tasks_stale gauge")
    lines.append(f"saladbar_periodic_tasks_stale {len(stale_tasks)}")

    # -- Average runtime by task (24h, top 20) --
    task_runtimes = {}
    for created, done, name in (
        TaskResult.objects.filter(
            date_done__gte=last_24h,
            status="SUCCESS",
            date_created__isnull=False,
            date_done__isnull=False,
        )
        .order_by("-date_done")
        .values_list("date_created", "date_done", "task_name")[:get_max_runtime_records()]
    ):
        if done and created:
            task_runtimes.setdefault(name, []).append((done - created).total_seconds())

    lines.append("# HELP saladbar_task_avg_runtime_seconds Average task runtime in seconds (24h)")
    lines.append("# TYPE saladbar_task_avg_runtime_seconds gauge")
    sorted_tasks = sorted(task_runtimes.items(), key=lambda x: -len(x[1]))[:20]
    for name, times in sorted_tasks:
        avg = round(sum(times) / len(times), 3)
        safe_name = name.replace('"', '\\"')
        lines.append(f'saladbar_task_avg_runtime_seconds{{task="{safe_name}"}} {avg}')

    # -- Redis broker health --
    lines.append("# HELP saladbar_redis_connected Whether the Redis broker is reachable")
    lines.append("# TYPE saladbar_redis_connected gauge")
    lines.append(f'saladbar_redis_connected {1 if redis_info.get("connected") else 0}')

    if redis_info.get("connected"):
        lines.append("# HELP saladbar_redis_memory_bytes Redis used memory in bytes")
        lines.append("# TYPE saladbar_redis_memory_bytes gauge")
        lines.append(f'saladbar_redis_memory_bytes {redis_info.get("used_memory_bytes", 0)}')

        lines.append("# HELP saladbar_redis_memory_peak_bytes Redis peak used memory in bytes")
        lines.append("# TYPE saladbar_redis_memory_peak_bytes gauge")
        lines.append(f'saladbar_redis_memory_peak_bytes {redis_info.get("used_memory_peak_bytes", 0)}')

        lines.append("# HELP saladbar_redis_evicted_keys Keys evicted due to memory limit")
        lines.append("# TYPE saladbar_redis_evicted_keys gauge")
        lines.append(f'saladbar_redis_evicted_keys {redis_info.get("evicted_keys", 0)}')

        lines.append("# HELP saladbar_redis_connected_clients Number of connected Redis clients")
        lines.append("# TYPE saladbar_redis_connected_clients gauge")
        lines.append(f'saladbar_redis_connected_clients {redis_info.get("connected_clients", 0)}')

    lines.append("")  # Trailing newline
    body = "\n".join(lines)
    return HttpResponse(body, content_type="text/plain; version=0.0.4; charset=utf-8")
