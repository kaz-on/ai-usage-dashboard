from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

from app.claude_client import DAY, GROUPS, ClaudeClient, ClaudeReport, ReportKind, timestamp
from app.claude_sync import ClaudeSyncService, claude_sync_range
from app.database import Database
from app.mock_client import MockClaudeClient
from app.queries import DashboardFilters, get_dashboard_data

START = timestamp("2026-10-01T00:00:00Z")


@pytest.mark.parametrize("kind", ["usage", "cost"])
async def test_analytics_preserves_all_products_and_pages(kind: ReportKind):
    def respond(request: httpx.Request):
        assert request.url.path == f"/v1/organizations/analytics/{kind}"
        assert request.headers["anthropic-version"] == "2026-10-21"
        assert request.headers["anthropic-beta"] == "analytics-usage-cost-2026-08-24"
        assert request.headers["x-api-key"] == "test-key"
        assert "products[]" not in request.url.params
        assert request.url.params.get_list("group_by[]") == list(GROUPS)
        assert request.url.params["time_bucket_width"] == "1d"
        page = request.url.params.get("page")
        assert page in {None, "next"}
        return httpx.Response(
            200,
            json={
                "data": [{"group": {"product": "messages_api" if page is None else "claude_code"}}],
                "has_more": page is None,
                "next_page": "next" if page is None else None,
                "data_refreshed_at": "2026-10-02T04:00:00Z",
            },
        )

    client = ClaudeClient("test-key", transport=httpx.MockTransport(respond))
    try:
        report = await client.report(kind, START, START + DAY)
    finally:
        await client.aclose()
    assert [row["group"]["product"] for row in report.rows] == ["messages_api", "claude_code"]


class ReportClient(MockClaudeClient):
    def __init__(self):
        self.calls: list[tuple[ReportKind, int, int]] = []
        self.empty = False
        self.fail = False

    async def report(self, kind: ReportKind, start: int, end: int) -> ClaudeReport:
        self.calls.append((kind, start, end))
        if self.fail and kind == "cost":
            raise RuntimeError("Cost API error")
        if self.empty:
            return ClaudeReport([], None)
        return await super().report(kind, start, end)


async def test_sync_batches_days_and_preserves_data_on_missing_snapshot_or_failure(tmp_path):
    database = Database(tmp_path / "dashboard.db")
    database.initialize()
    client = ReportClient()
    service = ClaudeSyncService(database, client)
    end = START + 32 * DAY
    await service.sync(START, end)
    assert client.calls == [
        ("usage", START, START + 31 * DAY),
        ("cost", START, START + 31 * DAY),
        ("usage", START + 31 * DAY, end),
        ("cost", START + 31 * DAY, end),
    ]

    client.empty = True
    await service.sync(START, end)
    client.fail = True
    with pytest.raises(RuntimeError, match="Cost API error"):
        await service.sync(START, end)

    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM claude_usage").fetchone()[0] == 96
        assert connection.execute("SELECT COUNT(*) FROM claude_costs").fetchone()[0] == 96
        code = connection.execute(
            """SELECT input_tokens, input_cached_tokens, input_uncached_tokens,
                      input_cache_write_tokens FROM claude_usage WHERE product = 'claude_code'"""
        ).fetchone()
        assert code[0] == sum(code[1:])
        cost = connection.execute("SELECT amount FROM claude_costs LIMIT 1").fetchone()[0]
        assert cost % 1_000_000 == 230_000
        assert connection.execute("SELECT COUNT(*) FROM claude_coverage").fetchone()[0] == 64


def test_sync_range_includes_today_and_clamps_to_analytics_limits(tmp_path):
    database = Database(tmp_path / "dashboard.db")
    database.initialize()
    start, end = claude_sync_range(database, 500, 3, now=datetime(2026, 10, 2, 10, tzinfo=UTC))
    assert start == timestamp("2026-01-01T00:00:00Z")
    assert end == START + 2 * DAY


async def test_partial_utc_day_is_counted_in_totals_and_replaced_on_refresh(tmp_path):
    database = Database(tmp_path / "dashboard.db")
    database.initialize()
    end = START + 2 * DAY
    today = end - DAY
    watermark = today + 6 * 3600

    class PartialClient(MockClaudeClient):
        async def report(self, kind: ReportKind, start: int, end: int) -> ClaudeReport:
            report = await super().report(kind, start, end)
            return replace(report, refreshed_at=watermark)

    client = PartialClient()
    service = ClaudeSyncService(database, client)
    await service.sync(START, end)

    data = get_dashboard_data(database, DashboardFilters(today, end), claude=True)
    assert data["summary"]["usage"]["requests"] > 0
    assert data["summary"]["costs"][0]["amount"] > 0
    for kind in ("cost", "usage"):
        assert data["coverage"][kind]["fetched_days"] == 1
        assert data["coverage"][kind]["complete_days"] == 0

    watermark = end
    await service.sync(START, end)

    updated = get_dashboard_data(database, DashboardFilters(today, end), claude=True)
    assert updated["summary"] == data["summary"]
    assert updated["coverage"]["cost"]["complete_days"] == 1
    assert updated["coverage"]["usage"]["complete_days"] == 1
