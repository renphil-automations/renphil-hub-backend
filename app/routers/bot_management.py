"""Admin(All Scopes) Bot Management settings foundation."""

from __future__ import annotations

import os
import csv
import logging
from collections import Counter
from io import BytesIO, StringIO
from datetime import date, timedelta
from datetime import datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
import xlsxwriter
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings as get_app_settings
from app.db_v2.database import get_db_v2
from app.db_v2.models.bot_management import (
    BotConfigurationStateV2,
    BotConfigurationVersionV2,
    BotSettingsAuditLogV2,
)
from app.dependencies import (
    CurrentHubUser,
    get_current_hub_user,
)
from app.config import get_settings as get_app_settings
from app.services.bot_feedback_service import as_record, find_bot_feedback, list_bot_feedback
from app.services.feedback_status_service import FeedbackStatusUnavailable, set_status, status_ready
from app.models.auth import UserInfo
from app.services import bot_settings_edit_lock as edit_lock
from app.services.rbac_graph_service import effective_pairs, hub_admin_target_ids


logger = logging.getLogger(__name__)


DEFAULT_SETTINGS = {
    "active_model_key": "anthropic_claude_haiku_45",
    "bot_enabled": True,
    "hub_search_enabled": True,
    "general_assistant_mode_enabled": True,
    "answer_cache_enabled": True,
    "google_drive_knowledge_enabled": False,
}


def _runtime_status_unavailable(category: str) -> HTTPException:
    """Return a safe operational category without leaking Agent internals."""
    return HTTPException(
        status_code=503,
        detail={
            "message": "Agent runtime status is unavailable",
            "category": category,
        },
    )

def _bot_feedback_records(db: Session, *, limit: int = 500):
    environment = get_app_settings().hub_environment
    if environment == "unconfigured":
        raise HTTPException(503, "Feedback environment is not configured.")
    try:
        return list_bot_feedback(db, environment=environment, limit=limit)
    except SQLAlchemyError as exc:
        logger.warning("Bot feedback unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Bot feedback is temporarily unavailable.") from None


def _validate_active_model_key(
    active_model_key: str,
    authorization: str | None,
) -> None:
    agent_url = os.getenv("AGENT_API_URL", "").strip().rstrip("/")
    if not agent_url:
        raise HTTPException(
            status_code=503,
            detail="AGENT_API_URL is required to validate the selected model.",
        )
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header is required")

    try:
        response = httpx.get(
            f"{agent_url}/agent/models",
            headers={"Authorization": authorization},
            timeout=_agent_models_timeout_seconds(),
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail="The Agent model registry is unavailable.",
        ) from exc

    allowed_model_keys = {
        str(model.get("key") or "").strip().lower()
        for model in payload.get("models", [])
        if bool(model.get("available")) and bool(model.get("certified"))
    }
    if active_model_key not in allowed_model_keys:
        raise HTTPException(
            status_code=422,
            detail="The selected model is not currently certified and configured.",
        )

# Sync on purpose: FastAPI runs it in the threadpool, so its blocking Postgres
# queries never stall the event loop (and the Agent's live-ACL callbacks).
def require_bot_management_admin(
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> UserInfo:
    """Require the explicit (hub_admin, All Scopes) assignment for Bot Management."""
    role_id, universal_scope_ids = hub_admin_target_ids(db)
    pairs = effective_pairs(db, current.hub_user_id)
    allowed = bool(
        role_id is not None
        and any((role_id, scope_id) in pairs for scope_id in universal_scope_ids)
    )
    if not allowed:
        raise HTTPException(
            status_code=403,
            detail="Bot Management requires Admin access with All Scopes.",
        )
    return current.info


router = APIRouter(
    prefix="/v2/bot-management",
    tags=["Bot Management"],
    dependencies=[Depends(require_bot_management_admin)],
)

def _agent_models_timeout_seconds() -> float:
    """Return the validated server setting for Agent model-registry probes."""

    return float(get_app_settings().AGENT_MODELS_TIMEOUT_SECONDS)


# MCP settings persist in the same versioned Bot Management configuration.
# External providers default to disabled/unverified and the Hub Agent defaults
# to its existing local tool path (see app/services/mcp_access_policy.py).
from app.services.mcp_access_policy import DEFAULT_MCP_SETTINGS as _DEFAULT_MCP_SETTINGS  # noqa: E402

DEFAULT_SETTINGS.update(_DEFAULT_MCP_SETTINGS)

_VerificationState = Literal["unverified", "dpop_staging_verified", "deployment_verified"]


class UpdateBotSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active_model_key: str = Field(min_length=1, max_length=128)
    bot_enabled: bool | None = None
    hub_search_enabled: bool | None = None
    general_assistant_mode_enabled: bool | None = None
    answer_cache_enabled: bool | None = None
    google_drive_knowledge_enabled: bool | None = None
    hub_ai_tool_mode: Literal["mcp", "local"] | None = None
    mcp_external_connections_enabled: bool | None = None
    mcp_claude_enabled: bool | None = None
    mcp_chatgpt_enabled: bool | None = None
    mcp_gemini_enabled: bool | None = None
    mcp_claude_verification: _VerificationState | None = None
    mcp_chatgpt_verification: _VerificationState | None = None
    mcp_gemini_verification: _VerificationState | None = None
    # Data tools switched off for every external AI client (Claude, ChatGPT,
    # Gemini). Replaces the stored list when given; the Hub Agent is unaffected.
    mcp_external_tools_disabled: list[str] | None = Field(default=None, max_length=32)
    # Optimistic concurrency: the id of the active configuration version the
    # administrator's form was loaded from. A save based on an older version
    # is rejected with 409 rather than silently overwriting a newer change,
    # such as re-enabling external MCP access another administrator disabled.
    expected_version_id: int = Field(ge=1)


STALE_SETTINGS_DETAIL = (
    "Bot settings were changed by another administrator. "
    "Reload to see the latest settings, then make your change again."
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# MCP runs (kind = 'mcp') carry the approved caller category in actor_kind.
_MCP_PROVIDER_ACTOR_KINDS = {
    "hub_agent": "mcp_hub_agent",
    "claude": "mcp_claude",
    "chatgpt": "mcp_chatgpt",
    "gemini": "mcp_gemini",
}
_NOT_MCP = "COALESCE(runs.kind, '') <> 'mcp'"


def _mcp_scope(kind: str | None, provider: str | None) -> bool:
    """True when the viewer explicitly asked for MCP activity."""
    return (kind or "").strip().lower() == "mcp" or bool((provider or "").strip())


def _analytics_filters(
    *,
    date_from: date | None,
    date_to: date | None,
    actor_email: str | None,
    model_key: str | None,
    status: str | None,
    kind: str | None,
    tool_name: str | None,
    search: str | None = None,
    provider: str | None = None,
) -> tuple[str, dict[str, object]]:
    clauses = ["1 = 1"]
    params: dict[str, object] = {}
    normalized_provider = (provider or "").strip().lower()
    if normalized_provider:
        if normalized_provider not in _MCP_PROVIDER_ACTOR_KINDS:
            raise HTTPException(status_code=422, detail="Unsupported MCP provider filter.")
        clauses.append("runs.kind = 'mcp' AND runs.actor_kind = :mcp_actor_kind")
        params["mcp_actor_kind"] = _MCP_PROVIDER_ACTOR_KINDS[normalized_provider]
    if date_from is not None:
        clauses.append("runs.started_at >= :date_from")
        params["date_from"] = datetime.combine(date_from, datetime.min.time(), tzinfo=timezone.utc)
    if date_to is not None:
        clauses.append("runs.started_at < :date_to")
        params["date_to"] = datetime.combine(date_to + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    for column, value, key in (
        ("runs.actor_email", actor_email, "actor_email"),
        ("runs.model_key", model_key, "model_key"),
        ("runs.status", status, "status"),
        ("runs.kind", kind, "kind"),
    ):
        normalized = (value or "").strip().lower()
        if normalized:
            if column == "runs.model_key":
                # A certified model also labels the Hub Agent's MCP calls made
                # while answering with it.
                clauses.append("(runs.model_key = :model_key OR runs.model_key = :model_key_mcp)")
                params["model_key_mcp"] = f"mcp:renphil-agent:{normalized}"
            else:
                clauses.append(f"{column} = :{key}")
            params[key] = normalized
    normalized_tool = (tool_name or "").strip().lower()
    if normalized_tool:
        clauses.append(
            "EXISTS (SELECT 1 FROM bot_telemetry_spans AS filter_spans "
            "WHERE filter_spans.run_id = runs.id AND LOWER(filter_spans.tool_name) = :tool_name)"
        )
        params["tool_name"] = normalized_tool
    normalized_search = (search or "").strip().lower()
    if normalized_search:
        clauses.append("""(
            LOWER(COALESCE(runs.actor_email, '')) LIKE :search
            OR LOWER(COALESCE(runs.job_name, '')) LIKE :search
            OR LOWER(COALESCE(runs.model_key, '')) LIKE :search
            OR LOWER(COALESCE(runs.kind, '')) LIKE :search
            OR LOWER(COALESCE(runs.status, '')) LIKE :search
            OR LOWER(COALESCE(runs.error_code, '')) LIKE :search
            OR CAST(runs.configuration_version_id AS TEXT) LIKE :search
            OR EXISTS (
                SELECT 1 FROM bot_telemetry_spans AS search_spans
                WHERE search_spans.run_id = runs.id
                  AND LOWER(COALESCE(search_spans.tool_name, '')) LIKE :search
            )
        )""")
        params["search"] = f"%{normalized_search}%"
    return " AND ".join(clauses), params


def _analytics_rows(
    db: Session,
    *,
    date_from: date | None,
    date_to: date | None,
    actor_email: str | None,
    model_key: str | None,
    status: str | None,
    kind: str | None,
    tool_name: str | None,
    limit: int,
    offset: int,
    search: str | None = None,
    provider: str | None = None,
    sort_by: Literal["when", "user", "model", "duration", "outcome"] = "when",
    sort_direction: Literal["asc", "desc"] = "desc",
) -> tuple[list[dict], int]:
    where_sql, params = _analytics_filters(
        date_from=date_from, date_to=date_to, actor_email=actor_email,
        model_key=model_key, status=status, kind=kind, tool_name=tool_name, search=search, provider=provider,
    )
    order_columns = {
        "when": "runs.started_at",
        "user": "COALESCE(runs.actor_email, runs.job_name, '')",
        "model": "COALESCE(runs.model_key, '')",
        "duration": "runs.elapsed_ms",
        "outcome": "runs.status",
    }
    order_sql = f"{order_columns[sort_by]} {sort_direction.upper()} NULLS LAST, runs.started_at DESC, runs.id DESC"
    try:
        total = int(db.execute(text(f"SELECT COUNT(*) FROM bot_telemetry_runs AS runs WHERE {where_sql}"), params).scalar_one())
        rows = db.execute(text(f"""
            SELECT runs.id, runs.actor_email, runs.actor_kind, runs.kind, runs.job_name, runs.model_key,
                   runs.configuration_version_id, runs.started_at, runs.finished_at,
                   runs.elapsed_ms, runs.status, runs.error_code,
                   COUNT(spans.id) AS span_count,
                   MAX(CASE WHEN runs.kind = 'mcp' THEN spans.tool_name END) AS mcp_tool_name
            FROM bot_telemetry_runs AS runs
            LEFT JOIN bot_telemetry_spans AS spans ON spans.run_id = runs.id
            WHERE {where_sql}
            GROUP BY runs.id, runs.actor_email, runs.actor_kind, runs.kind, runs.job_name, runs.model_key,
                     runs.configuration_version_id, runs.started_at, runs.finished_at,
                     runs.elapsed_ms, runs.status, runs.error_code
            ORDER BY {order_sql}
            LIMIT :limit OFFSET :offset
        """), {**params, "limit": limit, "offset": offset}).mappings().all()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Bot analytics is temporarily unavailable.") from exc
    return [
        {
            "id": str(row["id"]), "actor_email": row["actor_email"],
            "kind": row["kind"], "job_name": row["job_name"],
            "model_key": row["model_key"], "configuration_version_id": row["configuration_version_id"],
            "started_at": row["started_at"], "finished_at": row["finished_at"],
            "elapsed_ms": row["elapsed_ms"], "status": row["status"],
            "error_code": row["error_code"], "span_count": int(row["span_count"] or 0),
            "mcp_provider": _mcp_provider_label(row["actor_kind"]) if row["kind"] == "mcp" else None,
            "mcp_tool_name": row["mcp_tool_name"],
        }
        for row in rows
    ], total


def _mcp_provider_label(actor_kind: str | None) -> str:
    for provider, value in _MCP_PROVIDER_ACTOR_KINDS.items():
        if actor_kind == value:
            return provider
    return "unknown"


def _analytics_chart_rows(
    db: Session,
    *,
    date_from: date | None,
    date_to: date | None,
    actor_email: str | None,
    model_key: str | None,
    status: str | None,
    kind: str | None,
    tool_name: str | None,
    search: str | None = None,
    provider: str | None = None,
) -> list[dict]:
    """Return bounded, non-content telemetry points for browser-local charts.

    Answer/job charts never include MCP tool calls unless the viewer filtered
    for MCP (type = MCP or a provider), so MCP activity cannot inflate answer
    counts, durations, or usage-by-user.
    """
    where_sql, params = _analytics_filters(
        date_from=date_from, date_to=date_to, actor_email=actor_email,
        model_key=model_key, status=status, kind=kind, tool_name=tool_name, search=search, provider=provider,
    )
    if not _mcp_scope(kind, provider):
        where_sql = f"{where_sql} AND {_NOT_MCP}"
    try:
        rows = db.execute(text(f"""
            SELECT runs.actor_email, runs.kind, runs.job_name, runs.started_at, runs.elapsed_ms
            FROM bot_telemetry_runs AS runs
            WHERE {where_sql}
            ORDER BY runs.started_at DESC, runs.id DESC
            LIMIT 10000
        """), params).mappings().all()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Bot analytics is temporarily unavailable.") from exc
    return [
        {
            "actor_email": row["actor_email"],
            "kind": row["kind"],
            "job_name": row["job_name"],
            "started_at": row["started_at"],
            "elapsed_ms": row["elapsed_ms"],
        }
        for row in rows
    ]


def _analytics_distribution(values: list[str | None], fallback: str) -> list[tuple[str, int]]:
    counts = Counter((value or "").strip() or fallback for value in values)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0].lower()))


def _analytics_response_time_buckets(points: list[dict]) -> list[tuple[str, int]]:
    durations = [int(point["elapsed_ms"]) for point in points if point.get("elapsed_ms") is not None and int(point["elapsed_ms"]) >= 0]
    if not durations:
        return []
    maximum = max(max(durations), 1)
    bucket_size = max(1_000, ((maximum + 7_999) // 8_000) * 1_000)
    bucket_count = min(8, maximum // bucket_size + 1)
    counts = [0] * bucket_count
    for duration in durations:
        counts[min(duration // bucket_size, bucket_count - 1)] += 1
    return [
        (f"{index * bucket_size // 1000}–{(index + 1) * bucket_size // 1000} s", count)
        for index, count in enumerate(counts)
    ]


def _analytics_export_timezone(value: str | None) -> tuple[timezone | ZoneInfo, str]:
    try:
        timezone_name = (value or "UTC").strip()
        return ZoneInfo(timezone_name), timezone_name
    except Exception:
        return timezone.utc, "UTC"


def _analytics_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _analytics_timestamp(value: object, viewer_timezone: timezone | ZoneInfo) -> str:
    parsed = _analytics_datetime(value)
    if parsed is not None:
        return parsed.astimezone(viewer_timezone).strftime("%Y-%m-%d %H:%M:%S")
    return str(value or "")


def _write_analytics_report_sheet(
    workbook: xlsxwriter.Workbook,
    *,
    sheet_name: str,
    title: str,
    subtitle: str,
    series_headers: tuple[str, str],
    series_rows: list[tuple[str, int]],
    detail_headers: list[str],
    detail_rows: list[list[object]],
    chart_kind: Literal["pie", "column", "line", "bar"],
) -> None:
    worksheet = workbook.add_worksheet(sheet_name)
    worksheet.hide_gridlines(2)
    worksheet.set_tab_color("#FF7F50")
    worksheet.set_column(0, 0, 34)
    worksheet.set_column(1, 1, 21)
    worksheet.set_column(2, 2, 18)
    worksheet.set_column(3, 3, 16)
    worksheet.set_column(4, 4, 24)
    worksheet.set_column(5, 5, 3)
    worksheet.set_column(6, 13, 15)
    detail_widths = {
        "User": 30, "Started at": 21, "Duration (ms)": 16, "Outcome": 15,
        "Model": 28, "Run type": 13, "Job name": 28, "Feedback": 34,
        "Submitted at": 21, "Message ID": 24, "Question": 48, "Response": 56,
    }
    for column_index, header in enumerate(detail_headers):
        worksheet.set_column(column_index, column_index, detail_widths.get(header, 20))

    title_format = workbook.add_format({"bold": True, "font_size": 18, "font_color": "#1D1D1F"})
    subtitle_format = workbook.add_format({"font_size": 9, "font_color": "#6E6E73"})
    section_format = workbook.add_format({"bold": True, "font_color": "#1D1D1F", "bg_color": "#F5F5F7"})
    header_format = workbook.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#FF7F50", "border": 0})
    text_format = workbook.add_format({"font_color": "#1D1D1F", "bottom": 1, "bottom_color": "#E5E5EA"})
    count_format = workbook.add_format({"font_color": "#1D1D1F", "num_format": "#,##0", "bottom": 1, "bottom_color": "#E5E5EA"})
    empty_format = workbook.add_format({"italic": True, "font_color": "#6E6E73"})

    worksheet.merge_range(0, 0, 0, 7, title, title_format)
    worksheet.merge_range(1, 0, 1, 7, subtitle, subtitle_format)
    worksheet.set_row(0, 28)
    worksheet.write(4, 0, "Chart data", section_format)
    worksheet.write_row(5, 0, series_headers, header_format)
    for row_index, row in enumerate(series_rows, start=6):
        worksheet.write(row_index, 0, row[0], text_format)
        worksheet.write_number(row_index, 1, row[1], count_format)

    if series_rows:
        chart_type = "column" if chart_kind == "column" else chart_kind
        chart = workbook.add_chart({"type": chart_type})
        series: dict[str, object] = {
            "name": series_headers[1],
            "categories": [sheet_name, 6, 0, 5 + len(series_rows), 0],
            "values": [sheet_name, 6, 1, 5 + len(series_rows), 1],
        }
        if chart_kind == "pie":
            colors = ["#FF7F50", "#0A84FF", "#30D158", "#BF5AF2", "#FF9F0A", "#64D2FF", "#FF6482", "#5E5CE6"]
            series["points"] = [{"fill": {"color": colors[index % len(colors)]}} for index in range(len(series_rows))]
        else:
            series["fill"] = {"color": "#FF7F50"}
            series["line"] = {"color": "#FF7F50"}
        chart.add_series(series)
        chart.set_title({"name": title})
        chart.set_legend({"none": chart_kind != "pie"})
        chart.set_style(10)
        chart.set_size({"width": 560, "height": 280})
        worksheet.insert_chart(3, 6, chart, {"x_scale": 1, "y_scale": 1})
    else:
        worksheet.write(6, 0, "No matching data", empty_format)

    # The chart occupies the upper-right region through approximately row 20.
    # Supporting detail begins below it, and moves farther down for a long
    # chart-data table, so neither region can cover the other in Excel.
    detail_start = max(22, 8 + len(series_rows))
    worksheet.write(detail_start, 0, "Supporting detail", section_format)
    worksheet.write_row(detail_start + 1, 0, detail_headers, header_format)
    for row_index, row in enumerate(detail_rows, start=detail_start + 2):
        for column_index, value in enumerate(row):
            if isinstance(value, int):
                worksheet.write_number(row_index, column_index, value, count_format)
            else:
                worksheet.write(row_index, column_index, value if value is not None else "", text_format)
    if not detail_rows:
        worksheet.write(detail_start + 2, 0, "No matching records", empty_format)
    else:
        worksheet.autofilter(detail_start + 1, 0, detail_start + 1 + len(detail_rows), len(detail_headers) - 1)
    worksheet.freeze_panes(3, 0)


def _build_bot_analytics_workbook(
    *,
    report: Literal["all", "usage_by_user", "time_of_day", "response_time", "negative_feedback"],
    points: list[dict],
    runs: list[dict],
    feedback_records: list[object],
    viewer_time_zone: str | None,
    include_mcp: bool = False,
) -> bytes:
    output = BytesIO()
    workbook = xlsxwriter.Workbook(output, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False})
    workbook.set_properties({"title": "RenPhil Hub bot analytics", "company": "Renaissance Philanthropy"})
    viewer_timezone, timezone_label = _analytics_export_timezone(viewer_time_zone)
    subtitle = f"RenPhil Hub bot analytics. Times are shown in {timezone_label}."
    requested_points = [point for point in points if point.get("kind") == "request"]
    # Answer/job sheets never count MCP tool calls unless MCP was requested.
    chart_runs = runs if include_mcp else [run for run in runs if run.get("kind") != "mcp"]
    mcp_runs = [run for run in runs if run.get("kind") == "mcp"]
    user_series = _analytics_distribution([point.get("actor_email") for point in requested_points], "Unknown user")
    hours = [0] * 24
    for point in points:
        timestamp = _analytics_datetime(point.get("started_at"))
        if timestamp is not None:
            hours[timestamp.astimezone(viewer_timezone).hour] += 1
    hour_series = [(f"{hour:02}:00", count) for hour, count in enumerate(hours)]
    response_series = _analytics_response_time_buckets(points)
    negative_feedback = [record for record in feedback_records if getattr(record, "impression", None) == "Dislike"]
    feedback_series = _analytics_distribution([getattr(record, "message", None) for record in negative_feedback], "No type supplied")

    if report in ("all", "usage_by_user"):
        _write_analytics_report_sheet(
            workbook, sheet_name="Usage by user", title="Usage by user", subtitle=subtitle,
            series_headers=("User", "Requests"), series_rows=user_series,
            detail_headers=["User", "Started at", "Duration (ms)", "Outcome", "Model"],
            detail_rows=[[(run.get("actor_email") or "Unknown user"), _analytics_timestamp(run.get("started_at"), viewer_timezone), run.get("elapsed_ms") if run.get("elapsed_ms") is not None else "", run.get("status") or "", run.get("model_key") or ""] for run in runs if run.get("kind") == "request"],
            chart_kind="pie",
        )
    if report in ("all", "time_of_day"):
        _write_analytics_report_sheet(
            workbook, sheet_name="Time of day", title="Usage by time of day", subtitle=subtitle,
            series_headers=(f"Hour ({timezone_label})", "Runs"), series_rows=hour_series,
            detail_headers=["Started at", "User", "Run type", "Duration (ms)", "Outcome", "Model", "Job name"],
            detail_rows=[[_analytics_timestamp(run.get("started_at"), viewer_timezone), run.get("actor_email") or "", run.get("kind") or "", run.get("elapsed_ms") if run.get("elapsed_ms") is not None else "", run.get("status") or "", run.get("model_key") or "", run.get("job_name") or ""] for run in chart_runs],
            chart_kind="column",
        )
    if report in ("all", "response_time"):
        _write_analytics_report_sheet(
            workbook, sheet_name="Response time", title="Response-time distribution", subtitle=subtitle,
            series_headers=("Duration range", "Runs"), series_rows=response_series,
            detail_headers=["Started at", "User", "Run type", "Duration (ms)", "Outcome", "Model", "Job name"],
            detail_rows=[[_analytics_timestamp(run.get("started_at"), viewer_timezone), run.get("actor_email") or "", run.get("kind") or "", run.get("elapsed_ms") if run.get("elapsed_ms") is not None else "", run.get("status") or "", run.get("model_key") or "", run.get("job_name") or ""] for run in chart_runs if run.get("elapsed_ms") is not None],
            chart_kind="line",
        )
    if report in ("all", "negative_feedback"):
        _write_analytics_report_sheet(
            workbook, sheet_name="Negative feedback", title="Negative feedback by type", subtitle=subtitle,
            series_headers=("Feedback type", "Negative feedback"), series_rows=feedback_series,
            detail_headers=["Feedback", "User", "Submitted at", "Message ID", "Question", "Response"],
            detail_rows=[[
                getattr(record, "message", None) or "No type supplied", getattr(record, "from_email", None) or "",
                getattr(record, "date_time", None) or "", getattr(record, "message_id", None) or "",
                getattr(record, "query", None) or "", getattr(record, "response", None) or "",
            ] for record in negative_feedback],
            chart_kind="bar",
        )
    if report == "all" and mcp_runs:
        mcp_sheet = workbook.add_worksheet("MCP calls")
        mcp_sheet.hide_gridlines(2)
        mcp_header = workbook.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#FF7F50"})
        mcp_sheet.write(0, 0, "MCP tool calls", workbook.add_format({"bold": True, "font_size": 18}))
        mcp_sheet.write(1, 0, subtitle, workbook.add_format({"font_size": 9, "font_color": "#6E6E73"}))
        mcp_headers = ["Started at", "User", "Caller", "Tool", "Model / client", "Duration (ms)", "Outcome", "Error category"]
        mcp_sheet.write_row(3, 0, mcp_headers, mcp_header)
        for row_index, run in enumerate(mcp_runs, start=4):
            mcp_sheet.write_row(row_index, 0, [
                _analytics_timestamp(run.get("started_at"), viewer_timezone), run.get("actor_email") or "",
                run.get("mcp_provider") or "", run.get("mcp_tool_name") or "", run.get("model_key") or "",
                run.get("elapsed_ms") if run.get("elapsed_ms") is not None else "", run.get("status") or "", run.get("error_code") or "",
            ])
        mcp_sheet.autofilter(3, 0, 3 + len(mcp_runs), len(mcp_headers) - 1)
        mcp_sheet.set_column(0, len(mcp_headers) - 1, 22)
    if report == "all":
        worksheet = workbook.add_worksheet("Runs")
        worksheet.hide_gridlines(2)
        worksheet.set_tab_color("#FF7F50")
        worksheet.set_column(0, 0, 38)
        worksheet.set_column(1, 1, 30)
        worksheet.set_column(2, 2, 13)
        worksheet.set_column(3, 3, 28)
        worksheet.set_column(4, 4, 18)
        worksheet.set_column(5, 6, 21)
        worksheet.set_column(7, 10, 15)
        worksheet.set_column(11, 11, 28)
        title_format = workbook.add_format({"bold": True, "font_size": 18, "font_color": "#1D1D1F"})
        subtitle_format = workbook.add_format({"font_size": 9, "font_color": "#6E6E73"})
        header_format = workbook.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#FF7F50"})
        worksheet.merge_range(0, 0, 0, 11, "Bot analytics runs", title_format)
        worksheet.merge_range(1, 0, 1, 11, subtitle, subtitle_format)
        headers = ["Run ID", "User / job", "Type", "Model", "Configuration version", "Started at", "Finished at", "Duration (ms)", "Outcome", "Error code", "Spans", "Job name"]
        worksheet.write_row(4, 0, headers, header_format)
        for row_index, run in enumerate(runs, start=5):
            worksheet.write_row(row_index, 0, [
                run["id"], run.get("actor_email") or "", run.get("kind") or "", run.get("model_key") or "",
                run.get("configuration_version_id") or "", _analytics_timestamp(run.get("started_at"), viewer_timezone), _analytics_timestamp(run.get("finished_at"), viewer_timezone),
                run.get("elapsed_ms") if run.get("elapsed_ms") is not None else "", run.get("status") or "", run.get("error_code") or "", run.get("span_count") or 0, run.get("job_name") or "",
            ])
        worksheet.autofilter(4, 0, max(5, 4 + len(runs)), len(headers) - 1)
        worksheet.freeze_panes(5, 0)
    workbook.close()
    return output.getvalue()


def _version_payload(version: BotConfigurationVersionV2) -> dict:
    return {
        "id": version.id,
        "version": version.version,
        "settings": _normalized_settings(version.settings),
        "is_default": version.is_default,
        "created_by_email": version.created_by_email,
        "created_at": version.created_at,
    }


def _normalized_settings(settings: object) -> dict:
    """Supply safe defaults for configuration versions created before new fields."""
    normalized = dict(DEFAULT_SETTINGS)
    if isinstance(settings, dict):
        normalized.update(settings)
    return normalized


def _active_version(db: Session) -> BotConfigurationVersionV2:
    state = db.get(BotConfigurationStateV2, 1)
    if state is None:
        now = _now()
        default = BotConfigurationVersionV2(
            version=1,
            settings=dict(DEFAULT_SETTINGS),
            is_default=True,
            created_by_email="system",
            created_at=now,
        )
        db.add(default)
        db.flush()
        db.add(
            BotConfigurationStateV2(
                id=1,
                active_version_id=default.id,
                updated_at=now,
            )
        )
        db.commit()
        return default

    version = db.get(BotConfigurationVersionV2, state.active_version_id)
    if version is None:
        raise HTTPException(status_code=500, detail="Active bot configuration is missing")
    return version


def _default_version(db: Session) -> BotConfigurationVersionV2:
    _active_version(db)
    version = (
        db.query(BotConfigurationVersionV2)
        .filter(BotConfigurationVersionV2.is_default.is_(True))
        .order_by(BotConfigurationVersionV2.version.asc())
        .first()
    )
    if version is None:
        raise HTTPException(status_code=500, detail="Bot default configuration is missing")
    return version


def _next_version_number(db: Session) -> int:
    latest = (
        db.query(BotConfigurationVersionV2)
        .order_by(BotConfigurationVersionV2.version.desc())
        .first()
    )
    return 1 if latest is None else latest.version + 1


def _lock_configuration_state(db: Session) -> BotConfigurationStateV2:
    """Serialize configuration writes on the singleton state row.

    ``SELECT ... FOR UPDATE`` makes concurrent saves on any Hub instance run
    one at a time, so the expected-version check and the next version number
    are always computed against the latest committed configuration.
    """
    _active_version(db)  # provisions the default version on first use
    return (
        db.query(BotConfigurationStateV2)
        .filter(BotConfigurationStateV2.id == 1)
        .populate_existing()
        .with_for_update()
        .one()
    )


def _save_version(
    db: Session,
    actor: UserInfo,
    settings: dict,
    action: str,
) -> BotConfigurationVersionV2:
    _lock_configuration_state(db)
    previous = _active_version(db)
    now = _now()
    version = BotConfigurationVersionV2(
        version=_next_version_number(db),
        settings=_normalized_settings(settings),
        is_default=False,
        created_by_email=(actor.email or "").strip().lower(),
        created_at=now,
    )
    db.add(version)
    db.flush()

    state = db.get(BotConfigurationStateV2, 1)
    state.active_version_id = version.id
    state.updated_at = now
    db.add(
        BotSettingsAuditLogV2(
            action=action,
            actor_email=(actor.email or "").strip().lower(),
            from_version_id=previous.id,
            to_version_id=version.id,
            created_at=now,
        )
    )
    db.commit()
    db.refresh(version)
    _revoke_mcp_refresh_families(db, version.settings)
    return version


def _revoke_mcp_refresh_families(db: Session, active_settings: dict) -> None:
    """Revoke the refresh-token families of every external MCP provider that
    is not effectively enabled after this save (External AI off = all).

    Runs after the settings commit and never blocks it: switching a provider
    off must always succeed, and the MCP OAuth token endpoint already refuses
    (and revokes) such refreshes on the live provider check. Skipped while
    refresh tokens are disabled, so the table is never touched then.
    """
    app_settings = get_app_settings()
    if getattr(app_settings, "MCP_OAUTH_REFRESH_TOKENS_ENABLED", False) is not True:
        return
    from app.services.mcp_access_policy import EXTERNAL_PROVIDERS, normalized_mcp_settings
    from app.services.mcp_oauth_service import revoke_refresh_families_for_clients

    values = normalized_mcp_settings(active_settings)
    # Every client mapped to the provider, including one that is not currently
    # admissible (an invalid configuration or a mapping without valid redirect
    # URIs): otherwise its families would survive the switch-off and become
    # usable again once the configuration is fixed and the provider is on.
    switched_off = {
        provider: sorted(_mcp_client_ids_for_provider(app_settings, provider))
        for provider in EXTERNAL_PROVIDERS
        if not (values["mcp_external_connections_enabled"] and values[f"mcp_{provider}_enabled"])
    }
    for provider, client_ids in switched_off.items():
        if not client_ids:
            continue
        try:
            revoked = revoke_refresh_families_for_clients(db, client_ids)
        except Exception:
            db.rollback()
            logger.warning(
                "MCP refresh-token revocation after a Bot Management change failed; refreshes stay refused by the "
                "live provider check: provider=%s", provider,
            )
            continue
        if revoked:
            logger.info("MCP refresh tokens revoked after a Bot Management change: provider=%s rows=%d", provider, revoked)


@router.get("/models")
def list_models_for_bot_management(http_request: Request):
    """Proxy model choices through Hub authorization."""
    agent_url = (os.getenv("AGENT_API_URL") or "").rstrip("/")
    if not agent_url:
        raise HTTPException(status_code=503, detail="Agent API is not configured")
    headers: dict[str, str] = {"Accept": "application/json"}
    authorization = http_request.headers.get("authorization")
    if authorization:
        headers["Authorization"] = authorization
    try:
        response = httpx.get(
            f"{agent_url}/agent/models",
            headers=headers,
            timeout=_agent_models_timeout_seconds(),
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="Agent model list is unavailable") from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Agent model list could not be loaded")
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise HTTPException(status_code=502, detail="Agent returned an invalid model list")
    return payload


def _drive_runtime_status(_authorization: str | None = None) -> dict:
    """Read the safe Drive readiness state from the Agent."""
    settings = get_app_settings()
    agent_url = (settings.AGENT_API_URL or "").strip().rstrip("/")
    sync_token = (settings.AGENT_SYNC_TOKEN or "").strip()
    if not agent_url or not sync_token:
        logger.warning("Bot Management runtime probe skipped: Agent service configuration is incomplete")
        raise _runtime_status_unavailable("agent_not_configured")
    # Bot Management authorizes the browser request through its live
    # All-Scopes administrator dependency. The Agent receives only the
    # server-to-server credential; a user JWT must never be forwarded here.
    headers = {"Accept": "application/json", "X-Sync-Token": sync_token}
    try:
        response = httpx.get(f"{agent_url}/agent/runtime-status", headers=headers, timeout=10.0)
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        # Keep details safe for administrators in deployment logs.  The browser
        # receives the same generic response so it never learns Agent topology,
        # credentials, or an upstream response body.
        logger.warning(
            "Bot Management runtime probe rejected by Agent: status_code=%s",
            exc.response.status_code,
        )
        raise _runtime_status_unavailable("agent_response_rejected") from exc
    except httpx.HTTPError as exc:
        logger.warning(
            "Bot Management runtime probe could not reach Agent: error_type=%s",
            type(exc).__name__,
        )
        raise _runtime_status_unavailable("agent_unreachable") from exc
    except ValueError as exc:
        logger.warning("Bot Management runtime probe received invalid JSON from Agent")
        raise _runtime_status_unavailable("agent_invalid_response") from exc

    drive = payload.get("drive_knowledge") if isinstance(payload, dict) else None
    if not isinstance(drive, dict) or not isinstance(drive.get("available"), bool) or not isinstance(drive.get("reason"), str):
        logger.warning("Bot Management runtime probe received an invalid Agent status contract")
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Agent returned an invalid runtime status",
                "category": "agent_invalid_contract",
            },
        )
    return {"drive_knowledge": {"available": drive["available"], "reason": drive["reason"]}}


@router.get("/runtime-status")
def get_runtime_status_for_bot_management(http_request: Request):
    """Expose safe runtime readiness information through Bot Management only."""
    return _drive_runtime_status(http_request.headers.get("authorization"))

def _mcp_runtime_probe() -> dict:
    """Bounded, safe MCP readiness from the Agent (server-to-server only).

    Uses the Agent service credential, never the administrator's browser JWT.
    Returns only fixed fields; URLs, tokens and upstream text are never
    forwarded to the browser.
    """
    from app.config import get_settings as get_app_settings

    settings = get_app_settings()
    agent_url = (settings.AGENT_API_URL or os.getenv("AGENT_API_URL") or "").strip().rstrip("/")
    sync_token = (settings.AGENT_SYNC_TOKEN or "").strip()
    if not agent_url or not sync_token:
        return {"health": "unavailable", "configured": False, "reason": "The Agent service connection is not configured."}
    try:
        response = httpx.get(
            f"{agent_url}/agent/mcp-runtime-status",
            headers={"Accept": "application/json", "X-Sync-Token": sync_token},
            timeout=5.0,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return {"health": "unavailable", "configured": False, "reason": "The Agent could not report MCP status."}
    mcp = payload.get("mcp") if isinstance(payload, dict) else None
    if not (
        isinstance(mcp, dict)
        and isinstance(mcp.get("available"), bool)
        and isinstance(mcp.get("configured"), bool)
        and isinstance(mcp.get("reason"), str)
    ):
        return {"health": "unavailable", "configured": False, "reason": "The Agent returned an invalid MCP status."}
    health = "operational" if mcp["available"] else ("degraded" if mcp["configured"] else "unavailable")
    return {"health": health, "configured": mcp["configured"], "reason": mcp["reason"][:200]}


def _last_successful_mcp_call(db: Session) -> datetime | None:
    try:
        return db.execute(text(
            "SELECT MAX(finished_at) FROM bot_telemetry_runs WHERE kind = 'mcp' AND status = 'succeeded'"
        )).scalar_one_or_none()
    except Exception:
        db.rollback()
        return None


def _mcp_status_payload(db: Session, active_settings: dict) -> dict:
    from app.config import get_settings as get_app_settings
    from app.services.mcp_access_policy import (
        EXTERNAL_TOOL_LABELS,
        EXTERNAL_TOOL_NAMES,
        load_approved_clients,
        normalized_mcp_settings,
        provider_readiness,
    )

    approved = load_approved_clients(get_app_settings())
    values = normalized_mcp_settings(active_settings)
    disabled = set(values["mcp_external_tools_disabled"])
    return {
        "external_tools": [
            {"name": name, "label": EXTERNAL_TOOL_LABELS[name], "enabled": name not in disabled}
            for name in EXTERNAL_TOOL_NAMES
        ],
        "runtime": _mcp_runtime_probe(),
        "checked_at": _now(),
        "last_successful_call_at": _last_successful_mcp_call(db),
        "hub_ai_tool_mode": values["hub_ai_tool_mode"],
        "external_connections_enabled": values["mcp_external_connections_enabled"],
        "oauth_enabled": approved.oauth_enabled,
        "client_configuration_valid": approved.problem is None,
        "providers": provider_readiness(active_settings=active_settings, approved=approved),
    }


def _apply_mcp_settings(request: "UpdateBotSettingsRequest", settings: dict) -> None:
    """Validate and apply MCP fields. Toggles never weaken authentication."""
    from app.config import get_settings as get_app_settings
    from app.services.mcp_access_policy import EXTERNAL_PROVIDERS, PROVIDER_LABELS, load_approved_clients

    approved = None
    if request.mcp_external_connections_enabled is not None:
        settings["mcp_external_connections_enabled"] = request.mcp_external_connections_enabled
    if request.mcp_external_tools_disabled is not None:
        from app.services.mcp_access_policy import EXTERNAL_TOOL_NAMES, normalized_disabled_tools

        unknown = sorted({name for name in request.mcp_external_tools_disabled if name not in EXTERNAL_TOOL_NAMES})
        if unknown:
            raise HTTPException(status_code=422, detail="Unknown MCP tool name.")
        # Stored as a list (JSON); catalogue order, no duplicates.
        settings["mcp_external_tools_disabled"] = list(normalized_disabled_tools(request.mcp_external_tools_disabled))
    for provider in EXTERNAL_PROVIDERS:
        enabled = getattr(request, f"mcp_{provider}_enabled")
        verification = getattr(request, f"mcp_{provider}_verification")
        needs_mapping = bool(enabled) and settings.get(f"mcp_{provider}_enabled") is not True
        needs_mapping = needs_mapping or (verification not in (None, "unverified") and verification != settings.get(f"mcp_{provider}_verification"))
        if needs_mapping:
            approved = approved or load_approved_clients(get_app_settings())
            if not approved.mapped(provider):
                raise HTTPException(
                    status_code=409,
                    detail=f"{PROVIDER_LABELS[provider]} needs an approved client mapping before it can be enabled or verified.",
                )
        if verification == "deployment_verified" and settings.get(f"mcp_{provider}_verification") not in ("dpop_staging_verified", "deployment_verified"):
            raise HTTPException(
                status_code=409,
                detail=f"{PROVIDER_LABELS[provider]} must pass DPoP-compatible staging verification before it can be marked operational.",
            )
        if enabled is not None:
            settings[f"mcp_{provider}_enabled"] = enabled
        if verification is not None:
            settings[f"mcp_{provider}_verification"] = verification
    if request.hub_ai_tool_mode is not None:
        # Switching to MCP needs the Agent's MCP probe; update_settings runs it
        # before taking the configuration row lock.
        settings["hub_ai_tool_mode"] = request.hub_ai_tool_mode


@router.get("/mcp-status")
def get_mcp_status(db: Session = Depends(get_db_v2)):
    """Safe MCP runtime and per-provider readiness for All Scopes admins."""
    return _mcp_status_payload(db, _normalized_settings(_active_version(db).settings))


@router.get("/settings")
def get_settings(db: Session = Depends(get_db_v2)):
    return {
        "active": _version_payload(_active_version(db)),
        "default": _version_payload(_default_version(db)),
    }


@router.put("/settings")
def update_settings(
    request: UpdateBotSettingsRequest,
    http_request: Request,
    current_user: UserInfo = Depends(require_bot_management_admin),
    db: Session = Depends(get_db_v2),
):
    active_model_key = request.active_model_key.strip().lower()
    if not active_model_key:
        raise HTTPException(status_code=422, detail="active_model_key is required")

    # Remote Agent checks guard only changes that need them, so turning things
    # off (External AI, a provider, RenPhil AI, Drive) never depends on the
    # Agent being reachable. The expected-version check under the row lock
    # below rejects any save whose comparison base was concurrently replaced.
    saved = _normalized_settings(_active_version(db).settings)
    if active_model_key != str(saved.get("active_model_key") or "").strip().lower():
        _validate_active_model_key(
            active_model_key,
            http_request.headers.get("Authorization"),
        )
    turning_drive_on = bool(request.google_drive_knowledge_enabled) and not saved.get("google_drive_knowledge_enabled")
    if turning_drive_on and not _drive_runtime_status(
        http_request.headers.get("authorization")
    )["drive_knowledge"]["available"]:
        raise HTTPException(
            status_code=409,
            detail="Google Drive Knowledge cannot be enabled until its approved folder and service account are ready.",
        )
    turning_mcp_mode_on = request.hub_ai_tool_mode == "mcp" and saved.get("hub_ai_tool_mode") != "mcp"
    if turning_mcp_mode_on and not _mcp_runtime_probe()["configured"]:
        raise HTTPException(
            status_code=409,
            detail="Hub AI cannot use MCP until the Agent reports a configured MCP connection. Keep the local Agent mode.",
        )

    # Remote checks run before the row lock; the merge and save run under it.
    state = _lock_configuration_state(db)
    if state.active_version_id != request.expected_version_id:
        raise HTTPException(status_code=409, detail=STALE_SETTINGS_DETAIL)
    before = _normalized_settings(_active_version(db).settings)
    settings = dict(before)
    settings["active_model_key"] = active_model_key
    if request.bot_enabled is not None:
        settings["bot_enabled"] = request.bot_enabled
    if request.hub_search_enabled is not None:
        settings["hub_search_enabled"] = request.hub_search_enabled
    if request.general_assistant_mode_enabled is not None:
        settings["general_assistant_mode_enabled"] = request.general_assistant_mode_enabled
    if request.answer_cache_enabled is not None:
        settings["answer_cache_enabled"] = request.answer_cache_enabled
    if request.google_drive_knowledge_enabled is not None:
        settings["google_drive_knowledge_enabled"] = request.google_drive_knowledge_enabled
    _apply_mcp_settings(request, settings)
    # The expected-version check above already guarantees integrity; the edit
    # lock is a courtesy, and never stops an admin from narrowing access.
    _refuse_if_edited_by_another_admin(current_user, before=before, after=_normalized_settings(settings))

    version = _save_version(
        db,
        current_user,
        settings,
        "settings_updated",
    )
    edit_lock.release(current_user)
    return {"active": _version_payload(version)}


@router.post("/settings/reset")
def reset_settings(
    current_user: UserInfo = Depends(require_bot_management_admin),
    db: Session = Depends(get_db_v2),
):
    defaults = _normalized_settings(_default_version(db).settings)
    _refuse_if_edited_by_another_admin(
        current_user, before=_normalized_settings(_active_version(db).settings), after=defaults,
    )
    version = _save_version(
        db,
        current_user,
        defaults,
        "settings_reset_to_default",
    )
    edit_lock.release(current_user)
    return {"active": _version_payload(version)}


# Settings whose ``False`` only removes access. Turning one of them off (or
# adding a tool to the external disabled list) is an emergency action that the
# advisory edit lock must never block.
_ACCESS_SWITCH_KEYS = frozenset({
    "bot_enabled",
    "hub_search_enabled",
    "google_drive_knowledge_enabled",
    "mcp_external_connections_enabled",
    "mcp_claude_enabled",
    "mcp_chatgpt_enabled",
    "mcp_gemini_enabled",
})


def _narrows_access_only(before: dict, after: dict) -> bool:
    """True when ``after`` differs from ``before`` only by switching access off.

    Any other difference (or none at all) is not narrowing, so the lock still
    applies to ordinary edits.
    """
    changed = [key for key in set(before) | set(after) if before.get(key) != after.get(key)]
    if not changed:
        return False
    for key in changed:
        if key in _ACCESS_SWITCH_KEYS:
            if after.get(key) is not False:
                return False
        elif key == "mcp_external_tools_disabled":
            if not set(after.get(key) or ()) >= set(before.get(key) or ()):
                return False
        else:
            return False
    return True


def _refuse_if_edited_by_another_admin(
    current_user: UserInfo, *, before: dict | None = None, after: dict | None = None,
) -> None:
    if before is not None and after is not None and _narrows_access_only(before, after):
        return
    holder = edit_lock.held_by_other(current_user)
    if holder is not None:
        raise HTTPException(
            status_code=423,
            detail=f"Bot Management is being edited by {holder.name}. Try again after they save or discard their changes.",
        )


@router.get("/settings/lock")
def get_settings_lock(current_user: UserInfo = Depends(require_bot_management_admin)):
    holder = edit_lock.current()
    return {"edit_lock": holder.payload(current_user) if holder else None, "ttl_seconds": edit_lock.LOCK_TTL_SECONDS}


@router.post("/settings/lock")
def acquire_settings_lock(current_user: UserInfo = Depends(require_bot_management_admin)):
    """Take (or refresh while editing) the settings edit lock."""
    granted, holder = edit_lock.acquire(current_user)
    if not granted and holder is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Bot Management is being edited by {holder.name}. Your changes were not started.",
        )
    return {"edit_lock": holder.payload(current_user) if holder else None, "ttl_seconds": edit_lock.LOCK_TTL_SECONDS}


@router.delete("/settings/lock")
def release_settings_lock(current_user: UserInfo = Depends(require_bot_management_admin)):
    edit_lock.release(current_user)
    return {"edit_lock": None}


@router.get("/settings/audit")
def list_settings_audit(
    limit: int = 100,
    db: Session = Depends(get_db_v2),
):
    rows = (
        db.query(BotSettingsAuditLogV2)
        .order_by(
            BotSettingsAuditLogV2.created_at.desc(),
            BotSettingsAuditLogV2.id.desc(),
        )
        .limit(min(max(limit, 1), 500))
        .all()
    )
    return {
        "data": [
            {
                "id": row.id,
                "action": row.action,
                "actor_email": row.actor_email,
                "from_version_id": row.from_version_id,
                "to_version_id": row.to_version_id,
                "created_at": row.created_at,
            }
            for row in rows
        ]
    }


@router.get("/feedback")
def list_feedback_for_bot_management(
    request: Request,
    response: Response,
    limit: int = 500,
    force_refresh: bool = False,
    db: Session = Depends(get_db_v2),
):
    """Read only Bot feedback from Neon; force_refresh remains compatible."""
    if any(request.query_params.get(key) for key in ("view_as", "view_as_from", "view_as_role", "view_as_scope", "anonymous")):
        raise HTTPException(403, "Exit View As to read feedback.", headers={"Cache-Control": "no-store", "Vary": "Authorization"})
    response.headers.update({"Cache-Control": "no-store", "Vary": "Authorization"})
    return {"data": [record.model_dump(by_alias=False) for record in _bot_feedback_records(db, limit=limit)],
            "status_available": status_ready(db, "bot_feedback")}


class BotFeedbackStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["unresolved", "resolved"]


@router.patch("/feedback/{feedback_id}/status")
def update_bot_feedback_status(
    feedback_id: str,
    payload: BotFeedbackStatusUpdate,
    request: Request,
    response: Response,
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
):
    """Resolve or reopen one Bot feedback. Same people as reading it (Admin with All Scopes, enforced by the router)."""
    headers = {"Cache-Control": "no-store", "Vary": "Authorization"}
    if any(request.query_params.get(key) for key in ("view_as", "view_as_from", "view_as_role", "view_as_scope", "anonymous")):
        raise HTTPException(403, "Exit View As to change feedback.", headers=headers)
    response.headers.update(headers)
    environment = get_app_settings().hub_environment
    if environment == "unconfigured":
        raise HTTPException(503, "Feedback environment is not configured.")
    try:
        row = find_bot_feedback(db, environment=environment, public_id=feedback_id)
        if row is None:
            raise HTTPException(404, "Feedback is unavailable.")
        try:
            set_status(db, row, payload.status, user_id=current.hub_user_id, ready=status_ready(db, "bot_feedback"))
        except FeedbackStatusUnavailable:
            raise HTTPException(503, "Feedback status is not available yet.") from None
        return as_record(row, True).model_dump(by_alias=False)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("Bot feedback status unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Bot feedback is temporarily unavailable.") from None


class RevokeMcpSessionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Omitted (or {}): every external provider.
    client_kind: Literal["claude", "chatgpt", "gemini"] | None = None


def _mcp_client_ids_for_provider(app_settings, provider: str) -> set[str]:
    """Every client ID mapped to ``provider`` (including a mapping that is not
    currently admissible), so a revoke never misses an older family."""
    import json

    from app.services.mcp_access_policy import load_approved_clients

    try:
        mapping = json.loads(getattr(app_settings, "MCP_OAUTH_CLIENT_PROVIDERS_JSON", "") or "{}")
    except (TypeError, ValueError):
        mapping = {}
    ids = {client_id for client_id, kind in mapping.items() if kind == provider and isinstance(client_id, str)} if isinstance(mapping, dict) else set()
    approved = load_approved_clients(app_settings).client_by_provider.get(provider)
    if approved:
        ids.add(approved)
    return ids


@router.post("/mcp/users/{user_id}/revoke-sessions")
def revoke_mcp_user_sessions(
    user_id: int,
    request: Request,
    response: Response,
    payload: RevokeMcpSessionsRequest | None = None,
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
):
    """Revoke one user's external MCP sessions (refresh-token families).

    Admin with All Scopes (router dependency); refused under View As. With
    ``client_kind`` only that provider's families are revoked, otherwise all
    external providers'. Access tokens already issued expire on their own
    (minutes), or at once on the next tool call when the session live check
    is enabled. Returns ``{"revoked": <families newly revoked>}``.
    """
    headers = {"Cache-Control": "no-store", "Vary": "Authorization"}
    if any(request.query_params.get(key) for key in ("view_as", "view_as_from", "view_as_role", "view_as_scope", "anonymous")):
        raise HTTPException(403, "Exit View As to revoke MCP sessions.", headers=headers)
    response.headers.update(headers)
    if user_id < 1:
        raise HTTPException(422, "Invalid user id.")
    app_settings = get_app_settings()
    if getattr(app_settings, "MCP_OAUTH_REFRESH_TOKENS_ENABLED", False) is not True:
        # No refresh families exist (the table is never touched while off).
        return {"revoked": 0}
    from app.services.mcp_oauth_hardening import audit, user_ref
    from app.services.mcp_oauth_service import revoke_refresh_families_for_user

    client_kind = payload.client_kind if payload is not None else None
    client_ids = None if client_kind is None else _mcp_client_ids_for_provider(app_settings, client_kind)
    try:
        revoked = revoke_refresh_families_for_user(db, subject=str(user_id), client_ids=client_ids, reason="user_revoke")
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("MCP session revocation unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "MCP session revocation is temporarily unavailable.", headers=headers) from None
    audit("admin_user_revoke", client_kind=client_kind or "all", user=user_ref(user_id),
          actor=user_ref(current.hub_user_id), families=revoked)
    return {"revoked": revoked}


_VIEW_AS_PARAMS = ("view_as", "view_as_from", "view_as_role", "view_as_scope", "anonymous")
_NO_STORE = {"Cache-Control": "no-store", "Vary": "Authorization"}
# Upper bound on GET /mcp/sessions (most recently used first).
MCP_SESSIONS_LIST_LIMIT = 500
_SESSIONS_TIMEZONE = "Asia/Beirut"


def _refuse_view_as(request: Request, action: str) -> None:
    """Same rule as revoke-sessions: any View As parameter is a 403."""
    if any(request.query_params.get(key) for key in _VIEW_AS_PARAMS):
        raise HTTPException(403, f"Exit View As to {action}.", headers=_NO_STORE)


def _mcp_provider_by_client(app_settings) -> dict[str, str]:
    """client_id -> provider for every mapped external client, including a
    mapping that is not currently admissible (so older sessions still get a
    provider label)."""
    import json

    from app.services.mcp_access_policy import EXTERNAL_PROVIDERS, load_approved_clients

    try:
        mapping = json.loads(getattr(app_settings, "MCP_OAUTH_CLIENT_PROVIDERS_JSON", "") or "{}")
    except (TypeError, ValueError):
        mapping = {}
    providers = {
        client_id: kind for client_id, kind in mapping.items()
        if isinstance(client_id, str) and isinstance(kind, str) and kind in EXTERNAL_PROVIDERS
    } if isinstance(mapping, dict) else {}
    providers.update(load_approved_clients(app_settings).provider_by_client)
    return providers


def _beirut_day_start(now: datetime) -> datetime:
    local = now.astimezone(ZoneInfo(_SESSIONS_TIMEZONE))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _mcp_calls_today(db: Session, pairs: set[tuple[str, str]], now: datetime) -> dict[tuple[str, str], int] | None:
    """External MCP tool calls today (Asia/Beirut day) per (email, provider).

    Source: the bot_telemetry_runs row the MCP server writes per tool call
    (kind = 'mcp', actor_kind = 'mcp_<provider>', actor_email = the token
    email). Telemetry records the user and the provider but not the client
    ID or the session, so this is the user's count for that provider across
    all of their sessions with it. ``None`` when the telemetry cannot be read
    (absent table, outage): the caller then reports null, never 0.
    """
    from sqlalchemy import bindparam

    if not pairs:
        return {}
    emails = sorted({email for email, _ in pairs})
    actor_kinds = sorted({_MCP_PROVIDER_ACTOR_KINDS[provider] for _, provider in pairs})
    statement = text(
        "SELECT LOWER(runs.actor_email) AS email, runs.actor_kind AS actor_kind, COUNT(*) AS calls "
        "FROM bot_telemetry_runs AS runs "
        "WHERE runs.kind = 'mcp' AND runs.actor_kind IN :actor_kinds "
        "AND LOWER(runs.actor_email) IN :emails AND runs.started_at >= :since "
        "GROUP BY LOWER(runs.actor_email), runs.actor_kind"
    ).bindparams(bindparam("actor_kinds", expanding=True), bindparam("emails", expanding=True))
    try:
        rows = db.execute(statement, {"actor_kinds": actor_kinds, "emails": emails, "since": _beirut_day_start(now)}).mappings().all()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("MCP session call counts unavailable: %s", type(exc).__name__)
        return None
    provider_by_actor = {value: key for key, value in _MCP_PROVIDER_ACTOR_KINDS.items()}
    counts = {(email, provider): 0 for email, provider in pairs}
    for row in rows:
        key = (str(row["email"] or ""), provider_by_actor.get(row["actor_kind"], ""))
        if key in counts:
            counts[key] = int(row["calls"])
    return counts


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)).isoformat()


@router.get("/mcp/sessions")
def list_mcp_sessions(
    request: Request,
    response: Response,
    db: Session = Depends(get_db_v2),
):
    """Live external MCP sessions (refresh families), most recent use first.

    Admin with All Scopes (router dependency); refused under View As. Only
    families that are unrevoked and inside both lifetimes; at most
    ``MCP_SESSIONS_LIST_LIMIT`` (``truncated`` says whether more exist).
    ``calls_today`` is the user's external tool calls with that provider
    today (Asia/Beirut), from MCP telemetry, or null when unavailable.
    """
    _refuse_view_as(request, "view MCP sessions")
    response.headers.update(_NO_STORE)
    now = _now()
    body: dict[str, object] = {"sessions": [], "generated_at": now.isoformat(), "limit": MCP_SESSIONS_LIST_LIMIT, "truncated": False}
    app_settings = get_app_settings()
    if getattr(app_settings, "MCP_OAUTH_REFRESH_TOKENS_ENABLED", False) is not True:
        return body  # no refresh families exist (the table is never touched while off)
    from app.db_v2.models.user import UserV2
    from app.services.mcp_access_policy import load_approved_clients
    from app.services.mcp_oauth_service import list_live_sessions

    agent_client = load_approved_clients(app_settings).agent_client_id
    try:
        rows, legacy_started, truncated = list_live_sessions(
            db, limit=MCP_SESSIONS_LIST_LIMIT, exclude_client_ids=[agent_client] if agent_client else (),
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("MCP session list unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "MCP sessions are temporarily unavailable.", headers=_NO_STORE) from None
    providers = _mcp_provider_by_client(app_settings)
    user_ids = {int(row.user_subject) for row in rows if str(row.user_subject).isdigit()}
    names: dict[int, str | None] = {}
    if user_ids:
        try:
            names = {user_id: name for user_id, name in db.query(UserV2.id, UserV2.name).filter(UserV2.id.in_(sorted(user_ids))).all()}
        except SQLAlchemyError as exc:
            db.rollback()
            logger.warning("MCP session user names unavailable: %s", type(exc).__name__)
    pairs = {(row.user_email.lower(), providers[row.client_id]) for row in rows if row.client_id in providers}
    calls = _mcp_calls_today(db, pairs, now)
    sessions = []
    for row in rows:
        user_id = int(row.user_subject) if str(row.user_subject).isdigit() else None
        provider = providers.get(row.client_id, "unknown")
        started = row.session_started_at or legacy_started.get(row.family_id) or row.created_at
        sessions.append({
            "session_id": row.family_id,
            "user_id": user_id,
            "user_email": row.user_email,
            "user_name": names.get(user_id) if user_id is not None else None,
            "provider": provider,
            "client_id": row.client_id,
            "started_at": _iso(started),
            "last_used_at": _iso(row.last_used_at),
            # The current token's expiry (idle window, capped by the family's).
            "expires_at": _iso(row.expires_at),
            "calls_today": None if calls is None or provider == "unknown" else calls.get((row.user_email.lower(), provider)),
            "last_ip": row.last_ip,
            "user_agent": row.last_user_agent,
        })
    body.update(sessions=sessions, truncated=truncated)
    return body


@router.post("/mcp/sessions/{session_id}/revoke")
def revoke_mcp_session(
    session_id: str,
    request: Request,
    response: Response,
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
):
    """Revoke exactly one external MCP session (refresh family).

    Admin with All Scopes (router dependency); refused under View As.
    Idempotent: ``{"revoked": 1}`` when this call revoked the family,
    ``{"revoked": 0}`` when it was already revoked. 404 for an unknown (or
    malformed) session id. The user's other sessions are untouched. Access
    tokens already issued expire on their own (minutes), or at once on the
    next tool call when the session live check is enabled.
    """
    _refuse_view_as(request, "revoke MCP sessions")
    response.headers.update(_NO_STORE)
    from app.services.mcp_oauth_hardening import audit, family_ref, is_valid_sid, user_ref
    from app.services.mcp_oauth_service import revoke_session_family, session_owner

    not_found = HTTPException(404, "MCP session not found.", headers=_NO_STORE)
    app_settings = get_app_settings()
    if not is_valid_sid(session_id) or getattr(app_settings, "MCP_OAUTH_REFRESH_TOKENS_ENABLED", False) is not True:
        raise not_found  # no refresh families exist while refresh tokens are off
    try:
        owner = session_owner(db, session_id)
        if owner is None:
            db.rollback()
            raise not_found
        rows = revoke_session_family(db, sid=session_id, client_id=owner.client_id, email=owner.email, reason="admin_session_revoke")
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("MCP session revocation unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "MCP session revocation is temporarily unavailable.", headers=_NO_STORE) from None
    revoked = 1 if rows else 0
    audit("session_revoked_by_admin", category="session", client_kind=_mcp_provider_by_client(app_settings).get(owner.client_id, "unknown"),
          client_id=owner.client_id, family=family_ref(session_id), user=user_ref(owner.subject),
          actor=user_ref(current.hub_user_id), families=revoked)
    return {"revoked": revoked}


@router.get("/analytics/summary")
def get_bot_analytics_summary(
    date_from: date | None = None,
    date_to: date | None = None,
    actor_email: str | None = None,
    model_key: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    tool_name: str | None = None,
    search: str | None = None,
    provider: str | None = None,
    db: Session = Depends(get_db_v2),
):
    where_sql, params = _analytics_filters(
        date_from=date_from, date_to=date_to, actor_email=actor_email,
        model_key=model_key, status=status, kind=kind, tool_name=tool_name, search=search, provider=provider,
    )
    # The primary cards describe the view the administrator selected. The
    # unfiltered/dashboard view deliberately excludes MCP tool calls so they
    # cannot inflate answer usage, but an explicit MCP or provider filter must
    # show real MCP counts, durations, and outcomes rather than zeros.
    primary_kind_sql = "runs.kind = 'mcp'" if _mcp_scope(kind, provider) else _NOT_MCP
    try:
        totals = db.execute(text(f"""
            SELECT SUM(CASE WHEN {primary_kind_sql} THEN 1 ELSE 0 END) AS run_count,
                   SUM(CASE WHEN runs.kind = 'request' THEN 1 ELSE 0 END) AS request_count,
                   SUM(CASE WHEN runs.kind = 'job' THEN 1 ELSE 0 END) AS background_job_count,
                   SUM(CASE WHEN {primary_kind_sql} AND runs.status = 'succeeded' THEN 1 ELSE 0 END) AS succeeded_count,
                   SUM(CASE WHEN {primary_kind_sql} AND runs.status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                   SUM(CASE WHEN {primary_kind_sql} AND runs.status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled_count,
                   COALESCE(SUM(CASE WHEN {primary_kind_sql} THEN runs.elapsed_ms END), 0) AS total_elapsed_ms,
                   AVG(CASE WHEN {primary_kind_sql} THEN runs.elapsed_ms END) AS average_elapsed_ms,
                   SUM(CASE WHEN runs.kind = 'mcp' THEN 1 ELSE 0 END) AS mcp_call_count,
                   SUM(CASE WHEN runs.kind = 'mcp' AND runs.status = 'succeeded' THEN 1 ELSE 0 END) AS mcp_succeeded_count,
                   SUM(CASE WHEN runs.kind = 'mcp' AND runs.status = 'failed' THEN 1 ELSE 0 END) AS mcp_failed_count,
                   AVG(CASE WHEN runs.kind = 'mcp' THEN runs.elapsed_ms END) AS mcp_average_elapsed_ms
            FROM bot_telemetry_runs AS runs
            WHERE {where_sql}
        """), params).mappings().one()
        token_totals = db.execute(text(f"""
            SELECT COALESCE(SUM(CASE WHEN measurements.direction = 'input' THEN measurements.quantity ELSE 0 END), 0) AS input_tokens,
                   COALESCE(SUM(CASE WHEN measurements.direction = 'output' THEN measurements.quantity ELSE 0 END), 0) AS output_tokens,
                   COALESCE(SUM(CASE WHEN measurements.direction = 'total' THEN measurements.quantity ELSE 0 END), 0) AS total_tokens
            FROM bot_telemetry_runs AS runs
            JOIN bot_telemetry_spans AS spans ON spans.run_id = runs.id
            JOIN bot_token_measurements AS measurements ON measurements.span_id = spans.id
            WHERE {where_sql}
              AND measurements.metric = 'provider_usage'
              AND measurements.is_detail = FALSE
              AND measurements.category = 'base'
        """), params).mappings().one()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Bot analytics is temporarily unavailable.") from exc
    mcp_keys = {"mcp_call_count", "mcp_succeeded_count", "mcp_failed_count", "mcp_average_elapsed_ms"}
    # Answer/job totals exclude MCP tool calls; MCP calls are reported only in
    # their own block so they can never inflate answer counts or durations.
    return {
        "totals": {
            key: int(value or 0) for key, value in totals.items()
            if key not in mcp_keys and key != "average_elapsed_ms"
        } | {
            "average_elapsed_ms": round(float(totals["average_elapsed_ms"] or 0), 2),
        },
        "mcp": {
            "call_count": int(totals["mcp_call_count"] or 0),
            "succeeded_count": int(totals["mcp_succeeded_count"] or 0),
            "failed_count": int(totals["mcp_failed_count"] or 0),
            "average_elapsed_ms": round(float(totals["mcp_average_elapsed_ms"] or 0), 2),
        },
        "tokens": {key: int(value or 0) for key, value in token_totals.items()},
        # Per-type counts for the current filters, shown under "Tracked runs".
        "type_breakdown": {
            "request_count": int(totals["request_count"] or 0),
            "background_job_count": int(totals["background_job_count"] or 0),
            "mcp_call_count": int(totals["mcp_call_count"] or 0),
        },
    }


@router.get("/analytics/runs")
def list_bot_analytics_runs(
    page: int = 1,
    page_size: int = 50,
    date_from: date | None = None,
    date_to: date | None = None,
    actor_email: str | None = None,
    model_key: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    tool_name: str | None = None,
    search: str | None = None,
    provider: str | None = None,
    sort_by: Literal["when", "user", "model", "duration", "outcome"] = "when",
    sort_direction: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db_v2),
):
    bounded_page_size = min(max(page_size, 1), 200)
    bounded_page = max(page, 1)
    data, total = _analytics_rows(
        db, date_from=date_from, date_to=date_to, actor_email=actor_email,
        model_key=model_key, status=status, kind=kind, tool_name=tool_name, search=search, provider=provider,
        sort_by=sort_by, sort_direction=sort_direction,
        limit=bounded_page_size, offset=(bounded_page - 1) * bounded_page_size,
    )
    return {"data": data, "page": bounded_page, "page_size": bounded_page_size, "total": total}


@router.get("/analytics/chart-data")
def get_bot_analytics_chart_data(
    date_from: date | None = None,
    date_to: date | None = None,
    actor_email: str | None = None,
    model_key: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    tool_name: str | None = None,
    search: str | None = None,
    provider: str | None = None,
    db: Session = Depends(get_db_v2),
):
    """Chart points only; no prompts, answers, provider payloads, or trace data."""
    return {"data": _analytics_chart_rows(
        db, date_from=date_from, date_to=date_to, actor_email=actor_email,
        model_key=model_key, status=status, kind=kind, tool_name=tool_name, search=search, provider=provider,
    )}


@router.get("/analytics/export")
def export_bot_analytics_csv(
    date_from: date | None = None,
    date_to: date | None = None,
    actor_email: str | None = None,
    model_key: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    tool_name: str | None = None,
    search: str | None = None,
    provider: str | None = None,
    db: Session = Depends(get_db_v2),
):
    data, _ = _analytics_rows(
        db, date_from=date_from, date_to=date_to, actor_email=actor_email,
        model_key=model_key, status=status, kind=kind, tool_name=tool_name, search=search, provider=provider,
        limit=10_000, offset=0,
    )
    output = StringIO()
    columns = ["id", "actor_email", "kind", "job_name", "model_key", "configuration_version_id", "started_at", "finished_at", "elapsed_ms", "status", "error_code", "span_count", "mcp_provider", "mcp_tool_name"]
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    writer.writerows(data)
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=bot-analytics.csv"},
    )


@router.get("/analytics/export/xlsx")
async def export_bot_analytics_workbook(
    request: Request,
    report: Literal["all", "usage_by_user", "time_of_day", "response_time", "negative_feedback"] = "all",
    date_from: date | None = None,
    date_to: date | None = None,
    actor_email: str | None = None,
    model_key: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    tool_name: str | None = None,
    search: str | None = None,
    provider: str | None = None,
    time_zone: str | None = None,
    db: Session = Depends(get_db_v2),
):
    """Export native Excel charts with the non-content rows that support them."""
    if report in ("all", "negative_feedback") and any(request.query_params.get(key) for key in ("view_as", "view_as_from", "view_as_role", "view_as_scope", "anonymous")):
        raise HTTPException(403, "Exit View As to export feedback.", headers={"Cache-Control": "no-store", "Vary": "Authorization"})
    runs, _ = _analytics_rows(
        db, date_from=date_from, date_to=date_to, actor_email=actor_email,
        model_key=model_key, status=status, kind=kind, tool_name=tool_name, search=search, provider=provider,
        limit=10_000, offset=0,
    )
    points = _analytics_chart_rows(
        db, date_from=date_from, date_to=date_to, actor_email=actor_email,
        model_key=model_key, status=status, kind=kind, tool_name=tool_name, search=search, provider=provider,
    )
    feedback_records = _bot_feedback_records(db) if report in ("all", "negative_feedback") else []
    workbook = _build_bot_analytics_workbook(
        report=report, points=points, runs=runs, feedback_records=feedback_records,
        viewer_time_zone=time_zone, include_mcp=_mcp_scope(kind, provider),
    )
    filename = "bot-analytics.xlsx" if report == "all" else f"bot-analytics-{report.replace('_', '-')}.xlsx"
    return Response(
        content=workbook,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
