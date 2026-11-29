import csv
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from unittest.mock import patch

import httpx
import pytest

from app.config import Settings
from app.main import create_app


def settings(tmp_path):
    return Settings(
        openai_admin_key=None,
        dashboard_subtitle="Example Organization",
        database_path=tmp_path / "dashboard.db",
        sync_interval_minutes=60,
        initial_history_days=90,
        sync_lookback_days=3,
        timezone="Asia/Tokyo",
        mock_mode=False,
    )


def client_for(tmp_path):
    app = create_app(settings(tmp_path))
    app.state.database.initialize()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_dashboard_and_empty_api(tmp_path):
    async with client_for(tmp_path) as client:
        dashboard = await client.get("/")
        assert dashboard.status_code == 200
        assert "/static/chart.umd.min.js" in dashboard.text
        assert 'id="cost-currency"' in dashboard.text
        assert 'id="input-token-chart"' in dashboard.text
        assert 'id="output-token-chart"' in dashboard.text
        assert "Example Organization" in dashboard.text
        response = await client.get("/api/dashboard?from=2025-01-01&to=2025-01-31")

    assert response.status_code == 200
    assert response.json()["summary"]["usage"]["requests"] == 0


async def test_dashboard_asset_urls_follow_file_content(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.STATIC_DIR", tmp_path)
    monkeypatch.setattr("app.routes.STATIC_DIR", tmp_path)
    assets = {
        "app.css": b"body {}",
        "chart.umd.min.js": b"/* chart */",
        "dashboard.js": b"/* v1 */",
    }
    for filename, content in assets.items():
        (tmp_path / filename).write_bytes(content)
    original_urls = {
        filename: f"/static/{filename}?v={sha256(content).hexdigest()[:16]}"
        for filename, content in assets.items()
    }

    async with client_for(tmp_path) as client:
        dashboard = await client.get("/")
        claude = await client.get("/claude")
        assert dashboard.status_code == claude.status_code == 200
        for url in original_urls.values():
            assert url in dashboard.text
            assert url in claude.text

        updated_content = b"/* v2 */"
        (tmp_path / "dashboard.js").write_bytes(updated_content)
        updated_page = await client.get("/")
        updated_url = f"/static/dashboard.js?v={sha256(updated_content).hexdigest()[:16]}"
        assert updated_url in updated_page.text
        assert original_urls["dashboard.js"] not in updated_page.text
        for filename in ("app.css", "chart.umd.min.js"):
            assert original_urls[filename] in updated_page.text
        asset = await client.get(updated_url)
        assert asset.status_code == 200
        assert asset.content == updated_content


@pytest.mark.parametrize(
    ("today", "expected_from"),
    [
        ("2026-10-15", "2026-09-15"),
        ("2026-03-31", "2026-02-28"),
        ("2024-03-31", "2024-02-29"),
        ("2026-01-31", "2025-12-31"),
    ],
)
async def test_initial_period_is_one_calendar_month(tmp_path, today, expected_from):
    async with client_for(tmp_path) as client:
        with patch("app.routes.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(today).replace(tzinfo=UTC)
            response = await client.get("/")
            clock.now.assert_called_once_with(UTC)

    assert response.status_code == 200
    assert f'name="from" value="{expected_from}"' in response.text
    assert f'name="to" value="{today}"' in response.text
    assert 'data-months="1" aria-pressed="true"' in response.text
    for months in (3, 6, 12):
        assert f'data-months="{months}" aria-pressed="false"' in response.text


async def test_sync_requires_key(tmp_path):
    async with client_for(tmp_path) as client:
        response = await client.post("/api/sync")

    assert response.status_code == 409


async def test_invalid_date_range(tmp_path):
    async with client_for(tmp_path) as client:
        response = await client.get("/api/dashboard?from=2025-02-01&to=2025-01-01")

    assert response.status_code == 422


async def test_csv_export(tmp_path):
    async with client_for(tmp_path) as client:
        response = await client.get("/api/export/completions.csv?from=2025-01-01&to=2025-01-31")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.text.startswith("bucket_start,bucket_end,project_id")


async def test_claude_tab_keeps_dates_and_has_independent_sync(tmp_path):
    async with client_for(tmp_path) as client:
        response = await client.get("/claude?from=2026-10-01&to=2026-10-31")
        assert response.status_code == 200
        assert 'data-provider="claude"' in response.text
        assert 'data-path="/claude" aria-current="page"' in response.text
        assert 'href="/?from=2026-10-01&amp;to=2026-10-31"' in response.text
        assert 'name="product"' in response.text
        assert 'name="workspace_id"' in response.text
        response = await client.post("/api/claude/sync")
        assert response.status_code == 409
        assert "ANTHROPIC_ADMIN_KEY" in response.json()["detail"]


async def test_claude_all_products_and_filters_apply_to_usage_costs_and_csv(tmp_path):
    app = create_app(replace(settings(tmp_path), mock_mode=True))
    async with app.router.lifespan_context(app):
        await app.state.claude_sync_task
        await app.state.sync_task
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Use a finished UTC day so the test is independent of host timezone.
            with app.state.database.connect() as connection:
                day = connection.execute(
                    """SELECT MAX(bucket_start) FROM claude_coverage
                       WHERE endpoint = 'usage' AND refreshed_at >= bucket_start + 86400"""
                ).fetchone()[0]
                # Sandbox charges and other mixed usage can lack a product.
                connection.execute(
                    """UPDATE claude_costs SET product = '' WHERE
                       bucket_start = ? AND product = 'message_batches_api'""",
                    (day,),
                )
            date = datetime.fromtimestamp(day, UTC).date().isoformat()
            period = {"from": date, "to": date}
            openai = (await client.get("/api/dashboard", params=period)).json()
            assert "claude" not in {row["endpoint"] for row in openai["sync_status"]}
            assert "products" not in openai["filters"]

            all_products = (await client.get("/api/claude/dashboard", params=period)).json()
            assert set(all_products["filters"]["products"]) == {
                "claude_code",
                "messages_api",
                "message_batches_api",
            }
            assert "" in {row["product"] for row in all_products["product_costs"]}
            assert all_products["coverage"]["cost"]["complete_days"] == 1
            assert all_products["coverage"]["usage"]["complete_days"] == 1
            total = all_products["summary"]["costs"][0]["amount"]
            assert total == pytest.approx(
                sum(row["amount"] for row in all_products["product_costs"])
            )
            assert all_products["summary"]["usage"]["requests"] > 0

            filters = {
                **period,
                "product": "claude_code",
                "workspace_id": "wrkspc_demo_code",
                "model": "claude-opus",
            }
            selected = (await client.get("/api/claude/dashboard", params=filters)).json()
            assert not selected["model_cost_unavailable"]
            assert 0 < selected["summary"]["costs"][0]["amount"] < total
            assert (
                0
                < selected["summary"]["usage"]["requests"]
                < (all_products["summary"]["usage"]["requests"])
            )
            assert {row["product"] for row in selected["recent_usage"]} == {"claude_code"}
            assert selected["recent_usage"][0]["project_name"] == "Claude Code"
            assert selected["usage_series"][0]["cache_write_tokens"] > 0

            costs_csv = await client.get("/api/claude/export/costs.csv", params=filters)
            assert costs_csv.status_code == 200
            cost_rows = list(csv.DictReader(costs_csv.text.splitlines()))
            assert len(cost_rows) == 1
            assert cost_rows[0]["workspace_id"] == "wrkspc_demo_code"
            assert cost_rows[0]["product"] == "claude_code"
            assert Decimal(cost_rows[0]["amount"]) % Decimal("0.01") == Decimal("0.0023")

            usage_csv = await client.get("/api/claude/export/usage.csv", params=filters)
            assert usage_csv.status_code == 200
            usage_rows = list(csv.DictReader(usage_csv.text.splitlines()))
            assert len(usage_rows) == 1
            assert int(usage_rows[0]["input_cache_write_tokens"]) > 0

            future = {"from": "2099-01-01", "to": "2099-01-01"}
            missing = (await client.get("/api/claude/dashboard", params=future)).json()
            assert missing["coverage"] == {}
            assert missing["summary"]["costs"] == []
