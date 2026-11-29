from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.claude_client import DAY, ClaudeReport, ClaudeReportingClient, ReportKind, timestamp
from app.database import Database

# Claude returns USD cents with six decimal places.
CLAUDE_USD_SCALE = 100_000_000
REPORTS: tuple[ReportKind, ...] = ("usage", "cost")
TABLES = {"usage": "claude_usage", "cost": "claude_costs"}


def claude_sync_range(
    database: Database, history_days: int, lookback_days: int, *, now: datetime | None = None
) -> tuple[int, int]:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start = int(today.timestamp())
    end = today_start + DAY
    with database.connect() as connection:
        complete = connection.execute(
            """SELECT MAX(bucket_start) FROM claude_coverage
               WHERE refreshed_at >= bucket_start + ? GROUP BY endpoint""",
            (DAY,),
        ).fetchall()
        last_success = connection.execute(
            """SELECT MAX(finished_at) FROM sync_runs
               WHERE endpoint = 'claude' AND status = 'success'"""
        ).fetchone()[0]

    days = history_days if len(complete) < len(REPORTS) else lookback_days
    start = today_start - min(days, 365) * DAY
    if len(complete) == len(REPORTS):
        start = min(start, min(row[0] for row in complete) + DAY)
        # Reconcile open months once per UTC day. The preceding month can still
        # change through the first week of the current month.
        if last_success is None or last_success < today_start:
            month_start = today.replace(day=1)
            if today.day <= 8:
                month_start = (month_start - timedelta(days=1)).replace(day=1)
            start = min(start, int(month_start.timestamp()))

    # The oldest eligible UTC midnight may be less than 365 days behind today.
    earliest = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
    return max(start, earliest, today_start - 364 * DAY), end


def _report_row(row: dict[str, Any], kind: ReportKind) -> tuple[Any, ...]:
    group = row["group"]
    fields = [
        group.get(key) or ""
        for key in ("workspace_id", "api_key_id", "model", "product", "service_tier")
    ]
    bucket = (timestamp(row["starting_at"]), timestamp(row["ending_at"]), *fields)
    if kind == "cost":
        cost = row["cost"]
        return (*bucket, cost["currency"].lower(), int(Decimal(cost["amount"]) * 1_000_000))
    usage = row["usage"]
    cached = usage.get("cache_read_input_tokens") or 0
    uncached = usage.get("uncached_input_tokens") or 0
    creation = usage.get("cache_creation") or {}
    written = (creation.get("ephemeral_1h_input_tokens") or 0) + (
        creation.get("ephemeral_5m_input_tokens") or 0
    )
    return (
        *bucket,
        usage.get("requests") or 0,
        cached + uncached + written,
        usage.get("output_tokens") or 0,
        cached,
        uncached,
        written,
    )


def _replace_report(
    connection: sqlite3.Connection, kind: ReportKind, start: int, end: int, report: ClaudeReport
) -> int:
    if report.refreshed_at is None:
        if report.rows:
            raise ValueError("Claude Analytics returned rows without a data watermark")
        return 0
    refreshed_at = report.refreshed_at
    rows = [_report_row(row, kind) for row in report.rows]
    if any(not start <= row[0] < end or row[1] != row[0] + DAY or row[0] % DAY for row in rows):
        raise ValueError("Claude Analytics returned a bucket outside the requested UTC range")
    stored = dict(
        connection.execute(
            """SELECT bucket_start, refreshed_at FROM claude_coverage
           WHERE endpoint = ? AND bucket_start >= ? AND bucket_start < ?""",
            (kind, start, end),
        ).fetchall()
    )
    days = {
        day
        for day in range(start, min(end, refreshed_at), DAY)
        if stored.get(day, 0) <= refreshed_at
    }
    table = TABLES[kind]
    connection.executemany(
        f"DELETE FROM {table} WHERE bucket_start = ?",  # noqa: S608
        ((day,) for day in days),
    )
    values = [row for row in rows if row[0] in days]
    if values:
        placeholders = ", ".join("?" for _ in values[0])
        connection.executemany(f"INSERT INTO {table} VALUES ({placeholders})", values)  # noqa: S608
    connection.executemany(
        """INSERT INTO claude_coverage VALUES (?, ?, ?)
           ON CONFLICT(endpoint, bucket_start) DO UPDATE SET refreshed_at=excluded.refreshed_at""",
        ((kind, day, refreshed_at) for day in days),
    )
    return len(values)


class ClaudeSyncService:
    def __init__(self, database: Database, client: ClaudeReportingClient):
        self.database = database
        self.client = client
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._lock.locked()

    async def sync(self, start: int, end: int) -> None:
        if self.is_running:
            return
        async with self._lock:
            if start >= end:
                return
            with self.database.connect() as connection:
                run_id = connection.execute(
                    """INSERT INTO sync_runs (endpoint, started_at, status, range_start, range_end)
                       VALUES ('claude', ?, 'running', ?, ?)""",
                    (int(time.time()), start, end),
                ).lastrowid
            try:
                count = await self._sync(start, end)
            except asyncio.CancelledError:
                self._finish(run_id, "failed", 0, "同期が中断されました。")
                raise
            except Exception as exc:
                self._finish(run_id, "failed", 0, str(exc)[:1000])
                raise
            else:
                self._finish(run_id, "success", count)

    async def _sync(self, start: int, end: int) -> int:
        reports = []
        for window_start in range(start, end, 31 * DAY):
            window_end = min(end, window_start + 31 * DAY)
            for kind in REPORTS:
                report = await self.client.report(kind, window_start, window_end)
                reports.append((kind, window_start, window_end, report))
        workspaces = await self.client.workspaces()
        keys = await self.client.api_keys()
        with self.database.connect() as connection:
            count = sum(_replace_report(connection, *args) for args in reports)
            connection.executemany(
                """INSERT INTO claude_workspaces VALUES (?, ?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name""",
                ((workspace["id"], workspace["name"]) for workspace in workspaces),
            )
            connection.executemany(
                """INSERT INTO claude_api_keys VALUES (?, ?, ?)
                   ON CONFLICT(id) DO UPDATE
                   SET name=excluded.name, project_id=excluded.project_id""",
                (
                    (key["id"], key["name"], (key.get("scope") or {}).get("workspace_id") or "")
                    for key in keys
                ),
            )
        return count

    def _finish(self, run_id: int | None, status: str, count: int, error: str | None = None):
        with self.database.connect() as connection:
            connection.execute(
                """UPDATE sync_runs SET finished_at=?, status=?, record_count=?, error_message=?
                   WHERE id=?""",
                (int(time.time()), status, count, error, run_id),
            )
