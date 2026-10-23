"""Private live-ACL endpoint used by the Hub Agent before retrieval."""

from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db_v2.database import get_db_v2
from app.db_v2.models.bot_management import BotConfigurationStateV2, BotConfigurationVersionV2
from app.db_v2.models.role import RoleV2
from app.dependencies import CurrentHubUser, is_hub_admin
from app.models.auth import UserInfo
from app.services.access_visibility_service import list_visible_nodes, resolve_viewer_access
from app.services.agent_identity import AgentIdentity, require_agent_identity
from app.services.mcp_access_policy import admit_client, load_approved_clients
from app.services.rbac_graph_service import RbacClosures, held_assignments
from app.services.user_db_service import find_user_by_email


router = APIRouter(prefix="/data/agent/access", tags=["Agent access"])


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


def _require_mcp_client_admission(db: Session, client_id: str) -> str:
    """Re-check MCP client admission on every capability call.

    ``client_id`` is the verified ``client_id`` claim of the Hub-issued OAuth
    token, forwarded by the Agent capability API after RS256 verification (the
    endpoint itself requires the Agent service credential). Bot Management's
    master and per-provider toggles and the exact client mapping therefore take
    effect on the next tool call rather than at token expiry.
    """
    state = db.get(BotConfigurationStateV2, 1)
    version = db.get(BotConfigurationVersionV2, state.active_version_id) if state else None
    active = version.settings if version and isinstance(version.settings, dict) else {}
    decision = admit_client(active_settings=active, client_id=client_id, approved=load_approved_clients(get_settings()))
    if not decision.allowed or decision.client_kind is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="MCP access is not permitted for this client.",
        )
    return decision.client_kind


@router.get("/verified-granted-nodes", include_in_schema=False)
def get_verified_granted_nodes(
    client_id: str | None = Query(default=None, min_length=1, max_length=512),
    identity: AgentIdentity = Depends(require_agent_identity),
    db: Session = Depends(get_db_v2),
) -> dict[str, object]:
    """Private, fail-closed live authorization for Agent and MCP retrieval.

    Unlike the legacy endpoint, supplied JWT-derived role values are ignored.
    Synchronous on purpose: the work is blocking database I/O, so FastAPI
    runs it in its worker pool instead of on the event loop.

    Only the OAuth-authenticated MCP capability route supplies ``client_id``;
    the calling MCP client must then be currently admitted (Hub Agent while
    Hub AI is on; Claude/ChatGPT/Gemini while enabled and exactly mapped).
    Direct Hub Agent retrieval keeps its existing signed identity contract.
    """
    client_kind = _require_mcp_client_admission(db, client_id) if client_id is not None else None
    response = _build_verified_live_acl_response(identity, db)
    if client_kind is not None:
        response["client_kind"] = client_kind
    return response
