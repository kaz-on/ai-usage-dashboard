from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import httpx

DAY = 86_400
ReportKind = Literal["cost", "usage"]
GROUPS = ("workspace_id", "api_key_id", "model", "product", "service_tier")


@dataclass(frozen=True, slots=True)
class ClaudeReport:
    rows: list[dict[str, Any]]
    refreshed_at: int | None


class ClaudeReportingClient(Protocol):
    async def report(self, kind: ReportKind, start: int, end: int) -> ClaudeReport: ...

    async def workspaces(self) -> list[dict[str, Any]]: ...

    async def api_keys(self) -> list[dict[str, Any]]: ...


def timestamp(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp())


class ClaudeClient:
    def __init__(self, admin_key: str, *, transport: httpx.AsyncBaseTransport | None = None):
        self._client = httpx.AsyncClient(
            base_url="https://api.anthropic.com/v1/organizations",
            headers={"x-api-key": admin_key, "anthropic-version": "2026-10-21"},
            timeout=30,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def workspaces(self) -> list[dict[str, Any]]:
        rows, _ = await self._pages(
            "/workspaces", {"limit": 100, "include_default": "true"}, "after_id", "last_id"
        )
        return rows

    async def api_keys(self) -> list[dict[str, Any]]:
        rows, _ = await self._pages("/api_keys", {"limit": 100}, "after_id", "last_id")
        return rows

    async def report(self, kind: ReportKind, start: int, end: int) -> ClaudeReport:
        params = {
            "starting_at": datetime.fromtimestamp(start, UTC).isoformat(),
            "ending_at": datetime.fromtimestamp(end, UTC).isoformat(),
            "time_bucket_width": "1d",
            "group_by[]": GROUPS,
            "limit": 1000,
        }
        rows, refreshed_at = await self._pages(
            f"/analytics/{kind}", params, "page", "next_page", analytics=True
        )
        return ClaudeReport(rows, refreshed_at)

    async def _pages(
        self,
        path: str,
        params: dict[str, Any],
        cursor_param: str,
        cursor_field: str,
        *,
        analytics: bool = False,
    ) -> tuple[list[dict[str, Any]], int | None]:
        rows: list[dict[str, Any]] = []
        refreshed_at = None
        cursors: set[str] = set()
        headers = {"anthropic-beta": "analytics-usage-cost-2026-08-24"} if analytics else {}
        while True:
            response = await self._request(path, params, headers)
            rows.extend(response["data"])
            if analytics:
                watermark = response["data_refreshed_at"]
                page_refreshed_at = timestamp(watermark) if watermark else None
                if cursors and page_refreshed_at != refreshed_at:
                    raise RuntimeError("Claude Analytics changed snapshot during pagination")
                refreshed_at = page_refreshed_at
            if not response["has_more"]:
                return rows, refreshed_at
            cursor = response.get(cursor_field)
            if not cursor or cursor in cursors:
                raise RuntimeError("Claude API returned an invalid pagination cursor")
            cursors.add(cursor)
            params = {**params, cursor_param: cursor}

    async def _request(
        self, path: str, params: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        for attempt in range(3):
            response = await self._client.get(path, params=params, headers=headers)
            if attempt == 2 or response.status_code not in {429, 500, 502, 503, 504, 529}:
                response.raise_for_status()
                return response.json()
            retry_after = response.headers.get("retry-after", "")
            await asyncio.sleep(
                min(int(retry_after), 60) if retry_after.isdecimal() else 2**attempt
            )
        raise AssertionError("unreachable")
