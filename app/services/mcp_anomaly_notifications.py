"""Bell notifications when the MCP abuse trip-wire ends an AI session.

When an external AI client (Claude, ChatGPT, Gemini) passes
``MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON`` for one person, Hub revokes that
session (``agent_access._require_live_mcp_session``). This module tells:

* the person: their app's connection was ended and how to continue;
* every Hub Admin: whose connection was ended, with a link to Bot
  Management, where the Connected AI sessions panel shows the rest.

One row per recipient in ``notifications`` (category ``ai_connections``),
at most once per person, app and Asia/Beirut day: a person who reconnects
and trips the limit again the same day does not notify everyone again.
Only names, app labels and the configured limit appear in the text, never
tokens, session IDs or addresses. Best effort: a failure is logged and never
changes the denial the caller receives.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db_v2.models.notification import NOTIFICATION_CATEGORY_AI_CONNECTIONS, NotificationV2
from app.db_v2.models.user import UserV2
from app.services.mcp_access_policy import PROVIDER_LABELS

logger = logging.getLogger(__name__)

NOTIFICATION_TYPE_MCP_SESSION_ENDED = "mcp_session_ended"
BOT_MANAGEMENT_LINK = "/admin/bot-management"
ANOMALY_TIMEZONE = "Asia/Beirut"
EXCERPT_MAX = 200  # notifications.excerpt is VARCHAR(200)


def _clip(text: str) -> str:
    return text if len(text) <= EXCERPT_MAX else text[: EXCERPT_MAX - 1].rstrip() + "…"


def beirut_day_start(now: datetime) -> datetime:
    """Start of the Asia/Beirut day containing ``now``, in UTC."""
    local = now.astimezone(ZoneInfo(ANOMALY_TIMEZONE))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _person(db: Session, email: str) -> tuple[str, str]:
    """(normalized email, display name) for the person whose session ended."""
    normalized = (email or "").strip().lower()
    row = (
        db.query(UserV2.name)
        .filter((func.lower(UserV2.work_email) == normalized) | (func.lower(UserV2.alias_email) == normalized))
        .first()
    )
    name = ((row[0] if row else None) or "").strip()
    return normalized, name or normalized


def _admin_emails(db: Session) -> list[str]:
    from app.services.rbac_graph_service import hub_admin_user_ids

    ids = hub_admin_user_ids(db)
    if not ids:
        return []
    rows = db.query(UserV2.work_email, UserV2.alias_email).filter(UserV2.id.in_(ids), UserV2.not_deleted()).all()
    emails = {(work or "").strip().lower() or (alias or "").strip().lower() for work, alias in rows}
    return sorted(e for e in emails if e)


def user_message(provider: str) -> str:
    label = PROVIDER_LABELS.get(provider, "AI app")
    return _clip(
        f"Your {label} connection to RenPhil Hub was ended after unusually many requests today. "
        f"Connect {label} to RenPhil Hub again to continue."
    )


def admin_message(provider: str, person: str, limit: int | None) -> str:
    label = PROVIDER_LABELS.get(provider, "AI app")
    over = f" (over {limit} tool calls)" if isinstance(limit, int) else ""
    return _clip(f"{person}'s {label} connection to RenPhil Hub was ended after unusually many requests today{over}.")


def notify_session_ended_for_anomaly(
    db: Session, *, provider: str, email: str, limit: int | None, now: datetime | None = None,
) -> int:
    """Write the notifications; returns how many rows were written (0 when
    already notified today). Never raises."""
    now = now or datetime.now(timezone.utc)
    try:
        person_email, person_name = _person(db, email)
        if not person_email:
            return 0
        own = user_message(provider)
        already = (
            db.query(NotificationV2.id)
            .filter(
                NotificationV2.recipient_email == person_email,
                NotificationV2.type == NOTIFICATION_TYPE_MCP_SESSION_ENDED,
                NotificationV2.excerpt == own,
                NotificationV2.created_at >= beirut_day_start(now),
            )
            .first()
        )
        if already is not None:
            return 0
        rows = [(person_email, own, None)]
        others = admin_message(provider, person_name, limit)
        rows += [(admin, others, BOT_MANAGEMENT_LINK) for admin in _admin_emails(db) if admin != person_email]
        for recipient, excerpt, link in rows:
            db.add(
                NotificationV2(
                    recipient_email=recipient,
                    type=NOTIFICATION_TYPE_MCP_SESSION_ENDED,
                    category=NOTIFICATION_CATEGORY_AI_CONNECTIONS,
                    actor_email=None,
                    actor_name=None,
                    component_id=None,
                    thread_id=None,
                    excerpt=excerpt,
                    link=link,
                    created_at=now,
                )
            )
        db.commit()
        return len(rows)
    except Exception as exc:  # best effort: the denial stands either way
        db.rollback()
        logger.warning("MCP anomaly notification failed: %s", type(exc).__name__)
        return 0


__all__ = [
    "ANOMALY_TIMEZONE",
    "BOT_MANAGEMENT_LINK",
    "NOTIFICATION_TYPE_MCP_SESSION_ENDED",
    "admin_message",
    "beirut_day_start",
    "notify_session_ended_for_anomaly",
    "user_message",
]
