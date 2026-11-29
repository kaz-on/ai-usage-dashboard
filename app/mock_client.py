from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.claude_client import DAY, ClaudeReport, ReportKind

SECONDS_PER_DAY = 86_400


class MockUsageClient:
    """Generate deterministic data so the complete UI can run without an API key."""

    async def get_projects(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "proj_product",
                "object": "organization.project",
                "name": "Customer Product",
                "status": "active",
                "archived_at": None,
            },
            {
                "id": "proj_internal",
                "object": "organization.project",
                "name": "Internal Tools",
                "status": "active",
                "archived_at": None,
            },
        ]

    async def get_project_api_keys(self, project_id: str) -> list[dict[str, Any]]:
        key_index = 1 if project_id == "proj_product" else 2
        return [
            {
                "id": f"key_{key_index}",
                "object": "organization.project.api_key",
                "name": "Production" if key_index == 1 else "Department Batch",
                "redacted_value": f"sk-demo...{key_index}",
                "owner_project_access": "active",
                "owner": {
                    "type": "service_account",
                    "service_account": {"name": "Dashboard Demo"},
                },
            }
        ]

    async def get_completions(self, start_time: int, end_time: int) -> list[dict[str, Any]]:
        buckets: list[dict[str, Any]] = []
        for day_index, bucket_start in enumerate(_days(start_time, end_time)):
            results = []
            for project_index, (project, model) in enumerate(
                (("proj_product", "gpt-5-mini"), ("proj_internal", "gpt-4.1-mini"))
            ):
                requests = 70 + (day_index * 13 + project_index * 37) % 120
                input_tokens = requests * (620 + project_index * 180)
                output_tokens = requests * (190 + project_index * 70)
                cached = input_tokens * (25 + (day_index % 4) * 5) // 100
                results.append(
                    {
                        "object": "organization.usage.completions.result",
                        "project_id": project,
                        "user_id": f"user_{project_index + 1}",
                        "api_key_id": f"key_{project_index + 1}",
                        "model": model,
                        "batch": project_index == 1 and day_index % 3 == 0,
                        "service_tier": "default",
                        "num_model_requests": requests,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "input_cached_tokens": cached,
                        "input_uncached_tokens": input_tokens - cached,
                        "input_cache_write_tokens": 0,
                        "input_text_tokens": input_tokens - cached,
                        "input_cached_text_tokens": cached,
                        "output_text_tokens": output_tokens,
                    }
                )
            buckets.append(_bucket(bucket_start, results))
        return buckets

    async def get_costs(self, start_time: int, end_time: int) -> list[dict[str, Any]]:
        buckets: list[dict[str, Any]] = []
        for day_index, bucket_start in enumerate(_days(start_time, end_time)):
            results = []
            for project_index, project in enumerate(("proj_product", "proj_internal")):
                amount = 2.4 + ((day_index * 17 + project_index * 23) % 90) / 10
                results.append(
                    {
                        "object": "organization.costs.result",
                        "project_id": project,
                        "api_key_id": f"key_{project_index + 1}",
                        "line_item": "Completions",
                        "amount": {"currency": "usd", "value": amount},
                        "quantity": 1_000 + day_index * 100 + project_index,
                        "quantity_unit": "tokens",
                    }
                )
            buckets.append(_bucket(bucket_start, results))
        return buckets


def _days(start_time: int, end_time: int) -> list[int]:
    start = datetime.fromtimestamp(start_time, UTC).replace(hour=0, minute=0, second=0)
    end = datetime.fromtimestamp(end_time, UTC)
    days: list[int] = []
    current = start
    while current < end:
        days.append(int(current.timestamp()))
        current += timedelta(days=1)
    return days


def _bucket(start: int, results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "object": "bucket",
        "start_time": start,
        "end_time": start + SECONDS_PER_DAY,
        "results": results,
    }


class MockClaudeClient:
    async def workspaces(self) -> list[dict[str, Any]]:
        return [
            {"id": "wrkspc_demo_app", "name": "Application"},
            {"id": "wrkspc_demo_code", "name": "Claude Code"},
        ]

    async def api_keys(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "apikey_demo_app",
                "name": "Demo API key",
                "scope": {"type": "workspace", "workspace_id": "wrkspc_demo_app"},
            },
        ]

    async def report(self, kind: ReportKind, start: int, end: int) -> ClaudeReport:
        refreshed_at = min(end, int(datetime.now(UTC).timestamp()))
        rows = []
        for day in range(start, refreshed_at, DAY):
            for index, (workspace, product, model) in enumerate(
                (
                    ("app", "messages_api", "claude-sonnet"),
                    ("app", "message_batches_api", "claude-haiku"),
                    ("code", "claude_code", "claude-opus"),
                )
            ):
                factor = 10 + (day // DAY + index * 13) % 30
                row = {
                    "starting_at": datetime.fromtimestamp(day, UTC).isoformat(),
                    "ending_at": datetime.fromtimestamp(day + DAY, UTC).isoformat(),
                    "group": {
                        "workspace_id": f"wrkspc_demo_{workspace}",
                        "api_key_id": "apikey_demo_app" if workspace == "app" else None,
                        "product": product,
                        "model": model,
                        "service_tier": "batch" if index == 1 else "standard",
                    },
                }
                if kind == "cost":
                    row["cost"] = {"currency": "USD", "amount": f"{factor * (index + 1)}.230000"}
                else:
                    row["usage"] = {
                        "requests": factor,
                        "uncached_input_tokens": factor * 300,
                        "output_tokens": factor * 150,
                        "cache_read_input_tokens": factor * 600,
                        "cache_creation": {"ephemeral_5m_input_tokens": factor * 100},
                    }
                rows.append(row)
        return ClaudeReport(rows, refreshed_at if refreshed_at > start else None)
