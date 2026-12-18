"""Private live-ACL endpoint used by the Hub Agent before retrieval."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Annotated, Callable

import anyio

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db_v2.database import get_db_v2
from app.db_v2.models.bot_management import BotConfigurationStateV2, BotConfigurationVersionV2
from app.db_v2.models.role import RoleV2
from app.dependencies import CurrentHubUser, is_hub_admin
from app.models.auth import UserInfo
from app.services.access_visibility_service import list_visible_nodes, resolve_viewer_access
from app.services.agent_identity import AgentIdentity, require_agent_identity
from app.services import mcp_oauth_hardening as hardening
from app.services import mcp_oauth_rate_limit as rate_limit
from app.services import mcp_day
from app.services.mcp_anomaly_notifications import notify_session_ended_for_anomaly
from app.services.mcp_access_policy import EXTERNAL_PROVIDERS, EXTERNAL_TOOL_NAMES, admit_client, load_approved_clients
from app.services.rbac_graph_service import RbacClosures, held_assignments
from app.services.task_flow_knowledge_documents import authorized_document_ids
from app.services.user_db_service import find_user_by_email


router = APIRouter(prefix="/data/agent/access", tags=["Agent access"])
logger = logging.getLogger(__name__)

_MCP_DENIED_DETAIL = "MCP access is not permitted for this client."


def _authorization_fingerprint(
    *,
    email: str,
    is_admin: bool,
    granted_node_keys: list[str],
) -> str:
    """Hash exactly the authorization facts that affect retrieval."""

    canonical = json.dumps(
        {
            "email": email,
            "is_admin": is_admin,
            "granted_node_keys": granted_node_keys,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_payload_granted(node: dict) -> bool:
    """True when the person may read this node's CONTENT, not just see its shell.

    `list_visible_nodes` emits `view`, `edit`, `revealed` and `edit_seed` for every visible node; it
    never emits a `granted` key. `revealed` means "viewable but not granted" (the node opens as an
    empty shell), so the payload is granted exactly when the node is viewable and not merely revealed.
    Reading a `granted` key here returned nothing for every non-admin, so the Agent saw no content for them.
    """
    return bool(node.get("view")) and not node.get("revealed")


def _signed_in_hub_user(db: Session, email: str):
    """Return the caller's Hub user row, or refuse (fail closed)."""

    # An HR row nobody has signed in as (`has_signed_in` False, 2026-10
    # merge) still has no grants worth resolving, same as before.
    hub_user = find_user_by_email(db, email)
    if hub_user is None or not hub_user.has_signed_in:
        hardening.audit(
            "agent_acl_denied", level=logging.WARNING, category="identity",
            reason="unknown_user" if hub_user is None else "not_signed_in",
            user=hardening.user_ref(str(hub_user.id)) if hub_user is not None else "-",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent identity has not signed in to the Hub yet.",
        )
    return hub_user


def _postgres_role_names(db: Session, hub_user_id: int, closures: RbacClosures) -> list[str]:
    """The caller's current role NAMES from Postgres ``role_assignments``.

    Same authority `is_hub_admin` and every grant match use: each held role
    plus every role beneath it in the role DAG (a parent inherits its
    children).  Airtable's Access Control table is never consulted.
    """

    role_ids: set[int] = set()
    for role_id, _scope_id in held_assignments(db, hub_user_id):
        role_ids |= closures.role_descendants(role_id)
    if not role_ids:
        return []
    rows = db.query(RoleV2.name).filter(RoleV2.id.in_(sorted(role_ids))).all()
    return sorted({str(row[0]).strip() for row in rows if row and str(row[0] or "").strip()})


def _build_live_acl_response(
    identity: AgentIdentity,
    db: Session,
    *,
    hub_user=None,
    closures: RbacClosures | None = None,
) -> dict[str, object]:
    """Resolve the Agent caller's current Hub grants without mutating data."""

    if hub_user is None:
        hub_user = _signed_in_hub_user(db, identity.email)

    current = CurrentHubUser(
        info=UserInfo(
            email=identity.email,
            name=hub_user.name or "Hub user",
            roles=list(identity.roles),
        ),
        hub_user_id=hub_user.id,
        email=identity.email,
    )
    closures = closures if closures is not None else RbacClosures(db)
    is_admin = is_hub_admin(db, current, closures=closures)

    granted_node_keys: list[str] = []
    if not is_admin:
        viewer_access = resolve_viewer_access(
            db,
            hub_user.id,
            is_admin=False,
            closures=closures,
        )
        if viewer_access.visibility is not None:
            granted_node_keys = sorted(
                {
                    f"{node['node_kind']}:{node['node_id']}"
                    for node in list_visible_nodes(viewer_access.visibility)
                    if _is_payload_granted(node)
                }
            )

    return {
        "email": identity.email,
        "is_admin": is_admin,
        "granted_node_keys": granted_node_keys,
        "authorization_fingerprint": _authorization_fingerprint(
            email=identity.email,
            is_admin=is_admin,
            granted_node_keys=granted_node_keys,
        ),
    }


def _build_verified_live_acl_response(
    identity: AgentIdentity,
    db: Session,
) -> dict[str, object]:
    """Resolve current roles from Hub's Postgres authority.

    The signed envelope binds the authenticated email to the trusted Agent.
    It deliberately does not grant access through the role snapshot it
    carries, and Airtable's Access Control table is not consulted: roles,
    the admin decision and grants all come from Postgres ``role_assignments``
    and resource grants, in one database session, with no external call.
    """
    hub_user = _signed_in_hub_user(db, identity.email)
    closures = RbacClosures(db)
    live_roles = _postgres_role_names(db, hub_user.id, closures)
    response = _build_live_acl_response(
        AgentIdentity(email=identity.email, roles=tuple(live_roles)),
        db,
        hub_user=hub_user,
        closures=closures,
    )
    response["resolved_roles"] = list(live_roles)
    return response


@router.get("/granted-nodes", include_in_schema=False)
def get_granted_nodes(
    identity: AgentIdentity = Depends(require_agent_identity),
    db: Session = Depends(get_db_v2),
) -> dict[str, object]:
    """Return the current payload grants for one Agent-authenticated user."""

    return _build_live_acl_response(identity, db)


def _require_mcp_client_admission(db: Session, client_id: str, tool: str | None = None) -> str:
    """Re-check MCP client admission on every capability call.

    ``client_id`` is the verified ``client_id`` claim of the Hub-issued OAuth
    token, forwarded by the Agent capability API after RS256 verification (the
    endpoint itself requires the Agent service credential). Bot Management's
    master and per-provider toggles and the exact client mapping therefore take
    effect on the next tool call rather than at token expiry. ``tool`` (the data
    tool being called, sent by the Agent) is checked against Bot Management's
    per-tool switch for external clients.
    """
    state = db.get(BotConfigurationStateV2, 1)
    version = db.get(BotConfigurationVersionV2, state.active_version_id) if state else None
    active = version.settings if version and isinstance(version.settings, dict) else {}
    settings = get_settings()
    decision = admit_client(
        active_settings=active, client_id=client_id, approved=load_approved_clients(settings), tool=tool,
    )
    if decision.reason in ("tool_disabled", "tool_unknown", "tool_unspecified"):
        hardening.audit(
            "mcp_tool_denied", level=logging.WARNING, category="tool", reason=decision.reason,
            client_kind=decision.client_kind, client_id=client_id, tool=_tool_label(tool),
        )
    elif not decision.allowed or decision.client_kind is None:
        # external_disabled, provider_disabled, unknown_client,
        # not_configured, hub_ai_disabled: every denial is visible.
        hardening.audit(
            "mcp_client_denied", level=logging.WARNING, category="admission", reason=decision.reason,
            client_kind=decision.client_kind or "unknown", client_id=client_id, tool=_tool_label(tool),
        )
    if not decision.allowed or decision.client_kind is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MCP_DENIED_DETAIL,
        )
    if decision.client_kind in EXTERNAL_PROVIDERS and hardening.configuration_errors(settings):
        # Invalid MCP OAuth configuration: external clients fail closed
        # (start-up logged the settings once at ERROR). The Hub Agent is
        # unaffected here.
        hardening.audit(
            "mcp_client_denied", level=logging.WARNING, category="admission", reason="configuration_invalid",
            client_kind=decision.client_kind, client_id=client_id, tool=_tool_label(tool),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MCP access is temporarily unavailable.",
            headers={"Retry-After": str(rate_limit.UNAVAILABLE_RETRY_AFTER_SECONDS), "Cache-Control": "no-store"},
        )
    return decision.client_kind


def _tool_label(tool: object) -> str:
    """The tool name for log lines: a known data tool, ``none`` or ``other``
    (an arbitrary caller-supplied value is never logged)."""
    if tool is None:
        return "none"
    return tool if isinstance(tool, str) and tool in EXTERNAL_TOOL_NAMES else "other"


def _user_digest(db: Session, email: str) -> str:
    """``user=`` digest of the Hub user (same keyed digest of the user id as
    every other MCP OAuth audit line); ``-`` when the user is unknown."""
    try:
        hub_user = find_user_by_email(db, email)
    except Exception:
        db.rollback()
        return "-"
    return hardening.user_ref(str(hub_user.id)) if hub_user is not None else "-"


def _session_fields(sid: object) -> dict[str, str]:
    """``family=`` (keyed) and ``session=`` (unkeyed, shared with the MCP
    server) references; ``-`` for a missing or malformed sid."""
    if not hardening.is_valid_sid(sid):
        return {"family": "-", "session": "-"}
    return {"family": hardening.family_ref(sid), "session": hardening.session_ref(sid)}


def _mcp_session_denied(reason: str, client_kind: str, client_id: str, *, user: str = "-", sid: object = None) -> HTTPException:
    hardening.audit(
        "mcp_session_denied", level=logging.WARNING, category="session", reason=reason,
        client_kind=client_kind, client_id=client_id, user=user, **_session_fields(sid),
    )
    # Exactly the admission denial: the Agent maps 403 to PermissionError.
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_MCP_DENIED_DETAIL)


_ANOMALY_EXCEEDED = "exceeded"


async def _count_external_mcp_call(sid: str | None, client_id: str | None, email: str) -> str | None:
    """Daily per-(provider, user) tool-call counter (anomaly guard).

    Called only for a call that already passed client admission and the live
    session check, so refused calls (a switched-off tool or provider, a
    revoked session) never count towards the limit.

    Active only for a provider listed in
    ``MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON`` and only when the Agent
    forwards the token's ``sid`` (``X-RenPhil-MCP-Sid``). Counted in the
    shared MCP OAuth limiter store under a key bound to the MCP day
    (``MCP_DAILY_QUOTA_TIMEZONE``: the day of the MCP server's query quota
    and the sessions panel); the user
    is a keyed HMAC digest. No store, or a store failure, is a 503 (fail
    closed, same posture as the OAuth limiters). Returns ``"exceeded"`` when
    the limit is passed; the endpoint then revokes the family and denies.
    """
    if not sid or not client_id:
        return None
    settings = get_settings()
    try:
        provider = load_approved_clients(settings).provider_for(client_id)
    except Exception:
        provider = None
    if provider is None:
        return None  # the Hub Agent, or a client admission will refuse anyway
    limit = hardening.anomaly_limit(settings, provider)
    if limit is None:
        return None
    unavailable = HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MCP access is temporarily unavailable.",
        headers={"Retry-After": str(rate_limit.UNAVAILABLE_RETRY_AFTER_SECONDS), "Cache-Control": "no-store"},
    )
    if not isinstance(limit, int):
        logger.warning("MCP tool call denied: category=anomaly_configuration_invalid")
        raise unavailable
    from app.routers.mcp_oauth import _rate_limit_store

    now = datetime.now(timezone.utc)
    try:
        local_day = mcp_day.local_day(now, settings)
        midnight = mcp_day.next_day_start(now, settings)
    except mcp_day.McpDayTimezoneInvalid:
        logger.warning("MCP tool call denied: category=mcp_day_timezone_invalid")
        raise unavailable from None
    try:
        store = _rate_limit_store(settings)
        if store is None:
            raise rate_limit.RateLimitStoreUnavailable("rate-limit store not configured")
        key = rate_limit._hash_key(settings)
        environment = rate_limit._digest(key, "issuer:" + str(getattr(settings, "MCP_OAUTH_ISSUER", "") or ""))[:16]
        user = rate_limit._digest(key, "user:" + email.strip().lower())[:40]
        check = rate_limit.Check(
            key=f"renphil:mcp-oauth:rl:v1:{environment}:mcp-daily:{provider}:{user}:{local_day:%Y%m%d}",
            limit=limit,
            # Outlives the day it counts; the key itself names the day.
            window=int((midnight - now).total_seconds()) + 3600,
        )
        decision = await rate_limit.evaluate(store, [check], "mcp-daily")
    except rate_limit.RateLimitStoreUnavailable:
        logger.warning("MCP tool call denied: category=rate_limit_store_unavailable")
        raise unavailable from None
    return None if decision.allowed else _ANOMALY_EXCEEDED


def _count_admitted_call(sid: str | None, client_id: str | None, email: str) -> str | None:
    """Synchronous entry to the anomaly counter for the (threadpool) endpoint.

    Only a provider with a configured daily limit reaches the shared store, so
    every other call stays free of the store round trip.
    """
    if not sid or not client_id:
        return None
    settings = get_settings()
    try:
        provider = load_approved_clients(settings).provider_for(client_id)
    except Exception:
        provider = None
    if provider is None or hardening.anomaly_limit(settings, provider) is None:
        return None
    return anyio.from_thread.run(_count_external_mcp_call, sid, client_id, email)


def _require_live_mcp_session(
    db: Session, *, client_kind: str, client_id: str, email: str, sid: str | None,
    count_call: Callable[[], str | None],
) -> None:
    """Session (refresh family) checks for external MCP clients.

    * Live session check (always on while refresh tokens are on, see
      ``hardening.session_live_check_enabled``): the forwarded ``sid`` must
      name a live family of this client and user (one indexed lookup);
      revoked, expired, unknown, malformed or missing -> deny. This endpoint
      knows the caller is an external client from the verified ``client_id``
      the Agent already sends, so a missing ``sid`` fails closed.
    * Anomaly (after the live check, so only admitted calls count): over the
      daily limit -> revoke this family (``anomaly``), notify the person and
      the Hub Admins in the bell (once per person, app and day), deny.
    The Hub Agent's own client is never subject to either check.
    """
    if client_kind not in EXTERNAL_PROVIDERS:
        return
    from app.services.mcp_oauth_service import revoke_session_family, session_is_live

    if hardening.session_live_check_enabled(get_settings()):
        if sid is None:
            raise _mcp_session_denied("sid_missing", client_kind, client_id, user=_user_digest(db, email))
        if not hardening.is_valid_sid(sid):
            raise _mcp_session_denied("sid_malformed", client_kind, client_id, user=_user_digest(db, email))
        try:
            live = session_is_live(db, sid=sid, client_id=client_id, email=email)
        except Exception:
            db.rollback()
            live = False  # fail closed
        if not live:
            raise _mcp_session_denied("session_not_live", client_kind, client_id, user=_user_digest(db, email), sid=sid)
    anomaly = count_call()
    if anomaly == _ANOMALY_EXCEEDED and hardening.is_valid_sid(sid):
        try:
            revoke_session_family(db, sid=sid, client_id=client_id, email=email, reason="anomaly")
        except Exception:
            db.rollback()
            logger.warning(
                "MCP anomaly revocation failed; the call is still denied: session=%s", hardening.session_ref(sid),
            )
        user = _user_digest(db, email)
        hardening.audit(
            "anomaly_limit_exceeded", level=logging.WARNING, category="anomaly",
            client_kind=client_kind, client_id=client_id, user=user, **_session_fields(sid),
        )
        limit = hardening.anomaly_limit(get_settings(), client_kind)
        notify_session_ended_for_anomaly(
            db, provider=client_kind, email=email, limit=limit if isinstance(limit, int) else None,
        )
        raise _mcp_session_denied("anomaly", client_kind, client_id, user=user, sid=sid)


@router.get("/verified-granted-nodes", include_in_schema=False)
def get_verified_granted_nodes(
    client_id: str | None = Query(default=None, min_length=1, max_length=512),
    tool: str | None = Query(default=None, min_length=1, max_length=64),
    identity: AgentIdentity = Depends(require_agent_identity),
    db: Session = Depends(get_db_v2),
    mcp_sid: Annotated[str | None, Header(alias=hardening.SID_HEADER)] = None,
) -> dict[str, object]:
    """Private, fail-closed live authorization for Agent and MCP retrieval.

    Unlike the legacy endpoint, supplied JWT-derived role values are ignored.
    Synchronous on purpose: the work is blocking database I/O, so FastAPI
    runs it in its worker pool instead of on the event loop.

    Only the OAuth-authenticated MCP capability route supplies ``client_id``;
    the calling MCP client must then be currently admitted (Hub Agent while
    Hub AI is on; Claude/ChatGPT/Gemini while enabled and exactly mapped).
    Direct Hub Agent retrieval keeps its existing signed identity contract.

    External clients are also subject to the session checks
    (``X-RenPhil-MCP-Sid``; see ``_require_live_mcp_session``).
    """
    tool_name = tool if isinstance(tool, str) else None  # a direct call passes FastAPI's Query default
    client_kind = _require_mcp_client_admission(db, client_id, tool_name) if client_id is not None else None
    if client_kind is not None:
        sid = mcp_sid if isinstance(mcp_sid, str) else None  # a direct call passes FastAPI's Header default
        _require_live_mcp_session(
            db, client_kind=client_kind, client_id=client_id, email=identity.email, sid=sid,
            count_call=lambda: _count_admitted_call(sid, client_id, identity.email),
        )
    response = _build_verified_live_acl_response(identity, db)
    if client_kind is not None:
        response["client_kind"] = client_kind
    return response


class TaskFlowDocumentAccessRequest(BaseModel):
    document_ids: list[str] = Field(..., max_length=200)


@router.post("/task-flow-documents", include_in_schema=False)
def authorize_task_flow_documents(
    body: TaskFlowDocumentAccessRequest,
    identity: AgentIdentity = Depends(require_agent_identity),
    db: Session = Depends(get_db_v2),
) -> dict[str, object]:
    """Which Task Flow / flow blueprint documents this user may see now.

    The Agent calls this for every retrieved flow or blueprint chunk before
    it reaches an answer, so ownership, assignment, component grants and
    deletions take effect immediately, whatever the vectors still say.
    Everything is resolved from Postgres; the signed role snapshot is not
    used. Unknown, malformed or forbidden ids are simply not returned.
    """
    hub_user = _signed_in_hub_user(db, identity.email)
    closures = RbacClosures(db)
    current = CurrentHubUser(
        info=UserInfo(email=identity.email, name=hub_user.name or "Hub user", roles=[]),
        hub_user_id=hub_user.id,
        email=identity.email,
    )
    admin = is_hub_admin(db, current, closures=closures)
    access = resolve_viewer_access(db, hub_user.id, is_admin=admin, closures=closures)
    allowed = authorized_document_ids(db, body.document_ids, hub_user_id=hub_user.id, access=access)
    return {"email": identity.email, "allowed_document_ids": allowed}
