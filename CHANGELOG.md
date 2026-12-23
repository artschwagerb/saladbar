# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/), and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- Calculate periodic task health from Beat schedule objects, including calendar restrictions, timezones, solar events, and clocked tasks, without a fixed 24-hour cutoff.
- Preserve the configured Celery app and periodic task delivery options when running tasks manually.
- Show manual run controls only to users with task management permission.
- Render retry execution counts, inclusive result date filters, and falsy task-status API results correctly.
- Evaluate the schedule timeline in each task's timezone and calendar restrictions, and label chart/timeline times in the active timezone.
- Render retry/revoked run-history segments and failure gaps on the task runtime chart.

### Changed
- Paginate periodic tasks and task results at 50 rows per page while preserving filters.
- Fetch at most ten history entries per task on the visible page using a database window query; omit large result payloads from list queries.
- Always show a Currently Running section with live elapsed runtime, average runtime, and slow-task badges.
- Add dashboard refresh control, task drill-down links, compact empty states, and run confirmations.
- Reorganize the dashboard around a shared time-range/task scope: Needs Attention summary, KPI deltas, Live Operations, a single task-flow chart, one Task Performance & Health table, scoped Failures & Errors, and a collapsible broker panel.
- Move the 24-hour schedule timeline to the Periodic Tasks page.
- Deduplicate schedule alerts in Needs Attention, parse JSON Celery failure payloads for error grouping, and resolve failure task names from periodic task metadata or error messages.
- Align task-flow buckets to the current minute/hour/day so labels are unique; show overdue due-times, sub-second durations, and consumed queues on workers.
- Flag queues with queued messages but no active in-flight tasks, and rename the queue execution column to reflect failures/retries.
- Group recent failures by task and exception, normalize exception class names, add queue/worker dashboard and log filters, task-table presets, KPI prior-value tooltips, compact Needs Attention rows, flow-chart peak markers and accessible data table, and Redis byte/eviction Prometheus metrics.
- Aggregate error groups over the full bounded failure set (up to `SALADBAR_MAX_RESULT_RECORDS`, with an explicit "based on latest N" label when capped), show overdue next-due times on task detail, and add individually removable filter chips plus a scoped back link on Task Logs.

### Added
- Show schedule health and next due time on task detail pages.
- Rank slowest tasks using tasks with at least two successful runs.

## [0.1.0] - 2026-04-05

### Added
- Initial release
- Dashboard with real-time worker status, task volume charts, and queue analytics
- Periodic task list with run history and schedule visualization
- Task detail view with runtime trend charts
- Task execution logs with filtering
- Result detail view with traceback display
- 24-hour schedule timeline
- Redis broker info panel
- In-flight task monitoring with long-running detection
- Error grouping by exception type
- Stale task detection
- Manual task execution, revocation, and queue purge
- Auto-refresh with countdown timer
- Permission-based access control (`can_view_saladbar`, `can_manage_saladbar`)
- Configurable base template (`SALADBAR_BASE_TEMPLATE`)
- Configurable Celery app (`SALADBAR_CELERY_APP`)
- Configurable queue names (`SALADBAR_QUEUE_NAMES`)
- Standalone base template with Bootstrap 5 and FontAwesome (works without a parent project template)
- SRI integrity hashes on all CDN resources
