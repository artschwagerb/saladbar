"""Read-only schedule health calculations using Celery Beat's schedule objects."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from celery.schedules import crontab
from celery.utils.time import maybe_make_aware

from .conf import get_celery_app

logger = logging.getLogger("saladbar")
UTC = timezone.utc


def _utc(value):
    # Beat interprets naive last_run_at values as UTC.
    return maybe_make_aware(value).astimezone(UTC)


def next_due(schedule, after):
    """Return the next occurrence after a reference time, in UTC.

    Freeze the schedule's clock at the reference, so old last_run_at values
    don't cause Celery to skip the rest of that day's cron occurrences.
    The schedule is a fresh instance obtained from PeriodicTask.schedule.
    """
    after = _utc(after)
    local_after = after.astimezone(schedule.tz)
    schedule.nowfun = lambda: local_after
    if isinstance(schedule, crontab):
        start, delta, _ = schedule.remaining_delta(local_after)
        # Apply Celery's calendar delta before converting to UTC. This also
        # handles DST correctly on Celery versions using wall-time subtraction.
        due = _utc(start + delta)
    else:
        due = after + schedule.remaining_estimate(local_after)
    if due <= after:
        raise ValueError("Schedule did not advance to a future occurrence")
    return due


def previous_due(schedule, at):
    """Find the occurrence at or before *at* without replaying every run.

    Celery exposes only forward schedule calculations. Bracket the previous
    occurrence, then bisect time using that API. Work is bounded even for
    minute schedules with years of history or sparse leap-day schedules.
    """
    at = _utc(at)
    step = timedelta(minutes=1)
    earliest = datetime.min.replace(tzinfo=UTC) + timedelta(days=1)
    upper = at
    for _ in range(32):
        lower = at - min(step, at - earliest)
        candidate = next_due(schedule, lower)
        if candidate <= at:
            break
        if lower == earliest:
            return None
        upper = lower
        step *= 2
    else:
        return None

    previous = candidate
    for _ in range(64):
        if previous == at or upper - lower <= timedelta(microseconds=1):
            return previous
        middle = lower + (upper - lower) / 2
        candidate = next_due(schedule, middle)
        if candidate <= at:
            previous = candidate
            lower = max(middle, candidate)
        else:
            upper = middle
    return previous


@dataclass(frozen=True)
class ScheduleWindow:
    previous: datetime | None
    due: datetime

    def deadline(self, multiplier):
        # Clocked schedules have no repeating interval, so use their exact due
        # time. For recurring tasks retain the configured interval-based grace.
        interval = self.due - self.previous if self.previous else timedelta(0)
        return self.due + interval * max(0, multiplier - 1)


def schedule_window(task, now):
    """Return the next expected dispatch and its preceding occurrence.

    This never instantiates ModelEntry: its constructor/is_due can disable or
    save PeriodicTask rows. Unknown/invalid schedules are logged and omitted
    from health counts instead of inventing an hourly cadence.
    """
    now = _utc(now)
    if not task.enabled or (task.one_off and task.total_run_count > 0):
        return None
    if task.start_time and _utc(task.start_time) > now:
        return None
    if task.expires and _utc(task.expires) <= now:
        return None

    try:
        schedule = task.schedule
        schedule.app = get_celery_app()
        anchor = _utc(task.last_run_at or task.date_changed or now)
        if task.clocked_id:
            return ScheduleWindow(None, _utc(schedule.clocked_time))
        if task.interval_id:
            interval = schedule.run_every
            if interval <= timedelta(0):
                raise ValueError("Interval must be positive")
            due = anchor + interval
            if task.start_time and not task.last_run_at:
                due = max(anchor, _utc(task.start_time))
            return ScheduleWindow(due - interval, due)

        if task.start_time:
            anchor = max(anchor, _utc(task.start_time) - timedelta(microseconds=1))
        due = next_due(schedule, anchor)
        previous = previous_due(schedule, anchor)
        return ScheduleWindow(previous, due)
    except (AttributeError, ImportError, TypeError, ValueError, OverflowError, RuntimeError):
        logger.warning("Unable to calculate schedule health for %r", task.name, exc_info=True)
        return None
