from __future__ import annotations

import asyncio
import csv
import io
from datetime import UTC, date, datetime, timedelta
from hashlib import file_digest

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from app import STATIC_DIR
from app.claude_sync import claude_sync_range
from app.queries import (
    DashboardFilters,
    claude_csv_rows,
    csv_rows,
    get_dashboard_data,
    get_filter_options,
)
from app.sync import default_sync_range

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def static_url(request: Request, filename: str) -> str:
    with (STATIC_DIR / filename).open("rb") as asset:
        version = file_digest(asset, "sha256").hexdigest()[:16]
    return str(request.url_for("static", path=filename).include_query_params(v=version))


templates.env.globals["static_url"] = static_url


@router.get("/", response_class=HTMLResponse)
@router.get("/claude", response_class=HTMLResponse)
def dashboard(
    request: Request,
    date_from: str | None = Query(default=None, alias="from"),
    date_to: str | None = Query(default=None, alias="to"),
):
    claude = request.url.path == "/claude"
    today = datetime.now(UTC).date()
    previous_month_end = today.replace(day=1) - timedelta(days=1)
    default_from = previous_month_end.replace(day=min(today.day, previous_month_end.day))
    if date_from is not None and date_to is not None:
        _filters(date_from, date_to, "", "", "")
    else:
        date_from, date_to = default_from.isoformat(), today.isoformat()
    service = request.app.state.claude_sync_service if claude else request.app.state.sync_service
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "default_from": date_from,
            "default_to": date_to,
            "default_period": date_from == default_from.isoformat()
            and date_to == today.isoformat(),
            "sync_enabled": service is not None,
            "mock_mode": request.app.state.settings.mock_mode,
            "dashboard_subtitle": request.app.state.settings.dashboard_subtitle,
            "claude": claude,
        },
    )


@router.get("/api/dashboard")
async def dashboard_api(
    request: Request,
    date_from: str = Query(alias="from"),
    date_to: str = Query(alias="to"),
    project_id: str = "",
    model: str = "",
    api_key_id: str = "",
):
    filters = _filters(date_from, date_to, project_id, model, api_key_id)
    data = get_dashboard_data(request.app.state.database, filters)
    data["filters"] = get_filter_options(request.app.state.database)
    data["sync_running"] = bool(
        request.app.state.sync_service and request.app.state.sync_service.is_running
    )
    return data


@router.get("/api/claude/dashboard")
async def claude_dashboard_api(
    request: Request,
    date_from: str = Query(alias="from"),
    date_to: str = Query(alias="to"),
    workspace_id: str = "",
    model: str = "",
    api_key_id: str = "",
    product: str = "",
):
    filters = _filters(date_from, date_to, workspace_id, model, api_key_id, product)
    database = request.app.state.database
    data = get_dashboard_data(database, filters, claude=True)
    data["filters"] = get_filter_options(database, claude=True)
    task = request.app.state.claude_sync_task
    data["sync_running"] = task is not None and not task.done()
    return data


@router.get("/api/claude/export/{kind}.csv")
async def claude_export_csv(
    kind: str,
    request: Request,
    date_from: str = Query(alias="from"),
    date_to: str = Query(alias="to"),
    workspace_id: str = "",
    model: str = "",
    api_key_id: str = "",
    product: str = "",
):
    if kind not in {"usage", "costs"}:
        raise HTTPException(status_code=404, detail="Unknown export type")
    filters = _filters(date_from, date_to, workspace_id, model, api_key_id, product)
    columns, rows = claude_csv_rows(request.app.state.database, kind, filters)
    return _csv_response(f"claude-{kind}", columns, rows)


@router.get("/api/export/{kind}.csv")
async def export_csv(
    kind: str,
    request: Request,
    date_from: str = Query(alias="from"),
    date_to: str = Query(alias="to"),
    project_id: str = "",
    model: str = "",
    api_key_id: str = "",
):
    if kind not in {"completions", "costs"}:
        raise HTTPException(status_code=404, detail="Unknown export type")
    filters = _filters(date_from, date_to, project_id, model, api_key_id)
    columns, rows = csv_rows(request.app.state.database, kind, filters)
    return _csv_response(kind, columns, rows)


def _csv_response(kind: str, columns: list[str], rows: list[dict]) -> Response:
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{kind}.csv"'},
    )


@router.post("/api/sync", status_code=status.HTTP_202_ACCEPTED)
async def start_sync(request: Request):
    service = request.app.state.sync_service
    if service is None:
        raise HTTPException(
            status_code=409,
            detail="OPENAI_ADMIN_KEYが設定されていません。",
        )
    if service.is_running:
        return JSONResponse({"status": "already_running"}, status_code=202)
    settings = request.app.state.settings
    start_time, end_time = default_sync_range(
        request.app.state.database,
        settings.initial_history_days,
        settings.sync_lookback_days,
    )
    request.app.state.sync_task = asyncio.create_task(service.sync(start_time, end_time))
    request.app.state.sync_task.add_done_callback(_consume_task_error)
    return {"status": "started"}


@router.post("/api/claude/sync", status_code=status.HTTP_202_ACCEPTED)
async def start_claude_sync(request: Request):
    service = request.app.state.claude_sync_service
    if service is None:
        raise HTTPException(status_code=409, detail="ANTHROPIC_ADMIN_KEYが設定されていません。")
    task = request.app.state.claude_sync_task
    if task is not None and not task.done():
        return {"status": "already_running"}
    settings = request.app.state.settings
    start_time, end_time = claude_sync_range(
        request.app.state.database, settings.initial_history_days, settings.sync_lookback_days
    )
    task = asyncio.create_task(service.sync(start_time, end_time))
    task.add_done_callback(_consume_task_error)
    request.app.state.claude_sync_task = task
    return {"status": "started"}


def _filters(
    date_from: str, date_to: str, project_id: str, model: str, api_key_id: str, product: str = ""
) -> DashboardFilters:
    try:
        start_date = date.fromisoformat(date_from)
        end_date = date.fromisoformat(date_to)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="日付はYYYY-MM-DD形式で指定してください。"
        ) from exc
    if start_date > end_date:
        raise HTTPException(status_code=422, detail="開始日は終了日以前にしてください。")
    if (end_date - start_date).days > 366:
        raise HTTPException(status_code=422, detail="表示期間は最大367日です。")
    start_time = int(datetime.combine(start_date, datetime.min.time(), UTC).timestamp())
    exclusive_end = int(datetime.combine(end_date, datetime.min.time(), UTC).timestamp()) + 86_400
    return DashboardFilters(start_time, exclusive_end, project_id, model, api_key_id, product)


def _consume_task_error(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()
