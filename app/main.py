from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import STATIC_DIR
from app.claude_client import ClaudeClient
from app.claude_sync import ClaudeSyncService, claude_sync_range
from app.config import Settings, get_settings
from app.database import Database
from app.mock_client import MockClaudeClient, MockUsageClient
from app.openai_client import OpenAIUsageClient
from app.routes import router
from app.sync import SyncService, default_sync_range

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or get_settings()
    database = Database(app_settings.database_path)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.initialize()
        client = None
        scheduler = None
        initial_task = None
        if app_settings.mock_mode:
            client = MockUsageClient()
        elif app_settings.openai_admin_key:
            client = OpenAIUsageClient(app_settings.openai_admin_key)

        app.state.sync_service = SyncService(database, client) if client else None

        async def run_scheduled_sync() -> None:
            start, end = default_sync_range(
                database,
                app_settings.initial_history_days,
                app_settings.sync_lookback_days,
            )
            try:
                await app.state.sync_service.sync(start, end)
            except RuntimeError as exc:
                logger.info("Scheduled synchronization skipped: %s", exc)
            except Exception:
                logger.exception("Scheduled synchronization failed")

        claude_client = None
        if app_settings.mock_mode:
            claude_client = MockClaudeClient()
        elif app_settings.anthropic_admin_key:
            claude_client = ClaudeClient(app_settings.anthropic_admin_key)
        claude_service = ClaudeSyncService(database, claude_client) if claude_client else None
        app.state.claude_sync_service = claude_service

        async def run_claude_sync() -> None:
            if claude_service is None or claude_service.is_running:
                return
            try:
                start, end = claude_sync_range(
                    database, app_settings.initial_history_days, app_settings.sync_lookback_days
                )
                await claude_service.sync(start, end)
            except Exception:
                logger.exception("Claude synchronization failed")

        async def schedule_claude_sync() -> None:
            task = app.state.claude_sync_task
            if task is None or task.done():
                app.state.claude_sync_task = asyncio.create_task(run_claude_sync())

        if app.state.sync_service or claude_service:
            scheduler = AsyncIOScheduler(timezone=app_settings.timezone)
        if scheduler and app.state.sync_service:
            scheduler.add_job(
                run_scheduled_sync,
                "interval",
                minutes=app_settings.sync_interval_minutes,
                max_instances=1,
                coalesce=True,
            )
            initial_task = asyncio.create_task(run_scheduled_sync())
            app.state.sync_task = initial_task
        if scheduler and claude_service:
            scheduler.add_job(
                schedule_claude_sync,
                "interval",
                minutes=app_settings.sync_interval_minutes,
                max_instances=1,
                coalesce=True,
            )
            await schedule_claude_sync()
        if scheduler:
            scheduler.start()
        try:
            yield
        finally:
            if scheduler:
                scheduler.shutdown(wait=False)
            if initial_task and not initial_task.done():
                initial_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await initial_task
            active_task = app.state.sync_task
            if active_task and active_task is not initial_task and not active_task.done():
                active_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await active_task
            claude_task = app.state.claude_sync_task
            if claude_task is not None and not claude_task.done():
                claude_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await claude_task
            if isinstance(claude_client, ClaudeClient):
                await claude_client.aclose()
            if isinstance(client, OpenAIUsageClient):
                await client.aclose()

    app = FastAPI(title="AI Usage Dashboard", lifespan=lifespan)
    app.state.settings = app_settings
    app.state.database = database
    app.state.sync_service = None
    app.state.sync_task = None
    app.state.claude_sync_service = None
    app.state.claude_sync_task = None
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(router)

    @app.get("/healthz")
    async def healthcheck() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
