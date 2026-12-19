"""
Airtable router — fundraising analytics endpoints.

All endpoints are read-only and require authentication.  Filters
follow the same pattern across endpoints:

  * ``eq_year``    — Fiscal Year exact match (optional)
  * ``lt_year``    — Fiscal Year strict upper bound (optional)
  * ``gt_year``    — Fiscal Year strict lower bound (optional)
  * ``opportunity_rec_type`` — single value or list (optional)

When no year filter is provided, no Fiscal Year filter is applied.
When ``opportunity_rec_type`` is a list, an ``OR`` (IN) match is used.
"""

from __future__ import annotations

import asyncio
from functools import partial
import base64
import functools
import hashlib
import json
import hmac
import logging
import time
from email.utils import parseaddr
from typing import Any
from urllib.parse import parse_qs

import anyio
from sqlalchemy.orm import Session

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)

from app.config import get_settings
from app.db_v2.database import SessionLocalV2, get_db_v2
from app.db_v2.models.component import ComponentV2
from app.dependencies import (
    CurrentHubUser,
    HubUserRemoved,
    _ensure_hub_user,
    get_airtable_service,
    get_current_hub_user,
    get_current_user,
    get_edit_session,
    get_gemini_service,
    get_viewer_access,
    is_hub_admin,
    is_org_domain_email,
)
from app.helpers import airtable_ordering as ao
from app.helpers.cache import airtable_cache, invalidates_cache
from app.helpers.slack import (
    post_to_response_url,
    verify_slack_signature,
)
from app.models.airtable import (
    AirtableChartPreviewRequest,
    AirtableComponentConfigResponse,
    AirtableComponentConfigUpdate,
    AirtableEditorPreviewRequest,
    AirtableEditorPreviewResponse,
    AirtablePreviewResponse,
    AirtableWidgetChartResponse,
    AirtableWidgetDrilldownResponse,
    AirtableWidgetFullRowsResponse,
    AirtableWidgetIndexSnapshotResponse,
    AirtableWidgetMetricResponse,
    AirtableWidgetRowsResponse,
    AirtableRecord,
    AirtableUserIdResponse,
    ActiveProgramItem,
    AmountSumResponse,
    AnnouncementCreate,
    AnnouncementRecord,
    AnnouncementUpdate,
    FeedbackCreate,
    FeedbackRecord,
    AwardedOpportunityRecord,
    CheckinReportingPeriodRecord,
    ClusterRecord,
    CountResponse,
    DateRangeFilter,
    DistributionResponse,
    DocTitleRecord,
    FundersRecord,
    GlossaryRecord,
    IdNameItem,
    MasterListFundsAndSubprogramsRecord,
    MonthlyCheckinRecord,
    OrgFriendsRecord,
    GrantAppResourceRecord,
    GrantAppResourceCreate,
    GrantAppResourceUpdate,
    PersonContactItem,
    FinanceLinkRecord,
    FinanceLinkUpdate,
    GoogleDocsTabRecord,
    OfficeSpaceCreate,
    OfficeSpaceRecord,
    OfficeSpaceUpdate,
    OppRecTypeAmountResponse,
    Permission,
    Role,
    RoleUpdate,
    RoleCreate,
    ShareableDocsRecord,
    SlackTicketWebhookPayload,
    EmailTicketWebhookPayload,
    TicketCreate,
    TicketRecord,
    TicketUpdate,
    UniqueAccountsResponse,
    UserRecord,
    UserUpdate,
    YearlyAmountResponse,
    MeetingCadenceRecord,
    UsefulLinkRecord,
    HrAndBenefitsRecord,
    OnboardingLinkRecord,
    OnboardingCallRecord,
    OnboardingChecklistRecord,
    QuickLinkRecord,
    QuickLinkCreate,
    QuickLinkUpdate,
    QuickActionRecord,
    QuickActionCreate,
    QuickActionUpdate,
    RecordFieldsUpdate,
    PartnershipsLinkRecord,
    PartnershipsLinkUpdate,
    PartnershipsLinkCreate,
    PolicyLinkRecord,
    PolicyLinkCreate,
    PolicyLinkUpdate,
    EventsQuickLinkRecord,
    EventsQuickLinkCreate,
    EventsQuickLinkUpdate,
    FinanceQuickLinkRecord,
    FinanceQuickLinkCreate,
    FinanceQuickLinkUpdate,
    CommsQuickLinkRecord,
    CommsQuickLinkCreate,
    CommsQuickLinkUpdate,
    HrQuickLinkRecord,
    HrQuickLinkCreate,
    HrQuickLinkUpdate,
    RenphilDueDiligenceLinkRecord,
    RenphilDueDiligenceLinkCreate,
    RenphilDueDiligenceLinkUpdate,
    BoardMemberRecord,
    BoardMemberCreate,
    BoardMemberUpdate,
    OrganizationInfoRecord,
    OrganizationInfoCreate,
    OrganizationInfoUpdate,
    WidgetFilters,
)
from app.models.auth import UserInfo
from app.routers.tabs_v2 import access_denied_to_http_exception
from app.services.access_visibility_service import (
    AccessDeniedError,
    ViewerAccess,
    granted_single_node,
    require_edit,
    resolve_viewer_access,
)
from app.helpers.airtable_program_filter import ProgramAccess
from app.services.airtable_row_filter import ProgramFilter
from app.services.airtable_service import AirtableService
from app.services.edit_lock_service import EditSession
from app.services.program_access_service import (
    all_program_scope_names,
    program_access_for_user,
)
from app.services.gemini_service import GeminiService
from app.services.gridstack_service import (
    ENCRYPTED_TOKEN_INPUT_MESSAGE,
    AirtableComponentBundle,
    _require_live_session,
    airtable_table_of,
    airtable_tables_in_use,
    get_airtable_component_bundle,
    get_airtable_component_config,
    get_airtable_pat_for_component,
    list_airtable_component_links,
    reject_encrypted_token_input,
    update_airtable_component_config,
)
from app.helpers import secret_box
from app.services.airtable_field_id_sync import SyncTrigger, sync_field_ids
from app.services.airtable_field_resolution import (
    ReadResolution,
    plan_read,
    resolve_read,
    widget_settings,
)
from app.services.airtable_deleted_fields import (
    NOTHING_DELETED,
    DeletedFields,
    confirm_deleted,
    confirm_from_rejection,
    without_deleted,
)
from app.services.agent_index_queue import queue_component_reindex
from app.services.cache_service import get_cache_service
from app.services.edit_lock_service import is_edit_locked
from app.helpers import airtable_field_ids as field_ids
from app.services.rbac_graph_service import RbacClosures
from app.services import user_db_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/data", tags=["Data"])


# ══════════════════════════════════════════════════════════════════════
#   Access control for the six component-data routes below
#   (plan_ac_enforcement_closeout_2026-09-09.md §5)
#
#   Two independent answers to "can you see this widget" used to exist: the
#   canvas serializer's fold (redacting a hidden widget to the `restricted`
#   sentinel) and this router's OWN legacy predicate against the component's
#   raw `access_control` JSONB, where an empty blob meant open to everyone.
#   A caller who already knew (or guessed) a widget's `link` could bypass the
#   canvas fold entirely by hitting these six routes directly. This closes
#   that gap by running the SAME fold the canvas uses, `is_granted` (payload,
#   not `visible`/chrome — Airtable rows are content, exactly like SBN text
#   and thread discussions), against a NOT-FOUND response rather than a
#   FORBIDDEN one (matching `get_component_location`, tabs_v2.py:179-186 —
#   a deep link to a hidden node must not confirm the node exists).
# ══════════════════════════════════════════════════════════════════════
class _LazyRbacClosures:
    """A `RbacClosures` stand-in whose four eager queries (`__init__`'s own
    role/scope-edge and is_public reads) are deferred until something on it
    is actually used.

    `_resolve_airtable_bundle_and_access` passes ONE of these to both
    `is_hub_admin` and `granted_single_node`. If `is_hub_admin`'s branch 1
    (the JWT role check — zero queries) already answers `True`, this is
    never touched and the underlying `RbacClosures(db)` never gets built at
    all. If branch 1 fails and branch 2 — or `granted_single_node`
    afterward — actually calls a method on it, the real `RbacClosures` is
    built ONCE, right here, and reused by whichever of the two reaches it
    second. Passing bare `closures=None` to both instead (the previous
    shape) built two independent snapshots for that path — this is the
    fix for that.

    DUCK-TYPED, NOT A SUBCLASS, AND DELIBERATELY SO. Every caller of a
    `closures` object in this codebase (`effective_pairs`/`held_closures`
    in `rbac_graph_service.py`, `granted_single_node` here) only ever
    attribute-accesses it — `.role_descendants(...)`, `.scope_descendants(
    ...)` — never `isinstance`-checks it (confirmed by grep before writing
    this). `__getattr__` forwarding is therefore a safe, minimal way to
    share one snapshot across two independent callers without changing
    `RbacClosures`, `is_hub_admin`, or `effective_pairs`'s own signatures —
    all three are shared by every other AC-gated surface in the app, so
    changing any of them to support this would be a far bigger, riskier
    edit than this file's own scope.
    """

    def __init__(self, db: Session) -> None:
        self._db = db
        self._real: RbacClosures | None = None

    def __getattr__(self, name: str):
        if self._real is None:
            self._real = RbacClosures(self._db)
        return getattr(self._real, name)


def _resolve_airtable_bundle_and_access(
    db: Session, link: str, current: CurrentHubUser, *, require_edit: bool = False
) -> tuple[AirtableComponentBundle | None, bool]:
    """Bundle fetch + access check, run TOGETHER in one `asyncio.to_thread`
    call from each of the six routes below.

    WHY THIS ISN'T JUST `Depends(get_viewer_access)`. That dependency
    (`dependencies.py:395`) is `async def` with a fully SYNCHRONOUS body —
    no `await` inside it at all — so FastAPI runs it straight on the shared
    event loop. This file already goes to deliberate lengths to keep
    synchronous SQLAlchemy work (the bundle fetch, right below) off that
    loop, via `asyncio.to_thread`, with a comment naming the ~165ms Neon
    round trip. Adding `Depends(get_viewer_access)` on top would reintroduce
    exactly that class of blocking call a second time, on every one of these
    six routes. Folding the access check into the SAME `to_thread` call the
    bundle fetch already uses avoids a second blocking dependency without
    duplicating `get_viewer_access`'s own three-line body — see
    `access_visibility_service.granted_single_node`'s docstring for the
    Option A vs. Option B measurement that also lives on this call.

    Uses `granted_single_node` (Option B — a single-node O(depth) fast
    path), not `resolve_viewer_access`/`compute_visibility` (Option A — the
    whole-tree fold `get_viewer_access` builds). Measured against live Neon
    before choosing: the whole-tree fold cost ~2.4s end to end for one
    non-admin request, almost entirely five full-table scans that scale with
    hub size; the single-node walk pays the same closure/grant cost but
    replaces those scans with a walk bounded by THIS component's own depth.
    See `scripts/profile_viewer_access.py` and that function's own
    docstring for the numbers and the reasoning in full.

    Returns `(None, False)` for an unknown link. Returns `(bundle, False)`
    for a link that resolves to a component the caller cannot see — the
    router turns BOTH into the identical 404, so neither response tells an
    unauthorized caller which case they hit.

    ONE `_LazyRbacClosures`, SHARED BETWEEN `is_hub_admin` AND
    `granted_single_node`, BUILT AT MOST ONCE. `is_hub_admin`'s branch 1
    (the JWT role — today's dominant path; `dependencies.py`'s own
    docstring notes `role_assignments` still holds only a handful of rows)
    short-circuits with ZERO queries and never touches the object at all,
    so an admin caller here still builds nothing. A non-JWT-admin caller
    reaches `is_hub_admin`'s branch 2, which builds the real `RbacClosures`
    on first use; if that caller then also isn't found admin,
    `granted_single_node` reuses the SAME already-built snapshot rather
    than building a second one — the fix for the double-build the previous
    shape of this function had (bare `closures=None` to both calls).

    `require_edit=True` answers EDIT instead of view (`granted_single_node`'s
    `edit_only`, the same single-node edit check `task_manager.py` uses).
    The two editor previews pass it for their `link` shape
    (plan_airtable_program_filter_2026-11-25.md §4.8): they take
    `personalizeEnabled`/`filters` from the request body and read with the
    STORED token, so view alone let any viewer turn personalization off and
    read unfiltered rows. A viewer then gets the same `(bundle, False)` as a
    stranger, so the router's 404 stays identical for both.
    """
    bundle, granted, _program_access = _resolve_airtable_read(
        db, link, current, require_edit=require_edit, program_filter_enabled=False
    )
    return bundle, granted


def _resolve_airtable_read(
    db: Session,
    link: str,
    current: CurrentHubUser,
    *,
    require_edit: bool = False,
    program_filter_enabled: bool | None = None,
) -> tuple[AirtableComponentBundle | None, bool, ProgramAccess | None]:
    """`_resolve_airtable_bundle_and_access` plus the caller's
    `ProgramAccess`, all in the SAME `asyncio.to_thread` call
    (plan_airtable_program_filter_2026-11-25.md §4.3, PF-3).

    `program_filter_enabled`: None reads the component's STORED
    `programFilterEnabled` (the viewer routes); the editor previews pass the
    request body's value instead. Access is computed only when the filter is
    on and the caller was granted, so a component with the filter off costs
    nothing extra. It reuses the request's one `_LazyRbacClosures`, so no
    second snapshot of the scope graph is built. Always the REAL caller
    (`current`), never a View As identity (D4).

    Returns `(bundle, granted, program_access)`; `program_access` is None
    when the filter is off, the caller is not granted, or the link is
    unknown.
    """
    bundle = get_airtable_component_bundle(db, link)
    if bundle is None:
        return None, False, None

    closures = _LazyRbacClosures(db)
    if is_hub_admin(db, current, closures=closures):
        granted = True
    else:
        granted = granted_single_node(
            db,
            current.hub_user_id,
            ("component", bundle.component_id),
            is_admin=False,
            closures=closures,
            edit_only=require_edit,
        )

    program_access: ProgramAccess | None = None
    if granted:
        enabled = (
            bool((bundle.config or {}).get("programFilterEnabled"))
            if program_filter_enabled is None
            else bool(program_filter_enabled)
        )
        if enabled:
            program_access = program_access_for_user(
                db, current.hub_user_id, closures=closures
            )
    return bundle, granted, program_access


# ══════════════════════════════════════════════════════════════════════
#   DEPRECATED — generic Airtable preview
#
#   Superseded by the two per-component endpoints above. Nothing in either
#   repo calls this any more: both former callers (AirtableWidget's view
#   fetch and the Property Panel's column discovery) moved to
#   `/airtable/component/{link}/rows` and `/airtable/component/preview`
#   when the PAT stopped being sent to browsers.
#
#   Kept only long enough to prove it is unused. It takes a caller-supplied
#   token and an arbitrary base/table, so it is a bring-your-own-credential
#   proxy: it grants no access the caller does not already have, but it is a
#   convenient tool for anyone holding a leaked token, and there is no reason
#   for it to exist now.
#
#   REMOVAL CRITERION: if `airtable.preview.deprecated_call` does not appear
#   in the logs after a full usage cycle in production, delete this endpoint
#   and `AirtableService.preview_from_url` with it. Logged rather than
#   deleted outright because an out-of-repo consumer cannot be ruled out
#   from here — the same reasoning that kept the tabs endpoints open.
# ══════════════════════════════════════════════════════════════════════
@router.get(
    "/airtable/preview",
    response_model=AirtablePreviewResponse,
    summary="[DEPRECATED] Read-only preview of an arbitrary Airtable table by share URL",
    deprecated=True,
    description="""
**Deprecated.** Use `/data/airtable/component/{link}/rows` (viewers) or
`/data/airtable/component/preview` (editors) instead. Those build the
Airtable formula server-side and never require a token in the browser.

Resolves a pasted Airtable share URL to a capped, read-only set of rows,
using a token supplied by the caller. Capped at 100 rows, no write-back.
Scheduled for removal once logs confirm it has no remaining callers.
""",
)
async def get_airtable_preview(
    url: str = Query(..., description="Airtable share URL to preview."),
    fields: list[str] | None = Query(
        default=None,
        description="Column names to return. Omit (or pass none) for all columns.",
    ),
    formula: str | None = Query(
        default=None,
        description="Airtable formula to filter rows (e.g. AND({Status}=\"Active\")).",
    ),
    x_airtable_pat: str = Header(
        alias="X-Airtable-PAT",
        description="Airtable Personal Access Token scoped to the widget's base. Required.",
    ),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _reject_encrypted_caller_token(x_airtable_pat)
    # Deliberately logs WHO called, so a surviving consumer can be identified
    # and migrated rather than merely counted. No token or formula is logged.
    logger.warning(
        "airtable.preview.deprecated_call caller=%s url=%s",
        getattr(_user, "email", "unknown"),
        url[:120],
    )
    return await airtable_service.preview_from_url(
        url, fields=fields, formula=formula, api_key=x_airtable_pat
    )


def _reject_encrypted_caller_token(token: str | None) -> None:
    """A token the CALLER supplies (header or body) that starts with `enc:`
    is a 400 before any Airtable call (plan_airtable_pat_encryption_2026-12-08.md
    §4.2, owner 2026-12-08). Without this it would reach the AirtableService
    tripwire and answer 500. The message never holds the value."""
    if secret_box.is_encrypted(token):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ENCRYPTED_TOKEN_INPUT_MESSAGE,
        )


# ══════════════════════════════════════════════════════════════════════
#   Airtable widget protected configuration
#
#   The only authenticated way to read/write an airtable widget's PAT,
#   source URL, personalize settings and access control. The canvas save
#   (PUT /v2/tabs/{id}/content) deliberately ignores those fields — see
#   AIRTABLE_PROTECTED_DATA_FIELDS in gridstack_service.py.
# ══════════════════════════════════════════════════════════════════════
@router.get(
    "/airtable/component/{link}/config",
    response_model=AirtableComponentConfigResponse,
    summary="Read a dashboard Airtable widget's configuration (never the PAT)",
)
def get_airtable_component_config_endpoint(
    link: str = Path(..., description="The component's stable `link`."),
    db: Session = Depends(get_db_v2),
    _user: UserInfo = Depends(get_current_user),
):
    config = get_airtable_component_config(db, link)
    if config is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Airtable component not found",
        )
    return config


@router.put(
    "/airtable/component/{link}/config",
    response_model=AirtableComponentConfigResponse,
    summary="Update a dashboard Airtable widget's protected configuration",
    description="""
Partial update — only the fields present in the request body are applied.

`pat` is three-way: omit it (or send an empty string) to keep the stored
token, send a non-empty string to replace it, or send an explicit `null`
to clear it. The token is never returned; use `hasPat` / `patHint`.

`programFilterEnabled` / `programFilterColumn`: when either is sent, the
resulting state may not be "on with no field"; that is a 400 and nothing in
the request is saved. Turning the filter off always succeeds.

Turning the program filter on (it was off), or sending a different `pat`
while it is on, also needs the token that will be stored to read the
table's schema (`schema.bases:read`), checked live with that token;
otherwise 400 and nothing is saved. Re-sending the stored values is never
checked.

A new `pat` (the widget's first token, or a different one) must also be able
to read the table's schema, program filter or not (field IDs, F5b): checked
live with that token, 400 and nothing saved when Airtable refuses it. When
Airtable can't be reached the token is saved, unless the program filter will
be on (then 400 "Couldn't check"). One schema check per request at most.
""",
)
def update_airtable_component_config_endpoint(
    link: str = Path(..., description="The component's stable `link`."),
    body: AirtableComponentConfigUpdate = Body(...),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db_v2),
    _user: UserInfo = Depends(get_current_user),
    access: ViewerAccess = Depends(get_viewer_access),
    session: EditSession = Depends(get_edit_session),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    # `model_fields_set` distinguishes "absent" from "explicitly null" —
    # which is the difference between preserving and clearing the PAT.
    provided = body.model_fields_set
    updates: dict[str, Any] = {}
    if "sourceUrl" in provided:
        updates["source_url"] = body.sourceUrl
    if "pat" in provided:
        updates["pat"] = body.pat
    if "personalizeEnabled" in provided:
        updates["personalize_enabled"] = body.personalizeEnabled
    if "personalizeColumn" in provided:
        updates["personalize_column"] = body.personalizeColumn
    if "programFilterEnabled" in provided:
        updates["program_filter_enabled"] = body.programFilterEnabled
    if "programFilterColumn" in provided:
        updates["program_filter_column"] = body.programFilterColumn
    if "access_control" in provided:
        updates["access_control"] = body.access_control

    try:
        # plan_airtable_pat_encryption_2026-12-08.md §4.2: an `enc:` token is
        # a 400 BEFORE the schema check below, which would otherwise send it
        # to Airtable (the service raises the same ValueError, for callers
        # other than this route).
        if "pat" in provided:
            reject_encrypted_token_input(body.pat)
        # plan_lock_propagation_2026-09-08.md §5.3 — this endpoint had NO
        # require_edit gate at all before this plan (called inside the Save
        # wave, handleSave step 4, but never itself checked); "add both
        # gates here, or a stale session keeps a live door into widget
        # config." BOTH means the full mechanical pair, not decision 6's
        # ancestor-only treatment — this write is part of the same save
        # wave the canvas save's own token covers.
        # D10 (plan_airtable_program_filter_2026-11-25.md §4.1): an Airtable
        # call, so it runs here, before the DB-only update, and rejects the
        # whole request before anything is written. Inside this `try` so its
        # edit and session gates answer exactly as the update's own do.
        _check_program_filter_schema_permission(
            db, link, body, provided,
            access=access, session=session, airtable_service=airtable_service,
        )
        # A new token hasn't read the field list yet: the field-ID sync
        # below must read it live with that token, not trust the cache.
        token_changed = False
        if "pat" in provided and (body.pat or "").strip():
            token_changed = body.pat.strip() != (get_airtable_pat_for_component(db, link) or "")
        config = update_airtable_component_config(db, link, access=access, session=session, **updates)
    except AccessDeniedError as exc:
        raise access_denied_to_http_exception(exc)
    except ValueError as exc:
        # §4.2 (plan_airtable_chart_widget_2026-08-13.md) — an access_control
        # that widens past the widget's gridstack ceiling. Every other
        # validation failure in this module surfaces the same way (see the
        # canvas-save path's own ValueError -> 400 handling). Also the program
        # filter saved on with no field (D9, plan_airtable_program_filter_
        # 2026-11-25.md §4.1), raised before anything is written.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    if config is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Airtable component not found",
        )

    config = _sync_field_ids_after_config_save(
        db, link, config, airtable_service=airtable_service, force_fresh=token_changed
    )

    # Warm-on-save: an admin just changed the fields that decide the row
    # cache's fingerprint (sourceUrl / personalize settings), so the OLD
    # cached entry (if any) no longer matches what a viewer would build.
    # Without this, the very first viewer after a save pays the full,
    # throttled table walk themselves. Scheduled as a background task so
    # the save's own response returns immediately rather than waiting on a
    # walk that can take well over a minute on a large table.
    background_tasks.add_task(_warm_after_config_save, link)

    return config


def _sync_field_ids_after_config_save(
    db: Session,
    link: str,
    config: dict[str, Any],
    *,
    airtable_service: AirtableService,
    force_fresh: bool,
) -> dict[str, Any]:
    """The config-save trigger of `sync_field_ids`
    (plan_airtable_field_ids_2026-11-26.md §4.5, FI-2): converts the widget
    while `AIRTABLE_FIELD_ID_CONVERSION` is on and keeps `fieldNames`
    current, after the config update has committed. The caller holds the
    edit lock, so the lock rule lets it run (`SyncTrigger.CONFIG_SAVE`).

    The field list is read with the widget's own token: live when this
    request changed the token; live when the widget has no `fieldNames` yet,
    unless a recent read already failed for this token or table; else
    cache-first (every Save PUTs the config of every Airtable widget on the
    canvas, so a live read each time would cost one schema call per widget
    per Save), and never while the cache is disabled
    (`read_field_list_for_sync`). This runs in the threadpool (a sync
    endpoint), so the async read goes back to the event loop with
    `anyio.from_thread.run`.

    Best effort: the settings are already saved, so a failure here is
    logged and the save still succeeds. Returns the config as stored after
    the sync (the PUT's response and the frontend's re-read then agree),
    with the update's receipts. The update's own `upsert` receipt already
    tells the Agent to re-index this widget, so no server push here.
    """

    def _read(base_id: str, table_id: str, api_key: str, fresh: bool):
        return anyio.from_thread.run(
            functools.partial(
                airtable_service.read_field_list_for_sync,
                base_id=base_id, table_id=table_id, api_key=api_key, fresh=fresh,
                # Only a token this request saved is read live past a recent
                # failure; a widget that merely has no record yet is not.
                token_changed=force_fresh,
            )
        )

    try:
        result = sync_field_ids(
            db,
            link,
            trigger=SyncTrigger.CONFIG_SAVE,
            read_field_list=_read,
            force_fresh=force_fresh,
        )
    except Exception:
        logger.exception("Field ID sync after a config save failed (link=%s)", link)
        return config
    if not result.written:
        return config
    refreshed = get_airtable_component_config(db, link)
    if refreshed is None:
        return config
    refreshed["search_updates"] = config.get("search_updates") or []
    return refreshed


PROGRAM_FILTER_SCHEMA_PERMISSION_MESSAGE = (
    "This component's Airtable token needs the schema.bases:read permission "
    "to use the program filter. This component's Airtable settings were not saved."
)
PROGRAM_FILTER_SCHEMA_CHECK_FAILED_MESSAGE = (
    "Couldn't check this component's Airtable token. Try again."
)
PROGRAM_FILTER_NO_TOKEN_MESSAGE = (
    "Add an Airtable token for this component to use the program filter. "
    "This component's Airtable settings were not saved."
)
# F5b (plan_airtable_field_ids §4.7, FI-4): a token saved from now on.
TOKEN_SCHEMA_PERMISSION_MESSAGE = (
    "This Airtable token needs the schema.bases:read permission, so that "
    "renamed or deleted fields don't break this component. Add the permission "
    "to the token, or use another token. This component's Airtable settings "
    "were not saved."
)


def _check_program_filter_schema_permission(
    db: Session,
    link: str,
    body: AirtableComponentConfigUpdate,
    provided: set[str],
    *,
    access: ViewerAccess | None,
    session: EditSession | None,
    airtable_service: AirtableService,
) -> None:
    """D10 (plan_airtable_program_filter_2026-11-25.md §4.1, PF-4): when the
    RESULTING state has the program filter on, and this request REALLY turns
    it on (stored off) or sends a token that differs from the stored one,
    the token that will be stored must read the table's schema. One live
    Metadata read with that token (`check_schema_permission`), never the
    shared schema cache. Raises a 400 before anything is written, like D9.

    Compared with what is stored, not with what the request names: the
    canvas save resends every protected setting on each save
    (`planAirtableConfigFlush`), so a filter already on, or the same token
    sent again, is never checked. Otherwise a permission removed later in
    Airtable (which does not stop the filter) or a network failure would
    reject every later save of the widget's settings.

    Never calls Airtable when the request turns the filter off, changes
    nothing that triggers the check, or leaves the field blank (D9 rejects
    that afterwards without an Airtable call). The edit gate and the live
    edit session gate run first (the same pair the update itself runs, so
    they answer the same way), so a caller who couldn't save never makes
    this component's token call Airtable.

    F5b (plan_airtable_field_ids §4.7, FI-4), merged into the same single
    check: a NEW token (a widget's first token, or a different one) must
    read the table's schema whatever the program filter says, checked live
    with that token before anything is written. The same token resent, a
    blank `pat` ("leave it alone") and a cleared token (`null`) are never
    checked. A refusal is a 400. "Could not check" (network, rate limit,
    5xx, no source URL yet) is a 400 only while the program filter will be
    on (D10, which needs the permission to work at all); otherwise the token
    is saved and the config-save sync's own live read decides: a refused
    token leaves the widget on names with the F5 warning (owner,
    2026-12-01). One Metadata read per PUT at most, never two.
    """
    sends_on = "programFilterEnabled" in provided and bool(body.programFilterEnabled)
    sent_pat = (body.pat or "").strip() if "pat" in provided else ""
    if not sends_on and not sent_pat:
        return  # no DB read, no Airtable call

    bundle = get_airtable_component_bundle(db, link)
    if bundle is None:
        return  # the update itself answers 404
    node = ("component", bundle.component_id)
    require_edit(access, node)
    _require_live_session(db, session, node)

    stored = bundle.config or {}
    stored_on = bool(stored.get("programFilterEnabled"))
    turning_on = sends_on and not stored_on
    new_pat = sent_pat if sent_pat and sent_pat != (bundle.pat or "").strip() else ""
    if not turning_on and not new_pat:
        return
    resulting_on = (
        bool(body.programFilterEnabled) if "programFilterEnabled" in provided else stored_on
    )
    resulting_column = (
        body.programFilterColumn
        if "programFilterColumn" in provided
        else stored.get("programFilterColumn")
    )
    if resulting_on and not str(resulting_column or "").strip():
        return  # D9's 400, raised by the update before anything is written

    # D10: the program filter will be on and this request turns it on or
    # changes the token. Otherwise only F5b (a new token) is checked.
    program_check = resulting_on
    if program_check:
        if new_pat:
            token = new_pat
        elif "pat" in provided and body.pat is None:
            token = None  # this request clears the token
        else:
            token = bundle.pat
        if not (token or "").strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=PROGRAM_FILTER_NO_TOKEN_MESSAGE,
            )
    elif new_pat:
        token = new_pat
    else:
        return
    url = (
        (body.sourceUrl or "") if "sourceUrl" in provided else (stored.get("sourceUrl") or "")
    ).strip()

    readable = airtable_service.check_schema_permission(url=url, api_key=token)
    if readable is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                PROGRAM_FILTER_SCHEMA_PERMISSION_MESSAGE
                if program_check
                else TOKEN_SCHEMA_PERMISSION_MESSAGE
            ),
        )
    if readable is None:
        if program_check:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=PROGRAM_FILTER_SCHEMA_CHECK_FAILED_MESSAGE,
            )
        logger.info(
            "Airtable token check could not be made (link=%s): the new token is "
            "saved and the field ID sync's own read decides (F5b)",
            link,
        )


# ══════════════════════════════════════════════════════════════════════
#   Reading by field ID (plan_airtable_field_ids_2026-11-26.md §4.3, FI-3)
#
#   Every widget read resolves the saved settings first (`resolve_read`,
#   the one resolve step) and passes the RESOLVED settings and its
#   `id_read` to the service, so every cache key builder (the readers, the
#   warm-on-save, the scheduled refresh) sees the same IDs.
# ══════════════════════════════════════════════════════════════════════


async def _resolve_widget_read(
    airtable_service: AirtableService,
    bundle: AirtableComponentBundle,
    source_url: str,
    *,
    check_sync: bool = True,
) -> ReadResolution:
    """The widget's stored settings resolved for this read (token rule:
    the shared field list only with a `fieldNames` record)."""
    return await resolve_read(
        airtable_service,
        url=source_url,
        api_key=bundle.pat,
        settings=widget_settings(bundle.data, bundle.config),
        # `getattr`: a bundle without the attribute (only hand-built test
        # stand-ins) reads as "no record", today's name path.
        field_names=getattr(bundle, "field_names", None),
        widget_type=bundle.widget_type,
        check_sync=check_sync,
    )


def _with_field_maps(response: Any, resolution: ReadResolution) -> Any:
    """`field_names` / `field_ids` (§5) on a widget response that has them.
    Rows and `fields` are already labelled by current names."""
    if resolution.id_read is None:
        return response
    update: dict[str, Any] = {}
    if hasattr(response, "field_names"):
        update["field_names"] = resolution.field_names_out()
    if hasattr(response, "field_ids"):
        columns = list(getattr(response, "fields", None) or [])
        title = getattr(response, "title_field", None)
        if isinstance(title, str) and title and title not in columns:
            columns.insert(0, title)
        update["field_ids"] = resolution.field_ids_out(columns)
    return response.model_copy(update=update) if update else response


# ══════════════════════════════════════════════════════════════════════
#   Deleted fields (plan_airtable_field_ids_2026-11-26.md §4.4, FI-4)
#
#   Decided per read BEFORE the service runs (no cache walk, no records
#   read for a blocked widget), from a field list read just now with the
#   widget's own token (`confirm_deleted`); the records read's own 422 for
#   an ID the request's fresh list lacks is the backstop
#   (`confirm_from_rejection`). Blocked responses carry
#   `personalize_blocked=True` so a frontend that only knows
#   `program_field_missing` still shows its generic blocked message.
# ══════════════════════════════════════════════════════════════════════


async def _confirm_widget_deleted(
    airtable_service: AirtableService,
    link: str,
    bundle: AirtableComponentBundle,
    source_url: str,
    resolution: ReadResolution,
    *,
    check_sync: bool = True,
) -> tuple[ReadResolution, DeletedFields]:
    """`confirm_deleted` for a widget's stored settings, remembered per
    component (viewer reads and the snapshot; never a preview)."""
    return await confirm_deleted(
        airtable_service,
        resolution,
        url=source_url,
        settings=widget_settings(bundle.data, bundle.config),
        field_names=getattr(bundle, "field_names", None),
        widget_type=bundle.widget_type,
        check_sync=check_sync,
        marker_link=link,
    )


async def _deleted_after_rejection(
    airtable_service: AirtableService,
    link: str | None,
    bundle: AirtableComponentBundle | None,
    source_url: str,
    resolution: ReadResolution,
    settings: dict[str, Any] | None = None,
) -> DeletedFields | None:
    """The backstop: a blocking decision when the records read found a
    deleted ID with the request's fresh list, else None."""
    if resolution.id_read is None or not resolution.id_read.deleted_ids:
        return None
    decision = await confirm_from_rejection(
        airtable_service,
        resolution,
        url=source_url,
        settings=(
            settings if settings is not None else widget_settings(bundle.data, bundle.config)
        ),
        field_names=getattr(bundle, "field_names", None) if bundle is not None else None,
        widget_type=bundle.widget_type if bundle is not None else None,
        marker_link=link,
    )
    return decision if decision is not None and decision.blocked else None


def _with_deleted(response: Any, decision: DeletedFields) -> Any:
    """The FI-4 keys (`DeletedFieldsKeys`) on a widget response."""
    if not hasattr(response, "missing_fields"):
        return response
    return response.model_copy(update=decision.response_keys())


async def _read_unless_deleted(
    airtable_service: AirtableService,
    *,
    link: str,
    bundle: AirtableComponentBundle,
    source_url: str,
    resolution: ReadResolution,
    read: Any,
    blocked: Any,
    check_sync: bool = True,
) -> tuple[ReadResolution, Any]:
    """A viewer read with FI-4 around it. `read(resolution, decision)` is
    the service call; `blocked(resolution, decision)` builds the blocked
    response. Returns the resolution the read used (re-resolved when a
    fresh list was read) and the response with the FI-4 keys."""
    resolution, decision = await _confirm_widget_deleted(
        airtable_service, link, bundle, source_url, resolution, check_sync=check_sync
    )
    if decision.blocked:
        return resolution, _with_deleted(blocked(resolution, decision), decision)
    try:
        response = await read(resolution, decision)
    except Exception:
        late = await _deleted_after_rejection(
            airtable_service, link, bundle, source_url, resolution
        )
        if late is None:
            raise
        return resolution, _with_deleted(blocked(resolution, late), late)
    late = await _deleted_after_rejection(airtable_service, link, bundle, source_url, resolution)
    if late is not None:
        return resolution, _with_deleted(blocked(resolution, late), late)
    return resolution, _with_deleted(response, decision)


def _blocked_parts(source_url: str) -> dict[str, Any]:
    base_id, table_id, view_id = AirtableService._parse_airtable_share_url(source_url)
    return {"base_id": base_id, "table_id": table_id, "view_id": view_id}


def _blocked_label(resolution: ReadResolution, value: Any) -> str:
    if resolution.id_read is None:
        return str(value or "")
    return str(resolution.id_read.label(value) or "")


def _blocked_columns(resolution: ReadResolution, decision: DeletedFields) -> list[str]:
    """The widget's chosen columns, labelled, the deleted ones left out (so
    no `fldXXX` and no column that no longer exists)."""
    raw = resolution.settings.get("selectedColumns")
    columns = [c for c in (raw if isinstance(raw, list) else []) if str(c or "").strip()]
    return [_blocked_label(resolution, c) for c in without_deleted(columns, decision)]


def _blocked_rows(source_url: str):
    def _build(resolution: ReadResolution, decision: DeletedFields) -> AirtableWidgetRowsResponse:
        return AirtableWidgetRowsResponse(
            **_blocked_parts(source_url),
            fields=_blocked_columns(resolution, decision),
            rows=[],
            next_cursor=None,
            **decision.blocked_keys(),
        )

    return _build


def _blocked_full_rows(source_url: str):
    def _build(resolution: ReadResolution, decision: DeletedFields) -> AirtableWidgetFullRowsResponse:
        return AirtableWidgetFullRowsResponse(
            **_blocked_parts(source_url),
            fields=_blocked_columns(resolution, decision),
            field_types={},
            rows=[],
            available=True,
            page_size=get_settings().AIRTABLE_WIDGET_FULL_VIEW_PAGE_SIZE,
            **decision.blocked_keys(),
        )

    return _build


def _blocked_metric(source_url: str):
    def _build(resolution: ReadResolution, decision: DeletedFields) -> AirtableWidgetMetricResponse:
        return AirtableWidgetMetricResponse(
            **_blocked_parts(source_url),
            aggregation=str(resolution.settings.get("aggregation") or "count"),
            value=None,
            available=True,
            **decision.blocked_keys(),
        )

    return _build


def _blocked_chart(source_url: str, aggregation: str | None = None):
    def _build(resolution: ReadResolution, decision: DeletedFields) -> AirtableWidgetChartResponse:
        group = resolution.settings.get("groupField")
        return AirtableWidgetChartResponse(
            **_blocked_parts(source_url),
            aggregation=str(aggregation or resolution.settings.get("aggregation") or "count"),
            group_field=(
                "" if group in decision.deleted_refs else _blocked_label(resolution, group)
            ),
            groups=[],
            available=True,
            **decision.blocked_keys(),
        )

    return _build


def _blocked_drilldown(source_url: str):
    def _build(resolution: ReadResolution, decision: DeletedFields) -> AirtableWidgetDrilldownResponse:
        title = resolution.settings.get("drilldownTitleField")
        return AirtableWidgetDrilldownResponse(
            **_blocked_parts(source_url),
            title_field=(
                "" if title in decision.deleted_refs else _blocked_label(resolution, title)
            ),
            fields=[],
            available=True,
            **decision.blocked_keys(),
        )

    return _build


# At most one background field-ID sync per component per this many seconds
# (the lock is left to expire, never released: a sync that can't write, a
# widget under an edit lock or a token that can't read, is not retried on
# every view).
_FIELD_ID_SYNC_LOCK_SECONDS = 60

# A widget whose token can't read the field list (no `schema.bases:read`,
# F5) never gets a `fieldNames` record, so every view of it asks for a sync,
# forever. Once Airtable has refused the token, the background trigger AND
# the cache refresh hook (FI-5) leave that widget alone for this long: a
# permission added later to the same token is noticed within the hour, by a
# read or by the hook. Remembered per component AND token, so a replaced
# token is tried at once.
_FIELD_ID_SYNC_REFUSED_SECONDS = 3600


def _field_id_sync_refused_key(cache: Any, component_id: int, token: str) -> str:
    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return f"airtable:{cache.version}:field_id_sync_refused:{component_id}:{fingerprint}"


def _schedule_field_id_sync(
    background_tasks: BackgroundTasks | None,
    link: str,
    bundle: AirtableComponentBundle,
    source_url: str,
    resolution: ReadResolution,
) -> None:
    """The background-read trigger of `sync_field_ids` (§4.5): a read of an
    unconverted widget (setting on), of a widget without a `fieldNames`
    record, or of one whose list shows a newer name than `fieldNames`.
    Runs after the response is sent; the viewer never waits. Never from an
    editor preview (F2)."""
    if background_tasks is None or not resolution.needs_sync:
        return
    if not (bundle.pat or "").strip():
        return
    background_tasks.add_task(
        _background_field_id_sync,
        link,
        bundle.component_id,
        source_url,
        bundle.pat,
        bundle.field_names is not None,
    )


async def _background_field_id_sync(
    link: str, component_id: int, source_url: str, pat: str, has_record: bool
) -> None:
    """The background-read trigger (FI-3): `_run_field_id_sync` with
    `SyncTrigger.BACKGROUND_READ`, after a read. Never raises."""
    await _run_field_id_sync(
        link, component_id, source_url, pat, has_record, trigger=SyncTrigger.BACKGROUND_READ
    )


# What the shared routine logs each trigger as.
_FIELD_ID_SYNC_LOG_NAMES = {
    SyncTrigger.BACKGROUND_READ: "background sync",
    SyncTrigger.JOB: "cache refresh hook",
}


async def _run_field_id_sync(
    link: str,
    component_id: int,
    source_url: str,
    pat: str,
    has_record: bool,
    *,
    trigger: SyncTrigger,
) -> str | None:
    """`sync_field_ids` for one component, shared by the background read
    (`SyncTrigger.BACKGROUND_READ`, FI-3) and the cache refresh hook
    (`SyncTrigger.JOB`, FI-5). Returns the outcome (`sync_field_ids`'
    outcomes; `locked` when the per-component lock or an edit lock is held,
    `no_permission` for a refused token without a record, `failed` for no
    list or an exception), or None when nothing ran because the cache is
    off. Never raises.

    * One at a time per component: a short cache lock
      (`_FIELD_ID_SYNC_LOCK_SECONDS`), left to expire, shared by both
      triggers, so a view and the hook never both run. Lock held: `locked`
      (owner, 2026-12-02), tried again next time. With the cache off
      nothing runs (the sync could read no list anyway).
    * A widget without a record whose token Airtable refused
      (`no_permission`) is left alone for `_FIELD_ID_SYNC_REFUSED_SECONDS`:
      it can never get a record, so without this every view (and every
      refresh pass) of it would end in a lock, a DB session and a refused
      schema read.
    * Its OWN database sessions, never the request's (a background task's
      request is already closed).
    * The edit lock is checked first, before any Airtable call (the sync
      checks it again before it writes).
    * The DB connection is never held during the Airtable call (FI-2 review
      item): the field list is read BEFORE the sync's session opens, with
      `read_field_list_for_sync`'s rule (cache-first with a record; live
      without one unless a recent read failed), and handed in. The reader
      answers `failed` if the stored token, table or record changed in
      between, so a list is never applied to another table or token.
    * Then the Agent re-index (`queue_component_reindex`) when the sync
      changed a label (`reindex_needed`): a server write has no browser
      receipt. Best effort; it never changes the outcome.
    """
    name = _FIELD_ID_SYNC_LOG_NAMES.get(trigger, trigger.value)
    try:
        cache = get_cache_service()
        if not cache.enabled:
            return None
        table = airtable_table_of(source_url)
        token = (pat or "").strip()
        if table is None or not token:
            return "failed"
        refused_key = _field_id_sync_refused_key(cache, component_id, token)
        if not has_record and await cache.get(refused_key) is not None:
            # This token was refused the field list within the last hour:
            # no lock, no DB session, no Airtable call (one cache read).
            return "no_permission"
        lock = await cache.acquire_lock(
            f"airtable:{cache.version}:field_id_sync:{component_id}",
            ttl_seconds=_FIELD_ID_SYNC_LOCK_SECONDS,
        )
        if not lock:
            return "locked"

        def _locked() -> bool:
            db = SessionLocalV2()
            try:
                return is_edit_locked(db, ("component", component_id))
            finally:
                db.close()

        if await asyncio.to_thread(_locked):
            return "locked"

        service = get_airtable_service()
        pre_read = await service.read_field_list_for_sync(
            base_id=table[0], table_id=table[1], api_key=token, fresh=not has_record
        )
        if pre_read[0] is None and not has_record:
            # No list and no record: nothing the sync could write (a
            # `no_permission` only removes a record), so no DB work either.
            if pre_read[1] == "no_permission":
                await cache.set(
                    refused_key,
                    {"refused": True},
                    ttl_seconds=_FIELD_ID_SYNC_REFUSED_SECONDS,
                )
                return "no_permission"
            return "failed"

        def _reader(base_id: str, table_id: str, api_key: str, fresh: bool):
            if (base_id, table_id) != table or (api_key or "").strip() != token:
                return None, "failed"
            if fresh and has_record:
                # The record went away since the read: this list was read
                # cache-first, not live with the token.
                return None, "failed"
            return pre_read

        def _run():
            db = SessionLocalV2()
            try:
                return sync_field_ids(db, link, trigger=trigger, read_field_list=_reader)
            finally:
                db.close()

        result = await asyncio.to_thread(_run)
        logger.info("Airtable field ID %s: link=%s -> %s", name, link, result.outcome)
        if result.reindex_needed:
            try:
                await queue_component_reindex([component_id])
            except Exception:
                logger.exception(
                    "Airtable field ID %s: Agent re-index failed (link=%s)", name, link
                )
        return result.outcome
    except Exception:
        logger.exception("Airtable field ID %s failed (link=%s)", name, link)
        return "failed"


async def _warm_after_config_save(link: str) -> None:
    """Fire-and-forget cache warm, scheduled right after an admin saves an
    Airtable widget's config (see `update_airtable_component_config_endpoint`).

    Runs its OWN database session rather than reusing the request's: a
    FastAPI background task executes after the response has been sent, by
    which point the request's own `db` dependency may already be torn
    down — reusing it here is the exact footgun FastAPI's own docs warn
    about for background tasks plus request-scoped sessions.

    Mirrors `_refresh_one`'s body (same bundle lookup, same guard, same
    `warm_widget_cache` call) but must never raise: a warm failure here is
    just a missed optimization on an already-successful save, never an
    error the admin should see.
    """
    db = SessionLocalV2()
    try:
        # Plain sync SQLAlchemy — off the event loop, same as every other
        # call site of this accessor (finding #8).
        bundle = await asyncio.to_thread(get_airtable_component_bundle, db, link)
        if bundle is None:
            return  # deleted/renamed between the save committing and this running
        config = bundle.config
        source_url = (config.get("sourceUrl") or "").strip()
        if not source_url or not bundle.pat:
            return  # nothing to fetch yet — same guard `_refresh_one` uses
        service = get_airtable_service()
        # The SAME resolve step every reader runs (FI-3), so the warmed key
        # (resolved IDs + the ID marker, or today's key) is the key a viewer
        # reads.
        resolution = await _resolve_widget_read(service, bundle, source_url, check_sync=False)
        stored = resolution.settings
        outcome = await service.warm_widget_cache(
            widget_type=bundle.widget_type,
            link=link,
            url=source_url,
            api_key=bundle.pat,
            selected_columns=stored.get("selectedColumns") or None,
            filters=stored.get("filters") or None,
            personalize_enabled=bool(stored.get("personalizeEnabled")),
            personalize_column=stored.get("personalizeColumn"),
            # Same stored settings every reader uses, through the same
            # `program_cache_column` helper inside, so the warmed key is the
            # key a viewer reads (plan_airtable_program_filter §4.6).
            program_filter_enabled=bool(stored.get("programFilterEnabled")),
            program_filter_column=stored.get("programFilterColumn"),
            id_read=resolution.id_read,
        )
        logger.info("Airtable warm-on-save: link=%s -> %s", link, outcome)
    except Exception:
        logger.exception("Airtable warm-on-save failed for link=%s", link)
    finally:
        db.close()


@router.get(
    "/airtable/component/{link}/rows",
    response_model=AirtableWidgetRowsResponse,
    summary="Rows for a dashboard Airtable widget, filtered server-side",
    description="""
Returns one page (max 100 rows) of the widget's data, fetched by the server
under the widget's stored token.

The caller supplies only a page `cursor`. The Airtable formula is built
server-side from the widget's stored filters plus — when personalization is
on — the caller's own authenticated email, so a viewer cannot widen what
they are shown by tampering with the request.

If personalization is enabled but cannot be applied, the response is empty
with `personalize_blocked: true`; it never falls back to unfiltered rows.
""",
    responses={403: {"description": "Caller does not satisfy the widget's access control"}},
)
async def get_airtable_component_rows(
    link: str = Path(..., description="The component's stable `link`."),
    cursor: str | None = Query(
        default=None,
        description="Opaque next-page cursor from a previous response.",
    ),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    user = current.info

    # ONE bundle instead of three independent accessors: config + pat + data
    # each used to re-query the same ComponentV2 and PageContentV2 rows, so
    # this endpoint issued 6 queries to read 2 rows on EVERY request — cache
    # hit, cache miss and live oversized fallback alike
    # (plan_airtable_cache_scaling_2026-08-08.md §4.7).
    #
    # Plain sync SQLAlchemy (finding #8) — off the event loop via to_thread
    # so this ~165ms Neon round trip doesn't stall every other in-flight
    # request on the shared asyncio loop. The access-control check (§5 of
    # plan_ac_enforcement_closeout_2026-09-09.md) runs in the SAME thread —
    # see `_resolve_airtable_bundle_and_access`'s own docstring for why it
    # is not a second `Depends(get_viewer_access)`.
    bundle, granted, program_access = await asyncio.to_thread(
        _resolve_airtable_read, db, link, current
    )
    if bundle is None or not granted:
        # Same message and status for "no such widget" and "you cannot see
        # this widget" — a deep link to a hidden node must not confirm the
        # node exists (§5.4; matches get_component_location, tabs_v2.py:179).
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Airtable component not found",
        )
    config = bundle.config

    source_url = (config.get("sourceUrl") or "").strip()
    if not source_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no source URL configured",
        )

    # `.pat` is the ONLY place the token is read, and it goes straight to the
    # outbound Airtable call below — never into a response (L12).
    pat = bundle.pat
    if not pat:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no access token configured",
        )

    # FI-3: the saved settings resolved to field IDs (or today's names).
    resolution = await _resolve_widget_read(airtable_service, bundle, source_url)

    # Cache sits strictly BELOW the access-control check above — never
    # decorate this handler with @airtable_cache, which would serve a
    # cached hit before that check ever ran (plan §3.1).
    #
    # The default order (group, then sort; advanced-filters plan §11) comes
    # from STORAGE only. There is deliberately no ordering query parameter:
    # the caller supplies a cursor and nothing else.
    async def _read(res: ReadResolution, _decision: DeletedFields):
        stored = res.settings
        return await airtable_service.fetch_widget_rows_cached(
            link=link,
            url=source_url,
            api_key=pat,
            caller_email=user.email,
            selected_columns=stored.get("selectedColumns") or None,
            filters=stored.get("filters") or None,
            personalize_enabled=bool(stored.get("personalizeEnabled")),
            personalize_column=stored.get("personalizeColumn"),
            program_filter=ProgramFilter.from_config(stored, program_access),
            cursor=cursor,
            order=ao.widget_default_order(
                default_group=stored.get("defaultGroup"),
                default_sort=stored.get("defaultSort"),
            ),
            id_read=res.id_read,
        )

    # FI-4: a widget using a deleted field is blocked before any read.
    resolution, response = await _read_unless_deleted(
        airtable_service,
        link=link,
        bundle=bundle,
        source_url=source_url,
        resolution=resolution,
        read=_read,
        blocked=_blocked_rows(source_url),
    )
    _schedule_field_id_sync(background_tasks, link, bundle, source_url, resolution)
    return _with_field_maps(response, resolution)


@router.get(
    "/airtable/component/{link}/metric",
    response_model=AirtableWidgetMetricResponse,
    summary="Count/Sum aggregation for a dashboard Airtable Metric widget",
    description="""
Returns a single computed value (Count of matching records, or Sum of one
field across them) for a Metric widget, fetched server-side under the
widget's stored token.

The aggregation choice and (for Sum) the field name are read from the
widget's OWN stored configuration — never from the request — same
"caller cannot widen what they're shown" contract as
`/airtable/component/{link}/rows`. When personalization is enabled, the
value is computed over just the caller's own matching rows.

Computed over the SAME cached full row set the Table widget's `/rows`
endpoint uses. A table too large to cache reports `available: false` rather
than an approximate value — there is no partial-fetch equivalent for an
aggregate.
""",
    responses={403: {"description": "Caller does not satisfy the widget's access control"}},
)
async def get_airtable_component_metric(
    link: str = Path(..., description="The component's stable `link`."),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    user = current.info

    # Same bundle+access/source-url/pat shape as get_airtable_component_rows
    # — see the comments there, including why the access check rides the
    # same to_thread call as the bundle fetch instead of a second
    # Depends(get_viewer_access).
    bundle, granted, program_access = await asyncio.to_thread(
        _resolve_airtable_read, db, link, current
    )
    if bundle is None or not granted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Airtable component not found",
        )
    config = bundle.config

    source_url = (config.get("sourceUrl") or "").strip()
    if not source_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no source URL configured",
        )

    pat = bundle.pat
    if not pat:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no access token configured",
        )

    resolution = await _resolve_widget_read(airtable_service, bundle, source_url)

    async def _read(res: ReadResolution, _decision: DeletedFields):
        stored = res.settings
        return await airtable_service.fetch_widget_metric_cached(
            link=link,
            url=source_url,
            api_key=pat,
            caller_email=user.email,
            aggregation=stored.get("aggregation") or "count",
            sum_field=stored.get("sumField") or None,
            filters=stored.get("filters") or None,
            personalize_enabled=bool(stored.get("personalizeEnabled")),
            personalize_column=stored.get("personalizeColumn"),
            program_filter=ProgramFilter.from_config(stored, program_access),
            id_read=res.id_read,
            **_metric_count_options(stored),
        )

    # FI-4: blocked before the cache walk; a deleted click-through detail
    # or title field doesn't block, the response reports it.
    resolution, response = await _read_unless_deleted(
        airtable_service,
        link=link,
        bundle=bundle,
        source_url=source_url,
        resolution=resolution,
        read=_read,
        blocked=_blocked_metric(source_url),
    )
    _schedule_field_id_sync(background_tasks, link, bundle, source_url, resolution)
    return _with_field_maps(response, resolution)


def _metric_count_options(stored: dict) -> dict:
    """The Metric widget's Count-dedupe settings, read from the widget's OWN
    stored data (never the request). The single reader shared by BOTH
    `fetch_widget_metric_cached` callers — the `/metric` route and
    `get_airtable_personal_context` (the Agent path) — so the Agent can never
    report a different number from the one the dashboard shows.
    """
    return {
        "count_field": str(stored.get("countField") or "").strip() or None,
        "count_distinct": bool(stored.get("countDistinct")),
        "count_ignore_empty": bool(stored.get("countIgnoreEmpty")),
    }


# Registered BEFORE its /{link}-shaped GET sibling below, so a request here
# is never captured as a link lookup — same precedent as
# /airtable/component/preview vs. the /{link}/... GET routes (decision 3,
# plan §3.6/L1). Methods differ (POST vs GET) so the two can never actually
# collide, but the ordering is kept as the deliberate, defensive convention.
@router.post(
    "/airtable/component/chart/preview",
    response_model=AirtableWidgetChartResponse,
    summary="Preview a Chart widget's in-progress settings (Property Panel)",
    description="""
Preview settings that have not been saved yet — used by the Property Panel's
Chart configuration fields and the in-canvas edit preview.

Same two-shape resolution as `/airtable/component/preview`: send **either**
your own `pat` + `sourceUrl`, **or** a `link` alone (token and source URL
come from storage, and the caller needs **edit** on the widget, otherwise
404). A `sourceUrl`
that differs from the stored one while relying on the stored token is
rejected.

Answered from the widget's already-warmed cache entry when one exists and
matches the requested filters (`partial: false`); otherwise from one
Airtable read capped at 100 records (`partial: true`). Never warms the
cache itself — see `AirtableService.preview_widget_chart`'s docstring.
""",
    responses={403: {"description": "Caller does not satisfy the widget's access control"}},
)
async def preview_airtable_component_chart(
    body: AirtableChartPreviewRequest = Body(...),
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    user = current.info

    # Same two-shape resolution as preview_airtable_component — see the
    # comments there. Deliberately not extracted into a shared helper for
    # this first duplication (two call sites); a third would earn one.
    body_pat = (body.pat or "").strip()
    _reject_encrypted_caller_token(body_pat)
    # Program filter settings come from the BODY here (the unsaved panel
    # state, plan_airtable_program_filter_2026-11-25.md PF-3), the viewer's
    # access from the caller, exactly as the email filter uses the caller's
    # email. The `link` shape already needs edit (PF-1).
    program_on = bool(body.programFilterEnabled)
    program_access: ProgramAccess | None = None
    body_url = (body.sourceUrl or "").strip()
    link = (body.link or "").strip() or None

    if body_pat:
        if not body_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="sourceUrl is required when supplying a pat",
            )
        url, api_key = body_url, body_pat
        link = None
        bundle_field_names = None
        if program_on:
            # Own token: no component to resolve, but the program filter
            # still uses the CALLER's own programs (PF-3), off the event
            # loop like every other DB read here.
            program_access = await asyncio.to_thread(
                program_access_for_user, db, current.hub_user_id
            )

    elif link:
        # §5 of plan_ac_enforcement_closeout_2026-09-09.md gates only THIS
        # branch — the body-pat branch above never resolves a component and
        # needs no fold, the caller supplied their own credential.
        # EDIT, not view (plan_airtable_program_filter_2026-11-25.md §4.8):
        # personalization and filters come from the body here, so a viewer
        # could otherwise read the stored token's unfiltered aggregates.
        bundle, granted, program_access = await asyncio.to_thread(
            _resolve_airtable_read,
            db,
            link,
            current,
            require_edit=True,
            program_filter_enabled=program_on,
        )
        if bundle is None or not granted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Airtable component not found",
            )
        config = bundle.config

        stored_url = (config.get("sourceUrl") or "").strip()

        if body_url and body_url != stored_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Enter the access token for the new source URL — the "
                    "stored token is only valid for the stored URL."
                ),
            )

        if not stored_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This Airtable widget has no source URL configured",
            )

        stored_pat = bundle.pat
        if not stored_pat:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This Airtable widget has no access token configured",
            )

        url, api_key = stored_url, stored_pat
        bundle_field_names = bundle.field_names

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide either a link, or a pat with a sourceUrl",
        )

    # FI-3: the body's settings (IDs from a new panel, names from an old
    # one) resolved like the widget's own read: the stored `fieldNames` and
    # the cached list (token rule), so the cached branch builds the same key
    # as `/chart`. Own-token shape: no record, so names stay names unless the
    # body holds IDs. Never writes (F2): no background sync from here.
    body_settings = {
        "filters": body.filters,
        "groupField": body.groupField,
        "sumField": body.sumField,
        "countField": (body.countField or "").strip() or None,
        "aggregation": body.aggregation,
        "countDistinct": bool(body.countDistinct),
        "countIgnoreEmpty": bool(body.countIgnoreEmpty),
        "personalizeEnabled": bool(body.personalizeEnabled),
        "personalizeColumn": body.personalizeColumn,
        "programFilterEnabled": program_on,
        "programFilterColumn": body.programFilterColumn,
    }
    resolution = await resolve_read(
        airtable_service,
        url=url,
        api_key=api_key,
        settings=body_settings,
        field_names=bundle_field_names,
        check_sync=False,
    )
    # FI-4 (§4.4): this preview has only the cached list, so a body field it
    # lacks is confirmed with the request's one live list read (only then,
    # and only with a `fieldNames` record: the token rule). Never remembered
    # for viewers (previews never write, F2).
    resolution, deleted = await confirm_deleted(
        airtable_service,
        resolution,
        url=url,
        settings=body_settings,
        field_names=bundle_field_names,
        marker_link=None,
    )
    if deleted.blocked:
        return _with_field_maps(
            _with_deleted(_blocked_chart(url, body.aggregation)(resolution, deleted), deleted),
            resolution,
        )
    rs = resolution.settings

    response = await airtable_service.preview_widget_chart(
        link=link,
        url=url,
        api_key=api_key,
        caller_email=user.email,
        group_field=rs.get("groupField"),
        aggregation=body.aggregation,
        sum_field=rs.get("sumField"),
        filters=rs.get("filters") or None,
        personalize_enabled=bool(body.personalizeEnabled),
        personalize_column=rs.get("personalizeColumn"),
        program_filter=(
            ProgramFilter(
                enabled=True,
                column=rs.get("programFilterColumn"),
                access=program_access,
            )
            if program_on
            else None
        ),
        max_groups=body.maxGroups,
        group_sort=body.groupSort,
        # The preview legitimately takes the UNSAVED dedupe settings from
        # the body — same as every other field here.
        count_field=rs.get("countField"),
        count_distinct=bool(body.countDistinct),
        count_ignore_empty=bool(body.countIgnoreEmpty),
        id_read=resolution.id_read,
    )
    # No `field_ids_enabled` here (FI-4, FI-3 review item 2): this preview
    # reads no schema, so it can't tell whether the token reads the field
    # list; the panel takes the flag from the editor preview.
    return _with_field_maps(_with_deleted(response, deleted), resolution)


@router.get(
    "/airtable/component/{link}/chart",
    response_model=AirtableWidgetChartResponse,
    summary="Grouped Count/Sum aggregation for a dashboard Airtable Chart widget",
    description="""
Returns one computed value PER GROUP (Count of matching records, or Sum of
one field) for a Chart widget, fetched server-side under the widget's stored
token — the group-by field, aggregation, and (for Sum) the summed field are
all read from the widget's OWN stored configuration, never from the request,
same "caller cannot widen what they're shown" contract as
`/airtable/component/{link}/rows`. When personalization is enabled, the
groups are computed over just the caller's own matching rows.

Computed over the SAME cached full row set the Table and Metric widgets'
endpoints use. A table too large to cache reports `available: false` rather
than an approximate value — there is no partial-fetch equivalent for an
aggregate. High-cardinality group-by fields are folded into a single
'Other' bucket past the widget's configured (or default) group limit.
""",
    responses={403: {"description": "Caller does not satisfy the widget's access control"}},
)
async def get_airtable_component_chart(
    link: str = Path(..., description="The component's stable `link`."),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    user = current.info

    # Same bundle+access/source-url/pat shape as get_airtable_component_metric
    # — see the comments there.
    bundle, granted, program_access = await asyncio.to_thread(
        _resolve_airtable_read, db, link, current
    )
    if bundle is None or not granted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Airtable component not found",
        )
    config = bundle.config

    source_url = (config.get("sourceUrl") or "").strip()
    if not source_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no source URL configured",
        )

    pat = bundle.pat
    if not pat:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no access token configured",
        )

    resolution = await _resolve_widget_read(airtable_service, bundle, source_url)

    async def _read(res: ReadResolution, _decision: DeletedFields):
        stored = res.settings
        return await airtable_service.fetch_widget_chart_cached(
            link=link,
            url=source_url,
            api_key=pat,
            caller_email=user.email,
            group_field=stored.get("groupField") or None,
            aggregation=stored.get("aggregation") or "count",
            sum_field=stored.get("sumField") or None,
            filters=stored.get("filters") or None,
            personalize_enabled=bool(stored.get("personalizeEnabled")),
            personalize_column=stored.get("personalizeColumn"),
            program_filter=ProgramFilter.from_config(stored, program_access),
            max_groups=stored.get("maxGroups"),
            group_sort=stored.get("groupSort") or "value_desc",
            id_read=res.id_read,
            # Stored data only, never the request — the Metric's own reader.
            **_metric_count_options(stored),
        )

    resolution, response = await _read_unless_deleted(
        airtable_service,
        link=link,
        bundle=bundle,
        source_url=source_url,
        resolution=resolution,
        read=_read,
        blocked=_blocked_chart(source_url),
    )
    _schedule_field_id_sync(background_tasks, link, bundle, source_url, resolution)
    return _with_field_maps(response, resolution)


@router.get(
    "/airtable/component/{link}/drilldown",
    response_model=AirtableWidgetDrilldownResponse,
    summary="Records behind a Metric widget's number or one Chart group (drill-down modal)",
    description="""
Returns the records behind a Metric widget's value, or behind one Chart
group (bar, slice or line point), for the widget's click-to-open modal.

Only available when the widget's stored `clickAction` is `modal` and a
`drilldownTitleField` is set. Which rows qualify, and which fields are
returned (the title field, `drilldownFields`, and the summed field for Sum),
come from the widget's OWN stored configuration — the caller picks only
which chart group, via `group` (a label exactly as `/chart` returned it) or
`other=true` for the folded 'Other' bucket. Personalization and access
control apply exactly as on `/metric` and `/chart`.
""",
    responses={403: {"description": "Caller does not satisfy the widget's access control"}},
)
async def get_airtable_component_drilldown(
    link: str = Path(..., description="The component's stable `link`."),
    group: str | None = Query(
        default=None,
        description="Chart only: the clicked group's label, as returned by /chart.",
    ),
    other: bool = Query(
        default=False,
        description="Chart only: drill into the folded 'Other' bucket instead of `group`.",
    ),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    user = current.info

    # Same bundle+access/source-url/pat shape as get_airtable_component_metric
    # — see the comments there.
    bundle, granted, program_access = await asyncio.to_thread(
        _resolve_airtable_read, db, link, current
    )
    if bundle is None or not granted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Airtable component not found",
        )

    widget_type = (bundle.widget_type or "").strip().lower()
    if widget_type not in ("airtable_metric", "chart"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Drill-down is only available for Metric and Chart widgets",
        )

    stored = bundle.data or {}
    title_field = str(stored.get("drilldownTitleField") or "").strip()
    # The gate is the widget's own stored setting: a viewer cannot pull rows
    # out of a widget whose editor never turned the modal on.
    if stored.get("clickAction") != "modal" or not title_field:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This widget does not have a drill-down modal enabled",
        )
    if widget_type == "chart" and not other and group is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide the chart group to drill into",
        )

    config = bundle.config
    source_url = (config.get("sourceUrl") or "").strip()
    if not source_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no source URL configured",
        )

    pat = bundle.pat
    if not pat:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no access token configured",
        )

    resolution = await _resolve_widget_read(airtable_service, bundle, source_url)

    async def _read(res: ReadResolution, decision: DeletedFields):
        stored = res.settings
        if decision.missing_title_field is not None:
            # FI-4 (§4.4): a deleted title field turns the click-through
            # off, exactly as when no title field is set (the gate above).
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This widget does not have a drill-down modal enabled",
            )
        title_field = str(stored.get("drilldownTitleField") or "").strip()
        raw_details = stored.get("drilldownFields")
        # FI-4: a deleted detail field is left out of the list (no empty
        # column, no field ID shown); the response reports it.
        detail_fields = [
            str(f).strip()
            for f in without_deleted(raw_details if isinstance(raw_details, list) else [], decision)
            if str(f or "").strip()
        ]
        # Both widget types: a Metric drops uncounted rows, a Chart also ranks
        # 'Other' with the same dedupe its /chart response used.
        count_options = _metric_count_options(stored)
        return await airtable_service.fetch_widget_drilldown_cached(
            widget_type=widget_type,
            link=link,
            url=source_url,
            api_key=pat,
            caller_email=user.email,
            title_field=title_field,
            detail_fields=detail_fields,
            aggregation=stored.get("aggregation") or "count",
            sum_field=stored.get("sumField") or None,
            filters=stored.get("filters") or None,
            personalize_enabled=bool(stored.get("personalizeEnabled")),
            personalize_column=stored.get("personalizeColumn"),
            program_filter=ProgramFilter.from_config(stored, program_access),
            count_field=count_options.get("count_field"),
            count_ignore_empty=bool(count_options.get("count_ignore_empty")),
            group_field=stored.get("groupField") or None,
            max_groups=stored.get("maxGroups"),
            group=group if widget_type == "chart" else None,
            other=other if widget_type == "chart" else False,
            count_distinct=bool(count_options.get("count_distinct")),
            id_read=res.id_read,
        )

    resolution, response = await _read_unless_deleted(
        airtable_service,
        link=link,
        bundle=bundle,
        source_url=source_url,
        resolution=resolution,
        read=_read,
        blocked=_blocked_drilldown(source_url),
    )
    _schedule_field_id_sync(background_tasks, link, bundle, source_url, resolution)
    return _with_field_maps(response, resolution)



def _require_airtable_index_sync_token(
    x_sync_token: str | None = Header(
        default=None,
        alias="X-Sync-Token",
    ),
) -> None:
    """Authenticate the Agent's server-to-server Airtable ingestion read."""

    expected = (get_settings().AGENT_SYNC_TOKEN or "").strip()

    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Airtable ingestion service authentication "
                "is not configured."
            ),
        )

    provided = (x_sync_token or "").strip()

    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid sync token.",
        )


_AIRTABLE_PERSONAL_CONTEXT_DOMAIN = b"renphil-airtable-personal-v1:"
_AIRTABLE_PERSONAL_IDENTITY_TTL_SECONDS = 60
_AIRTABLE_PERSONAL_IDENTITY_FUTURE_SKEW_SECONDS = 30
_AIRTABLE_PERSONAL_CONTEXT_MAX_BYTES = 4096


def _invalid_airtable_personal_identity() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid Agent identity context",
    )


def _verify_airtable_personal_identity(
    encoded_context: str | None,
    signature: str | None,
) -> dict[str, Any]:
    """Verify a short-lived HMAC-bound identity produced by the trusted Agent."""

    secret = (get_settings().AGENT_SYNC_TOKEN or "").strip()
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agent sync authentication is not configured",
        )

    encoded = (encoded_context or "").strip()
    supplied_signature = (signature or "").strip()
    if (
        not encoded
        or not supplied_signature
        or len(encoded.encode("utf-8")) > _AIRTABLE_PERSONAL_CONTEXT_MAX_BYTES
    ):
        raise _invalid_airtable_personal_identity()

    try:
        encoded_bytes = encoded.encode("ascii")
    except UnicodeEncodeError as exc:
        raise _invalid_airtable_personal_identity() from exc

    expected = hmac.new(
        secret.encode("utf-8"),
        _AIRTABLE_PERSONAL_CONTEXT_DOMAIN + encoded_bytes,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(supplied_signature.encode("utf-8"), expected.encode("ascii")):
        raise _invalid_airtable_personal_identity()

    try:
        padding = "=" * (-len(encoded) % 4)
        raw = base64.b64decode(
            (encoded + padding).encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _invalid_airtable_personal_identity() from exc

    if not isinstance(payload, dict):
        raise _invalid_airtable_personal_identity()

    version = payload.get("v")
    issued_at = payload.get("iat")
    email = payload.get("email")
    raw_roles = payload.get("roles")

    if type(version) is not int or version != 1:
        raise _invalid_airtable_personal_identity()
    if type(issued_at) is not int:
        raise _invalid_airtable_personal_identity()
    if not isinstance(email, str) or not email.strip():
        raise _invalid_airtable_personal_identity()
    if not isinstance(raw_roles, list) or any(
        not isinstance(role, str) for role in raw_roles
    ):
        raise _invalid_airtable_personal_identity()

    now = int(time.time())
    if issued_at > now + _AIRTABLE_PERSONAL_IDENTITY_FUTURE_SKEW_SECONDS:
        raise _invalid_airtable_personal_identity()
    if now - issued_at > _AIRTABLE_PERSONAL_IDENTITY_TTL_SECONDS:
        raise _invalid_airtable_personal_identity()

    normalized_roles: list[str] = []
    seen_roles: set[str] = set()
    for role in raw_roles:
        cleaned = role.strip()
        if not cleaned or cleaned in seen_roles:
            continue
        seen_roles.add(cleaned)
        normalized_roles.append(cleaned)

    return {
        "email": email.strip().lower(),
        "roles": normalized_roles,
    }


def _require_airtable_personal_identity(
    x_sync_token: str | None = Header(
        default=None,
        alias="X-Sync-Token",
    ),
    x_agent_context: str | None = Header(
        default=None,
        alias="X-RenPhil-Agent-Context",
    ),
    x_agent_signature: str | None = Header(
        default=None,
        alias="X-RenPhil-Agent-Signature",
    ),
) -> dict[str, Any]:
    """Authenticate the Agent service and bind the authenticated end-user identity."""

    _require_airtable_index_sync_token(x_sync_token)
    return _verify_airtable_personal_identity(
        x_agent_context,
        x_agent_signature,
    )


def _agent_acl_authorization_fingerprint(
    *,
    email: str,
    is_admin: bool,
    granted_node_keys: list[str],
) -> str:
    """Stable, non-secret cache partition for one live ACL decision."""

    canonical = json.dumps(
        {
            "email": email,
            "is_admin": is_admin,
            "granted_node_keys": granted_node_keys,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resolve_agent_granted_nodes(
    db: Session,
    identity: dict[str, Any],
) -> dict[str, Any]:
    """Resolve the Agent's signed end-user identity through the Hub ACL fold.

    The Agent authenticates with the shared sync token and a short-lived,
    HMAC-bound user envelope. The database-backed Hub access graph remains the
    authority for the resulting admin bypass or granted resource nodes.
    """

    email = str(identity["email"]).strip().lower()
    roles = list(identity.get("roles") or [])
    try:
        hub_user = _ensure_hub_user(db, email=email, name=email)
        removed = False
    except HubUserRemoved:
        # Soft-deleted, any domain (plan_admin_soft_delete_user §3.3).
        hub_user, removed = None, True
    if removed or (hub_user is None and not is_org_domain_email(email)):
        # No `users` row for an external email: never inserted from here
        # (dependencies._ensure_hub_user, plan_admin_delete_user §4).
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent identity has not signed in to the Hub yet.",
        )
    if hub_user is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to resolve the Agent user identity.",
        )

    current = CurrentHubUser(
        info=UserInfo(email=email, name=hub_user.name or email, roles=roles),
        hub_user_id=hub_user.id,
        email=email,
    )
    closures = RbacClosures(db)
    is_admin = is_hub_admin(db, current, closures=closures)

    if is_admin:
        granted_node_keys: list[str] = []
    else:
        access = resolve_viewer_access(
            db,
            current.hub_user_id,
            is_admin=False,
            closures=closures,
        )
        granted_node_keys = sorted(
            f"{node_kind}:{node_id}"
            for node_kind, node_id in (access.visibility.granted_view if access.visibility else set())
        )

    return {
        "email": email,
        "is_admin": is_admin,
        "granted_node_keys": granted_node_keys,
        "authorization_fingerprint": _agent_acl_authorization_fingerprint(
            email=email,
            is_admin=is_admin,
            granted_node_keys=granted_node_keys,
        ),
    }


@router.get(
    "/agent/access/granted-nodes",
    include_in_schema=False,
)
def get_agent_granted_nodes(
    identity: dict[str, Any] = Depends(_require_airtable_personal_identity),
    db: Session = Depends(get_db_v2),
) -> dict[str, Any]:
    """Return only the live Hub ACL inputs required by Agent retrieval."""

    return _resolve_agent_granted_nodes(db, identity)




@router.get(
    "/airtable/component/{link}/index-snapshot",
    response_model=AirtableWidgetIndexSnapshotResponse,
    include_in_schema=False,
)
async def get_airtable_component_index_snapshot(
    link: str = Path(
        ...,
        description="The component's stable link.",
    ),
    _service_auth: None = Depends(
        _require_airtable_index_sync_token
    ),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(
        get_airtable_service
    ),
):
    """Return only viewer-independent Airtable data safe for shared indexing."""

    bundle = await asyncio.to_thread(
        get_airtable_component_bundle,
        db,
        link,
    )

    if bundle is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Airtable component not found",
        )

    config = bundle.config or {}
    stored = bundle.data or {}

    widget_type = str(
        bundle.widget_type or ""
    ).strip().lower()

    # FI-3 (§4.5 "Agent"): the snapshot reports CURRENT NAMES, never the
    # saved IDs, so a conversion (or a rename) changes nothing the Agent
    # indexes except the new label; the walk itself reads by ID.
    resolution: ReadResolution | None = None
    deleted: DeletedFields = NOTHING_DELETED
    source_for_resolve = str(config.get("sourceUrl") or "").strip()
    if widget_type in {"airtable", "airtable_metric", "chart"} and source_for_resolve:
        resolution = await _resolve_widget_read(
            airtable_service, bundle, source_for_resolve, check_sync=False
        )
        # FI-4 (§4.4): the deleted-field decision comes BEFORE anything is
        # labelled, because it may resolve the read again with a fresh list
        # (FI-4 review): `selected_columns`, the walk's label-to-ID map and
        # the row keys below must all come from that one final resolution,
        # or a column renamed since the cached list was read would be sent
        # into the walk by its old name. Only for the branch that walks
        # shared rows (a Table or Chart, neither filter on, a token): the
        # Metric and viewer-specific snapshots carry no rows and get no
        # schema read from here.
        if (
            widget_type != "airtable_metric"
            and not bool(config.get("personalizeEnabled"))
            and not bool(config.get("programFilterEnabled"))
            and str(bundle.pat or "").strip()
        ):
            resolution, deleted = await _confirm_widget_deleted(
                airtable_service, link, bundle, source_for_resolve, resolution, check_sync=False
            )
        if resolution.id_read is not None:
            labelled = field_ids.labelled_settings(
                resolution.settings, resolution.id_read.labels
            )
            stored = {**stored, **{k: labelled.get(k) for k in labelled if k in stored}}
            config = {
                **config,
                "personalizeColumn": labelled.get("personalizeColumn"),
                "programFilterColumn": labelled.get("programFilterColumn"),
            }

    if widget_type not in {
        "airtable",
        "airtable_metric",
        "chart",
    }:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This Airtable widget type is not supported "
                "by component ingestion."
            ),
        )

    source_url = str(
        config.get("sourceUrl") or ""
    ).strip()

    if not source_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This Airtable widget has no source URL "
                "configured"
            ),
        )

    try:
        base_id, table_id, view_id = (
            AirtableService._parse_airtable_share_url(
                source_url
            )
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This Airtable widget has an invalid "
                "source URL configured"
            ),
        ) from exc

    selected_columns: list[str] = []

    raw_selected = stored.get("selectedColumns")

    if isinstance(raw_selected, list):
        for value in raw_selected:
            name = str(value or "")
            if name.strip() and name not in selected_columns:
                selected_columns.append(name)

    # Chart-only extras, reported on EVERY chart snapshot branch below: the
    # stored Count-dedupe settings (as stored, even for Sum — same as the
    # Metric's), so the Agent knows each bar is deduped.
    chart_extras: dict[str, Any] = {}

    if widget_type == "chart":
        chart_extras = _metric_count_options(stored)
        group_name = str(stored.get("groupField") or "").strip()
        chart_fields = [group_name]
        chart_aggregation = str(stored.get("aggregation") or "").strip().lower()
        if chart_aggregation == "sum":
            chart_fields.append(
                str(stored.get("sumField") or "").strip()
            )
        elif chart_extras["count_field"] and chart_extras["count_field"] != group_name:
            # Count with a dedupe field: the Agent counts the indexed rows
            # itself, so it needs the dedupe field's values too.
            chart_fields.append(chart_extras["count_field"])
        for name in chart_fields:
            if name and name not in selected_columns:
                selected_columns.append(name)

    raw_filters = stored.get("filters")

    # `filters` is a legacy flat list OR a root group object (advanced
    # filters). Both must reach the walk below: collapsing a group to `[]`
    # would index the widget's UNFILTERED rows. A list keeps its old
    # dict-items-only cleanup so a stray non-dict can't fail the response
    # model; a group passes through as-is (the compiler cleans it).
    filters: WidgetFilters
    if isinstance(raw_filters, list):
        filters = [
            dict(item)
            for item in raw_filters
            if isinstance(item, dict)
        ]
    elif isinstance(raw_filters, dict):
        filters = dict(raw_filters)
    else:
        filters = []

    personalize_enabled = bool(
        config.get("personalizeEnabled")
    )

    personalize_column = (
        str(config.get("personalizeColumn") or "").strip()
        or None
    )

    # The program filter makes rows viewer-specific exactly like the email
    # filter (plan_airtable_program_filter_2026-11-25.md §4.7): with EITHER
    # on, no row may enter the shared index, which every Agent user can
    # read. Reported to the Agent as `personalize_enabled=True` with the
    # same `personalized_live_only` reason, so the Agent needs no change.
    # The flag alone decides, field or not (on with no field serves nobody).
    program_filter_enabled = bool(config.get("programFilterEnabled"))
    viewer_specific = personalize_enabled or program_filter_enabled

    pat_available = bool(
        str(bundle.pat or "").strip()
    )

    common = {
        "widget_type": widget_type,
        "base_id": base_id,
        "table_id": table_id,
        "view_id": view_id,
        "selected_columns": selected_columns,
        "filters": filters,
        "personalize_enabled": viewer_specific,
        "personalize_column": personalize_column,
        # Empty for every non-chart widget (the Metric passes its own).
        **chart_extras,
    }

    # Metric values are mutable structured facts. They remain a live-query
    # concern and are never copied into the shared semantic index.
    if widget_type == "airtable_metric":
        return AirtableWidgetIndexSnapshotResponse(
            **common,
            fields=[],
            rows=[],
            row_data_included=False,
            available=pat_available,
            reason="metric_live_only",
            aggregation=(
                str(
                    stored.get("aggregation")
                    or "count"
                ).strip()
                or "count"
            ),
            sum_field=(
                str(
                    stored.get("sumField")
                    or ""
                ).strip()
                or None
            ),
            metric_description=(
                str(
                    stored.get("description")
                    or ""
                ).strip()
                or None
            ),
            metric_note=(
                str(
                    stored.get("note")
                    or ""
                ).strip()
                or None
            ),
            metric_url=(
                str(
                    stored.get("url")
                    or ""
                ).strip()
                or None
            ),
            metric_title=(
                str(
                    stored.get("title")
                    or ""
                ).strip()
                or None
            ),
            # Same reader as both live metric callers, so the Agent's
            # description of the number matches how it was computed.
            **_metric_count_options(stored),
        )

    # Personalized (email or program filtered) row data is viewer-specific.
    # The index gets only the component's shared configuration/schema
    # context; no caller identity is supplied and no row fetch is performed.
    # Always `available=True`, token or not: this answer needs no Airtable
    # read, and it is complete ("no shareable rows"). `available=False` tells
    # the Agent to KEEP its previous rows, which may be the unfiltered rows
    # indexed before the filter was turned on (filter on, token cleared
    # before the Agent re-indexed). PF-6 handoff, open item 1.
    if viewer_specific:
        return AirtableWidgetIndexSnapshotResponse(
            **common,
            fields=selected_columns,
            rows=[],
            row_data_included=False,
            available=True,
            reason="personalized_live_only",
        )

    # A missing PAT means row material cannot be refreshed. Report that
    # explicitly; the Agent will treat it as unavailable rather than
    # replacing previously-good indexed rows with an empty snapshot.
    if not pat_available:
        return AirtableWidgetIndexSnapshotResponse(
            **common,
            fields=selected_columns,
            rows=[],
            row_data_included=False,
            available=False,
            reason="source_credentials_unavailable",
        )

    # FI-4 (§4.4): a widget using a deleted field indexes no rows. Answered
    # `available=True` with no rows, like `personalized_live_only`:
    # `available=False` would make the Agent KEEP the rows it indexed before
    # the deletion (PF-6 handoff, open item 1).
    def _deleted_snapshot(decision: DeletedFields) -> AirtableWidgetIndexSnapshotResponse:
        return AirtableWidgetIndexSnapshotResponse(
            **common,
            fields=[c for c in selected_columns if c not in decision.missing_fields],
            rows=[],
            row_data_included=False,
            available=True,
            reason=str(decision.blocked_reason),
        )

    # Decided above, before the labels were built.
    if deleted.blocked:
        return _deleted_snapshot(deleted)

    # Shared indexing must not depend on the optional viewer cache.
    # Perform a bounded filters-only full walk; partial/oversized results are
    # reported unavailable so the Agent preserves the previous valid vectors.
    # The walk reads by ID (resolved settings), its rows relabelled with
    # current names; `selected_columns` above are those names.
    walk_columns: list[str] | None = selected_columns or None
    walk_filters: Any = filters or None
    if resolution is not None and resolution.id_read is not None:
        rs = resolution.settings
        ids_by_label = {
            label: fid for fid, label in resolution.id_read.labels.items()
        }
        walk_columns = [ids_by_label.get(name, name) for name in selected_columns] or None
        walk_filters = rs.get("filters") or None
    try:
        full = await airtable_service.fetch_widget_index_rows(
            url=source_url,
            api_key=bundle.pat,
            selected_columns=walk_columns,
            filters=walk_filters,
            id_read=resolution.id_read if resolution is not None else None,
        )
    except Exception:
        late = (
            await _deleted_after_rejection(airtable_service, link, bundle, source_url, resolution)
            if resolution is not None
            else None
        )
        if late is None:
            raise
        return _deleted_snapshot(late)
    if resolution is not None:
        late = await _deleted_after_rejection(
            airtable_service, link, bundle, source_url, resolution
        )
        if late is not None:
            return _deleted_snapshot(late)

    available = bool(full.available)

    return AirtableWidgetIndexSnapshotResponse(
        **common,
        fields=list(full.fields or []),
        rows=list(full.rows or []) if available else [],
        row_data_included=available,
        available=available,
        reason=(
            "shared_rows"
            if available
            else "shared_rows_unavailable"
        ),
    )


_AIRTABLE_PERSONAL_MAX_COMPONENTS = 50
_AIRTABLE_PERSONAL_MAX_PAGES = 4
_AIRTABLE_PERSONAL_MAX_ROWS_PER_COMPONENT = 100


def _airtable_personal_viewer(db: Session, email: str):
    """Resolve the caller once per request: (hub_user, closures, is_admin).

    ``None`` when the email has no hub_users row (no grants: fail closed).
    The personal-context loop checks up to ~50 widget links; resolving the
    user, the admin decision and the RBAC closures once (instead of once per
    link) keeps the request to a few queries per link. Still read from
    Postgres on every request, so a revocation applies at once.
    """
    hub_user = user_db_service.find_user_by_email(db, email)
    if hub_user is None:
        return None
    closures = _LazyRbacClosures(db)
    current = CurrentHubUser(
        info=UserInfo(email=email, name="", picture=None, roles=[]),
        hub_user_id=hub_user.id,
        email=email,
    )
    return hub_user, closures, bool(is_hub_admin(db, current, closures=closures))


def _airtable_component_visible_to(
    db: Session,
    link: str,
    email: str,
    *,
    viewer=None,
    bundle=None,
) -> ComponentV2 | None:
    """Return the component for `link` only when `email` can view it.

    Rebuilt during the 2026-09-15 sandbox merge: the access_control_service
    engine this originally called (`can_view` over an `effective_ac` blob)
    was torn out on this branch for the granted_single_node/effective_pairs
    design — mirrors `_resolve_airtable_bundle_and_access`'s own
    is_hub_admin-or-granted_single_node shape, the same primitive this
    file's other six routes already use. `email` here is an arbitrary
    verified Agent identity (see get_airtable_personal_context's own
    docstring), not necessarily the caller's own JWT, so this resolves
    hub_user_id itself rather than taking a CurrentHubUser — an identity
    with no hub_users row (never logged in) has no grants either way and
    fails closed to None, exactly like an unknown link does.

    Both checks read Postgres on every call, so a revocation applies at once.
    Role names are not an input: `is_hub_admin` ignores them, and the Airtable
    lookup that used to supply them is gone
    (plan_login_airtable_removal_2026-10-31.md).
    """
    bundle = bundle if bundle is not None else get_airtable_component_bundle(db, link)
    if bundle is None:
        return None

    viewer = viewer if viewer is not None else _airtable_personal_viewer(db, email)
    if viewer is None:
        return None
    hub_user, closures, is_admin = viewer
    granted = is_admin or granted_single_node(
        db,
        hub_user.id,
        ("component", bundle.component_id),
        is_admin=False,
        closures=closures,
    )
    if not granted:
        return None

    return db.query(ComponentV2).filter(ComponentV2.id == bundle.component_id).first()


def _agent_program_access(db: Session, email: str) -> ProgramAccess:
    """The verified Agent user's `ProgramAccess` (plan_airtable_program_filter_
    2026-11-25.md §4.7). Sync, run via `asyncio.to_thread`. An email with no
    `hub_users` row holds no programs (`_airtable_component_visible_to`
    already refuses such a caller, so this is only a fail-closed default)."""
    hub_user = user_db_service.find_user_by_email(db, email)
    if hub_user is None:
        return ProgramAccess()
    return program_access_for_user(db, hub_user.id)


def _airtable_personal_source_shell(
    *,
    component: Any,
    link: str,
    widget_type: str,
) -> dict[str, Any]:
    return {
        "component_link": link,
        "widget_type": widget_type,
        "title": str(getattr(component, "title", "") or "").strip() or None,
        "description": (
            str(getattr(component, "description", "") or "").strip() or None
        ),
    }


@router.get(
    "/airtable/personal-context",
    include_in_schema=False,
)
async def get_airtable_personal_context(
    identity: dict[str, Any] = Depends(_require_airtable_personal_identity),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    """Return live, ACL-scoped personalized Airtable evidence for this caller.

    Identity is infrastructure-controlled: there is no user email, role, formula,
    base, table, or personalization column request argument. The endpoint only
    discovers saved personalized widgets the caller can actually view, applies
    each widget's saved filters and saved personalization column, and uses the
    verified Agent identity as the row-level email.

    A widget counts as personalized when its email filter OR its program
    filter is on (plan_airtable_program_filter_2026-11-25.md §4.7). The
    program filter uses the verified Agent user's own programs
    (`program_access_for_user`, computed at most once per request and only
    when a visible widget has the filter on). A widget with only the
    program filter gets no email filter. Chart widgets stay out, as before.
    """

    email = str(identity.get("email") or "").strip().lower()

    links = await asyncio.to_thread(list_airtable_component_links, db)
    total_links = len(links)
    links = links[:_AIRTABLE_PERSONAL_MAX_COMPONENTS]

    sources: list[dict[str, Any]] = []
    overall_complete = total_links <= _AIRTABLE_PERSONAL_MAX_COMPONENTS

    # The Agent user's programs, read once, lazily (A5: never cached across
    # requests).
    agent_program_access: ProgramAccess | None = None
    agent_program_access_loaded = False
    viewer = await asyncio.to_thread(_airtable_personal_viewer, db, email)
    if viewer is None:
        links = []  # unknown or never-signed-in identity: no grants, nothing to read

    for link in links:
        bundle = await asyncio.to_thread(
            get_airtable_component_bundle,
            db,
            link,
        )
        if bundle is None:
            continue
        component = await asyncio.to_thread(
            partial(_airtable_component_visible_to, viewer=viewer, bundle=bundle),
            db,
            link,
            email,
        )
        if component is None:
            continue

        widget_type = str(getattr(component, "type", "") or "").strip()
        if widget_type not in {"airtable", "airtable_metric"}:
            continue

        config = bundle.config or {}
        personalize_enabled = bool(config.get("personalizeEnabled"))
        personalize_column = str(config.get("personalizeColumn") or "").strip()
        program_filter_enabled = bool(config.get("programFilterEnabled"))
        resolution: ReadResolution | None = None

        # Email filter usable, or program filter on. An email filter that is
        # on with no column is still passed through below when the program
        # filter brings the widget in, so it blocks here exactly as it does
        # on the dashboard instead of being ignored.
        if not (personalize_enabled and personalize_column) and not program_filter_enabled:
            continue

        program_filter: ProgramFilter | None = None
        if program_filter_enabled:
            if not agent_program_access_loaded:
                agent_program_access = await asyncio.to_thread(
                    _agent_program_access, db, email
                )
                agent_program_access_loaded = True
            program_filter = ProgramFilter.from_config(config, agent_program_access)

        shell = _airtable_personal_source_shell(
            component=component,
            link=link,
            widget_type=widget_type,
        )

        source_url = str(config.get("sourceUrl") or "").strip()
        pat = bundle.pat
        if not source_url or not pat:
            sources.append(
                {
                    **shell,
                    "available": False,
                    "complete": False,
                    "reason": "source_unavailable",
                }
            )
            overall_complete = False
            continue

        stored = bundle.data or {}

        def _deleted_source(decision: DeletedFields) -> dict[str, Any]:
            # FI-4 (§4.4): a widget using a deleted field returns no rows and
            # no value, for the Agent as on the dashboard.
            return {
                **shell,
                "fields": [],
                "rows": [],
                "row_count": 0,
                "available": False,
                "complete": False,
                "reason": decision.blocked_reason,
            }

        try:
            # FI-3: the same resolve step as the dashboard, so the Agent reads
            # by ID and sees current names.
            resolution = await _resolve_widget_read(
                airtable_service, bundle, source_url, check_sync=False
            )
            resolution, deleted = await _confirm_widget_deleted(
                airtable_service, link, bundle, source_url, resolution, check_sync=False
            )
            if deleted.blocked:
                sources.append(_deleted_source(deleted))
                overall_complete = False
                continue
            if resolution.id_read is not None:
                stored = resolution.settings
                personalize_column = str(stored.get("personalizeColumn") or "").strip()
                if program_filter is not None:
                    program_filter = ProgramFilter.from_config(stored, agent_program_access)
            id_read = resolution.id_read
            if widget_type == "airtable_metric":
                metric = await airtable_service.fetch_widget_metric_cached(
                    link=link,
                    url=source_url,
                    api_key=pat,
                    caller_email=email,
                    aggregation=stored.get("aggregation") or "count",
                    sum_field=stored.get("sumField") or None,
                    filters=stored.get("filters") or None,
                    personalize_enabled=personalize_enabled,
                    personalize_column=personalize_column or None,
                    program_filter=program_filter,
                    id_read=id_read,
                    **_metric_count_options(stored),
                )
                late = await _deleted_after_rejection(
                    airtable_service, link, bundle, source_url, resolution
                )
                if late is not None:
                    sources.append(_deleted_source(late))
                    overall_complete = False
                    continue

                blocked = bool(getattr(metric, "personalize_blocked", False))
                available = bool(getattr(metric, "available", False)) and not blocked

                source = {
                    **shell,
                    "aggregation": getattr(metric, "aggregation", None)
                    or stored.get("aggregation")
                    or "count",
                    "available": available,
                    "complete": available,
                }

                if available:
                    source["value"] = getattr(metric, "value", None)
                else:
                    source["reason"] = (
                        "personalization_blocked"
                        if blocked
                        else "metric_unavailable"
                    )
                    overall_complete = False

                sources.append(source)
                continue

            rows: list[dict[str, Any]] = []
            fields: list[str] = []
            seen_fields: set[str] = set()
            cursor: str | None = None
            seen_cursors: set[str] = set()
            blocked = False
            component_complete = True

            for _ in range(_AIRTABLE_PERSONAL_MAX_PAGES):
                page = await airtable_service.fetch_widget_rows_cached(
                    link=link,
                    url=source_url,
                    api_key=pat,
                    caller_email=email,
                    selected_columns=stored.get("selectedColumns") or None,
                    filters=stored.get("filters") or None,
                    personalize_enabled=personalize_enabled,
                    personalize_column=personalize_column or None,
                    program_filter=program_filter,
                    cursor=cursor,
                    id_read=id_read,
                )

                if bool(getattr(page, "personalize_blocked", False)):
                    blocked = True
                    rows = []
                    fields = []
                    component_complete = False
                    break

                for field in list(getattr(page, "fields", None) or []):
                    field_name = str(field)
                    if field_name and field_name not in seen_fields:
                        seen_fields.add(field_name)
                        fields.append(field_name)

                for row in list(getattr(page, "rows", None) or []):
                    if not isinstance(row, dict):
                        continue
                    rows.append(
                        {
                            key: value
                            for key, value in row.items()
                            if key != "id"
                        }
                    )
                    if len(rows) >= _AIRTABLE_PERSONAL_MAX_ROWS_PER_COMPONENT:
                        component_complete = False
                        break

                if len(rows) >= _AIRTABLE_PERSONAL_MAX_ROWS_PER_COMPONENT:
                    break

                next_cursor_raw = getattr(page, "next_cursor", None)
                next_cursor = str(next_cursor_raw or "").strip() or None
                if next_cursor is None:
                    cursor = None
                    break
                if next_cursor in seen_cursors:
                    component_complete = False
                    cursor = next_cursor
                    break

                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                if cursor is not None:
                    component_complete = False

            late = await _deleted_after_rejection(
                airtable_service, link, bundle, source_url, resolution
            )
            if late is not None:
                sources.append(_deleted_source(late))
                overall_complete = False
                continue

            if blocked:
                sources.append(
                    {
                        **shell,
                        "fields": [],
                        "rows": [],
                        "row_count": 0,
                        "available": False,
                        "complete": False,
                        "reason": "personalization_blocked",
                    }
                )
                overall_complete = False
                continue

            if cursor is not None:
                component_complete = False

            sources.append(
                {
                    **shell,
                    "fields": fields,
                    "rows": rows,
                    "row_count": len(rows),
                    "available": True,
                    "complete": component_complete,
                }
            )
            if not component_complete:
                overall_complete = False

        except Exception as exc:
            late = None
            if resolution is not None:
                try:
                    late = await _deleted_after_rejection(
                        airtable_service, link, bundle, source_url, resolution
                    )
                except Exception:
                    late = None
            if late is not None:
                sources.append(_deleted_source(late))
                overall_complete = False
                continue
            logger.warning(
                "Airtable personal-context read failed link=%s error_type=%s",
                link,
                type(exc).__name__,
            )
            sources.append(
                {
                    **shell,
                    "available": False,
                    "complete": False,
                    "reason": "source_error",
                }
            )
            overall_complete = False

    return {
        "sources": sources,
        "source_count": len(sources),
        "complete": overall_complete,
    }




@router.get(
    "/airtable/component/{link}/rows/full",
    response_model=AirtableWidgetFullRowsResponse,
    summary="Whole-table rows for a dashboard Airtable Table widget's viewer toolbar",
    description="""
Returns the widget's ENTIRE cached row set in one response, for the viewer
Filter/Sort/Group/Search toolbar to run client-side over. Reads the same
Upstash-cached table `/rows` warms — no second Airtable walk.

Gated on the widget's own display settings: open when `viewerControlsEnabled`
is on (admin opt-in, off by default) OR the widget has a valid default
grouping (`defaultGroup`, on a displayed column, compared after the saved
settings are resolved, so a column saved as a field ID and a group saved as
its name are the same field), since grouping needs the
whole table for group counts, collapse and the group-aware pager (see
advanced-filters plan §11.3). A default SORT alone doesn't open it: sorting
is served paginated by `/rows`. When the gate is closed, `available: false`
is returned rather than 403/404, so a stale client degrades to the paginated
`/rows` view instead of erroring. This server decides: the browser asks
whenever its stored group is well-formed and falls back to `/rows` on
`available: false`.

Rows come back UNSORTED: the client orders and groups the whole table
itself, starting from the stored defaults.

**This gate is a product control, not a security boundary.**
`viewerControlsEnabled` and `defaultGroup` ride the ordinary canvas save,
which requires login but no per-widget authorization, so a determined caller
could flip either. That
is acceptable only because the gate does not widen what anyone may see:
access control, the fail-closed personalize gate, and the `selectedColumns`
projection all run below it, unchanged, and every row this endpoint can
return is a row the same caller could already reach by paging `/rows`. It
bounds per-request amplification (one response instead of N) and honours the
admin's display choice; it is not what keeps data safe.

`available: false` also covers: the cache is disabled, the table was never
cacheable at all (too large — see `/rows`'s own oversized handling), or the
personalize-filtered result exceeds `AIRTABLE_WIDGET_FULL_VIEW_MAX_ROWS`.
Every case falls back to the paginated `/rows` view rather than erroring.
""",
    responses={403: {"description": "Caller does not satisfy the widget's access control"}},
)
async def get_airtable_component_rows_full(
    link: str = Path(..., description="The component's stable `link`."),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    user = current.info

    # Same bundle+access/source-url/pat shape as get_airtable_component_rows
    # and get_airtable_component_metric — see the comments there.
    bundle, granted, program_access = await asyncio.to_thread(
        _resolve_airtable_read, db, link, current
    )
    if bundle is None or not granted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Airtable component not found",
        )
    config = bundle.config

    source_url = (config.get("sourceUrl") or "").strip()
    if not source_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no source URL configured",
        )

    pat = bundle.pat
    if not pat:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Airtable widget has no access token configured",
        )

    stored = bundle.data or {}

    # The gate's group check runs on the RESOLVED settings, where the
    # columns and the group are in one format (IDs where the list or the
    # record knows them). On the stored ones, columns saved as IDs and a
    # group saved as a name (or the reverse) never matched, and a valid
    # grouping lost its headers (gap-fix plan G3.5). The resolve is
    # cache-first, so a refused request makes no Airtable call in the
    # normal case. `_read_unless_deleted` below may re-resolve after a fresh
    # list read; the gate keeps this first answer.
    resolution = await _resolve_widget_read(airtable_service, bundle, source_url)

    # Product-control gate (see docstring above), enforced HERE rather than
    # in the service — everything below this point is exactly as safe to
    # call as fetch_widget_rows_cached is, toggle or no toggle. The server
    # decides; the browser only asks (`defaultGroupOpensFullRows`).
    if not (
        bool(stored.get("viewerControlsEnabled"))
        or ao.default_group_is_valid(resolution.settings)
    ):
        settings = get_settings()
        base_id, table_id, view_id = AirtableService._parse_airtable_share_url(source_url)
        return AirtableWidgetFullRowsResponse(
            base_id=base_id,
            table_id=table_id,
            view_id=view_id,
            fields=[],
            field_types={},
            rows=[],
            personalize_blocked=False,
            available=False,
            page_size=settings.AIRTABLE_WIDGET_FULL_VIEW_PAGE_SIZE,
        )

    async def _read(res: ReadResolution, _decision: DeletedFields):
        rs = res.settings
        return await airtable_service.fetch_widget_full_rows_cached(
            link=link,
            url=source_url,
            api_key=pat,
            caller_email=user.email,
            selected_columns=rs.get("selectedColumns") or None,
            filters=rs.get("filters") or None,
            personalize_enabled=bool(rs.get("personalizeEnabled")),
            personalize_column=rs.get("personalizeColumn"),
            program_filter=ProgramFilter.from_config(rs, program_access),
            id_read=res.id_read,
        )

    resolution, response = await _read_unless_deleted(
        airtable_service,
        link=link,
        bundle=bundle,
        source_url=source_url,
        resolution=resolution,
        read=_read,
        blocked=_blocked_full_rows(source_url),
    )
    _schedule_field_id_sync(background_tasks, link, bundle, source_url, resolution)
    return _with_field_maps(response, resolution)


def _check_cache_refresh_token(x_sync_token: str | None) -> None:
    """Shared-secret auth for the cache-refresh endpoint — same shape as
    `knowledge._agent_config`'s `AGENT_SYNC_TOKEN` / `X-Sync-Token` (that
    endpoint sends it outbound to the Agent API; here it's the inbound
    check on the receiving end). Unset ⇒ 503, matching that precedent.
    """
    expected = (get_settings().CACHE_REFRESH_TOKEN or "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Airtable cache refresh is not configured.",
        )
    # Encode to bytes before comparing: hmac.compare_digest raises TypeError
    # (uncaught -> 500) on a `str` argument containing non-ASCII characters,
    # and an attacker-controlled header can contain anything. Encoding a
    # `str` to UTF-8 never raises, so a malformed token now falls through to
    # the intended 401 instead of a 500.
    if not x_sync_token or not hmac.compare_digest(
        x_sync_token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing sync token.",
        )


# Summary counters, in response order. `oversized` is deliberately its own
# bucket: a table too large to cache is EXPECTED behavior (it is served live),
# not a failure, and the cron treats a non-zero `failed` as a warning signal —
# so counting it as failed would alarm on a correctly-working widget
_REFRESH_COUNTERS = ("refreshed", "skipped", "oversized", "failed")

# `warm_widget_cache`'s outcome -> the counter it belongs to. Defined ONCE so
# the sweep and the per-widget path cannot drift apart. Anything not listed
# here counts as a failure, which is the safe direction for an unrecognised
# outcome.
_REFRESH_OUTCOME_COUNTER = {
    "refreshed": "refreshed",
    "oversized": "oversized",
    # A walk that raised (e.g. an Airtable 429/5xx outlasting the transport
    # retry) is a real failure, same bucket an unrecognised outcome already
    # falls into below — but named explicitly so it isn't logged as one.
    "walk_failed": "failed",
    # Expected skips: the entry was already fresh, another run or reader
    # holds the single-flight lock (per-fingerprint OR the base-level lock,
    # finding #6), no cache is configured at all (§4.4), or a fresh
    # negative marker from a prior oversized/walk_failed confirmation
    # short-circuited this run entirely (2026-08-10 handoff finding "C").
    "fresh": "skipped",
    "locked": "skipped",
    "disabled": "skipped",
    "damped": "skipped",
}


def _field_id_hook_on() -> bool:
    """The field-ID hook runs (FI-5): the setting on and a cache configured
    (with the cache off nothing could be read or compared, as for the
    background read). Off: `_refresh_one` behaves exactly as before FI-5."""
    # `getattr` with the default: a hand-built settings stand-in (older
    # tests) may lack the attribute.
    on = getattr(get_settings(), "AIRTABLE_FIELD_ID_SYNC_ON_REFRESH", True)
    return bool(on) and get_cache_service().enabled


# GF-2 G2.5: after the age check's read was REFUSED for a widget with a
# record (or its table was not in the base), that token is not tried on that
# table again for this long: no age-check read, no used-tables query, and
# (the same per-token schema marker) no live read from the resolve step or a
# viewer with that token. Another token on the table is not stopped; a new
# token on the widget reads at once (the token's fingerprint is in the key).
# A transient failure keeps the 60 s marker. Separate from the per-component
# `_field_id_sync_refused_key` below, which is for widgets WITHOUT a record.
_FIELD_LIST_HOLD_SECONDS = 3600


def _rollback_quietly(db: Session) -> None:
    """Roll the request's session back after a caught database error, so the
    next widget of a sweep doesn't run in an aborted transaction (G2.6)."""
    try:
        db.rollback()
    except Exception as exc:
        logger.warning("Airtable cache refresh: rollback failed (%s)", type(exc).__name__)


async def _refresh_field_list_if_old(
    db: Session,
    airtable_service: AirtableService,
    bundle: AirtableComponentBundle,
    source_url: str,
) -> bool:
    """The hook's age check (FI-5, design §3.2), before the resolve step.

    Only for a widget with a `fieldNames` record (one without reads live
    with its own token in the sync anyway, §4.2). When the table's cached
    field list is older than `AIRTABLE_FIELD_LIST_MAX_AGE_SECONDS` (or has
    no `read_at`, or is not cached), and no recent read failed for this
    token or table, ONE live read with the widget's own token rewrites it,
    and with it (`also_cache`, §3.2.1) every other table of the base that a
    Table, Metric or Chart widget uses: the used-tables query runs only
    here, at most once per base per age window. The resolve step then reads
    the fresh entry. Never writes FI-4's per-component memory (only the
    read paths' `confirm_deleted` does); the fresh `read_at` does make the
    list "read just now" for FI-4 for a minute, which is intended.

    Returns True while this widget's token is HELD off the table
    (`_FIELD_LIST_HOLD_SECONDS`, GF-2 G2.5): its read was refused or the
    table is gone. Then nothing is read or queried, and the hook reports the
    widget `no_permission` rather than `failed`."""
    if getattr(bundle, "field_names", None) is None:
        return False
    table = airtable_table_of(source_url)
    if table is None:
        return False
    base_id, table_id = table
    if await airtable_service.field_list_held(
        base_id=base_id, table_id=table_id, api_key=bundle.pat
    ):
        return True
    max_age = getattr(get_settings(), "AIRTABLE_FIELD_LIST_MAX_AGE_SECONDS", 3600)
    if not await airtable_service.field_list_needs_refresh(
        base_id=base_id, table_id=table_id, api_key=bundle.pat, max_age_seconds=max_age
    ):
        return False
    try:
        used = await asyncio.to_thread(airtable_tables_in_use, db, base_id)
    except Exception:
        # G2.6: a failed query leaves the request's transaction aborted on
        # Postgres; the rest of a sweep shares this session.
        logger.exception(
            "Airtable cache refresh hook: used-tables query failed (base=%s)", base_id
        )
        await asyncio.to_thread(_rollback_quietly, db)
        used = set()
    _list, status_ = await airtable_service.refresh_field_list(
        base_id=base_id,
        table_id=table_id,
        api_key=bundle.pat,
        also_cache=sorted(used - {table_id}),
        hold_seconds=_FIELD_LIST_HOLD_SECONDS,
    )
    logger.info(
        "Airtable cache refresh hook: field list of base=%s table=%s re-read (%s, %d other "
        "used table(s))",
        base_id,
        table_id,
        status_,
        len(used - {table_id}),
    )
    return _list is None and await airtable_service.field_list_held(
        base_id=base_id, table_id=table_id, api_key=bundle.pat
    )


async def _field_id_hook(
    airtable_service: AirtableService,
    link: str,
    bundle: AirtableComponentBundle,
    source_url: str,
    resolution: ReadResolution | None,
) -> str | None:
    """The hook after the warm (FI-5, design §3.3): the outcome for the
    response's `field_ids` counts, or None when nothing ran. Nothing to
    write (`needs_sync` False, computed in memory) costs no DB session and
    no Airtable call. Never raises; its outcome never feeds a cache
    counter."""
    try:
        if resolution is None or getattr(bundle, "legacy", False):
            # Legacy data in `props`: `sync_field_ids` answers `failed` for
            # it, so no schema read is spent on finding that out each pass.
            return "failed"
        if not resolution.needs_sync:
            status_ = resolution.list_status
            if status_ in (None, "ok"):
                return "missing" if resolution.missing else "unchanged"
            return "no_permission" if status_ == "no_permission" else "failed"
        outcome = await _run_field_id_sync(
            link,
            bundle.component_id,
            source_url,
            bundle.pat,
            getattr(bundle, "field_names", None) is not None,
            trigger=SyncTrigger.JOB,
        )
    except Exception:
        logger.exception("Airtable cache refresh hook failed (link=%s)", link)
        return "failed"
    if outcome is not None and outcome != "unchanged":
        logger.info("Airtable cache refresh hook: link=%s field IDs -> %s", link, outcome)
    return outcome


async def _refresh_one(
    db: Session,
    airtable_service: AirtableService,
    link: str,
    field_ids: dict[str, int] | None = None,
) -> str:
    """Re-warm ONE widget's row cache. Returns the summary counter it belongs
    to — one of `_REFRESH_COUNTERS`.

    Never raises: a per-widget failure is logged and counted so that one bad
    token or misconfigured widget cannot abort a sweep over every other
    widget. Shared by both the sweep and the single-widget path.

    The field-ID hook (FI-5, `AIRTABLE_FIELD_ID_SYNC_ON_REFRESH`): the age
    check before the resolve, `check_sync=True`, and after the warm,
    WHATEVER its outcome, the shared routine with `SyncTrigger.JOB` when the
    widget needs a sync. Its outcome goes into `field_ids` (when given),
    never into the returned counter: a field-ID problem can't turn the
    cache updater's run red.
    """
    hook = False
    try:
        hook = _field_id_hook_on()
    except Exception:
        logger.exception("Airtable cache refresh hook: setting check failed (link=%s)", link)
    try:
        # One bundle rather than three accessors — 6 queries to 2 per widget,
        # which across a sweep is 6N to 2N and directly widens the time
        # budget this synchronous walk runs in (§4.7).
        #
        # Plain sync SQLAlchemy (finding #8) — off the event loop via
        # to_thread; this function runs inside the async request handler for
        # both the single-widget and full-sweep forms, so a blocking call
        # here stalls every other in-flight request for the round trip.
        bundle = await asyncio.to_thread(get_airtable_component_bundle, db, link)
        if bundle is None:
            # Unknown link, not an airtable widget, or deleted between
            # discovery and refresh. Expected, never a failure.
            return "skipped"

        config = bundle.config
        source_url = (config.get("sourceUrl") or "").strip()
        pat = bundle.pat
        if not source_url or not pat:
            # Same 400 condition the read path enforces — nothing to warm
            # for a widget that isn't configured yet.
            return "skipped"

        held = False
        if hook:
            # The hook's age check (FI-5): a fresh list for the resolve step
            # below. Never fails the warm.
            try:
                held = await _refresh_field_list_if_old(
                    db, airtable_service, bundle, source_url
                )
            except Exception:
                logger.exception(
                    "Airtable cache refresh hook: age check failed (link=%s)", link
                )

        # The SAME resolve step every reader runs (FI-3), so the warmed key
        # is the key a viewer reads. `check_sync` only adds the in-memory
        # `needs_sync` (FI-5); the resolved settings and key are the same.
        try:
            resolution = await _resolve_widget_read(
                airtable_service, bundle, source_url, check_sync=hook
            )
            hook_resolution: ReadResolution | None = resolution
        except Exception:
            if not hook:
                raise
            # G2.6: the hook's sync check (`plan_read(check_sync=True)`)
            # raised. Warm as the hook-off path would; the hook reports
            # `failed` (resolution None), never a cache counter.
            logger.exception(
                "Airtable cache refresh hook: field ID check failed, warming without it "
                "(link=%s)",
                link,
            )
            resolution = await _resolve_widget_read(
                airtable_service, bundle, source_url, check_sync=False
            )
            hook_resolution = None
        stored = resolution.settings
        try:
            outcome = await airtable_service.warm_widget_cache(
                widget_type=bundle.widget_type,
                link=link,
                url=source_url,
                api_key=pat,
                selected_columns=stored.get("selectedColumns") or None,
                filters=stored.get("filters") or None,
                personalize_enabled=bool(stored.get("personalizeEnabled")),
                personalize_column=stored.get("personalizeColumn"),
                # Same stored settings every reader uses, through the same
                # `program_cache_column` helper inside, so the warmed key is
                # the key a viewer reads (plan_airtable_program_filter §4.6).
                program_filter_enabled=bool(stored.get("programFilterEnabled")),
                program_filter_column=stored.get("programFilterColumn"),
                id_read=resolution.id_read,
            )
        except Exception:
            if not hook:
                raise
            # With the hook on, a raising warm is still counted `failed`
            # exactly as before, and the hook still runs after it.
            logger.exception("Airtable cache refresh: widget link=%s failed", link)
            outcome = None
        if outcome is None:
            counter = "failed"
        else:
            counter = _REFRESH_OUTCOME_COUNTER.get(outcome)
            if counter is None:
                logger.error(
                    "Airtable cache refresh: widget link=%s returned unrecognised "
                    "outcome %r — counting as failed",
                    link,
                    outcome,
                )
                counter = "failed"
        if hook:
            field_id_outcome = await _field_id_hook(
                airtable_service, link, bundle, source_url, hook_resolution
            )
            if (
                held
                and field_id_outcome == "failed"
                and hook_resolution is not None
                and not getattr(bundle, "legacy", False)
            ):
                # G2.5: held off its table (refused, or the table is gone):
                # a known state, not a failure.
                field_id_outcome = "no_permission"
            if field_id_outcome is not None and field_ids is not None:
                field_ids[field_id_outcome] = field_ids.get(field_id_outcome, 0) + 1
        return counter
    except Exception:
        logger.exception("Airtable cache refresh: widget link=%s failed", link)
        return "failed"


@router.post(
    "/airtable/cache/refresh",
    summary="[Server-to-server] Re-warm airtable widget row caches",
    description="""
Walks an airtable widget's full (unpersonalized, filters-only) row set and
writes it to the cache with a fresh TTL — the scheduled-refresh half of the
widget row cache (server-side; intended to be called by a periodic job, not
a browser). Authenticated by a shared secret (`X-Sync-Token`), not a user
session.

Pass `link` to refresh a **single** widget; omit it to sweep **every**
widget. Prefer per-widget calls from a scheduler: the sweep shares one
request's time budget across every widget, so one large table can starve the
rest, and an overrun loses the whole run's summary. Per-widget calls give
each widget its own budget and isolate failures. Both forms return the same
summary shape, so a caller can sum them.

An unknown `link` — including a widget deleted between discovery and
refresh — counts as `skipped`, not an error.

Runs synchronously and returns a summary so the caller's own exit code is a
real signal. Per-widget failures are logged and counted, never abort the
run — one bad token or misconfigured widget must not blank the cache for
every other widget.

The summary separates outcomes so only `failed` is a warning signal:
`refreshed` (walked and cached), `skipped` (nothing to warm, already fresh,
or another run holds the lock), `oversized` (too large to cache — served
live, which is expected behavior, not an error) and `failed`.

While `AIRTABLE_FIELD_ID_SYNC_ON_REFRESH` is on (and a cache is configured),
each widget's warm is followed by the field-ID hook: it keeps the widget's
saved field names current (re-reading the table's field list once it is
older than `AIRTABLE_FIELD_LIST_MAX_AGE_SECONDS`) and, while
`AIRTABLE_FIELD_ID_CONVERSION` is on, converts a widget still saving field
names to field IDs. Its outcomes are counted under `field_ids` (`unchanged`,
`renamed`, `converted`, `missing`, `no_permission`, `locked`, `failed`),
which never feeds the four counters above.
""",
    responses={
        401: {"description": "Missing or invalid X-Sync-Token"},
        503: {"description": "CACHE_REFRESH_TOKEN is not configured on the server"},
    },
)
async def refresh_airtable_widget_cache(
    link: str | None = Query(
        default=None,
        description=(
            "Refresh only this widget. Omit to refresh every widget "
            "(the original sweep behavior)."
        ),
    ),
    x_sync_token: str | None = Header(default=None, alias="X-Sync-Token"),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _check_cache_refresh_token(x_sync_token)

    started = time.monotonic()
    counts = {name: 0 for name in _REFRESH_COUNTERS}

    # A single `link` is the ONLY difference between the two modes — the
    # per-widget work itself is identical, so both go through `_refresh_one`

    # Same sync-SQLAlchemy-off-the-event-loop reasoning as the bundle calls
    # below (finding #8) — only reached in sweep mode, but still a blocking
    # DB round trip inside an async handler.
    links = (
        [link]
        if link is not None
        else await asyncio.to_thread(list_airtable_component_links, db)
    )

    # The field-ID hook's own counts (FI-5): a separate key, never summed
    # into the four counters above (the cache updater sums only those and
    # logs the whole response). Left out while the hook is off, so the
    # response is then exactly what it was before FI-5.
    field_ids: dict[str, int] = {}
    for target in links:
        counts[await _refresh_one(db, airtable_service, target, field_ids)] += 1

    response: dict[str, Any] = dict(counts)
    try:
        hook_on = _field_id_hook_on()
    except Exception:
        # G2.6: never lose the run's summary over the setting check; keep
        # the counts the hook collected.
        logger.exception("Airtable cache refresh: field ID hook setting check failed")
        hook_on = bool(field_ids)
    if field_ids.get("failed"):
        # The cache updater only logs the dict: this line is what can be
        # searched for (G2.6).
        logger.warning(
            "Airtable cache refresh hook: field_ids failed: %d (link=%s)",
            field_ids["failed"],
            link if link is not None else "(sweep)",
        )
    if hook_on:
        response["field_ids"] = field_ids
    response["elapsed_seconds"] = round(time.monotonic() - started, 1)
    return response


@router.get(
    "/airtable/cache/widgets",
    summary="[Server-to-server] Every airtable widget's link, for refresh targeting",
    description="""
Lists the `link` of every airtable widget, so a scheduled job can refresh
them one at a time instead of in a single sweep.

Same shared-secret auth as the refresh endpoint (`X-Sync-Token`), not a user
session. Returns only opaque component links — no configuration, no source
URLs and no tokens.
""",
    responses={
        401: {"description": "Missing or invalid X-Sync-Token"},
        503: {"description": "CACHE_REFRESH_TOKEN is not configured on the server"},
    },
)
def list_airtable_cache_widgets(
    x_sync_token: str | None = Header(default=None, alias="X-Sync-Token"),
    db: Session = Depends(get_db_v2),
):
    _check_cache_refresh_token(x_sync_token)
    links = list_airtable_component_links(db)
    return {"links": links, "count": len(links)}


@router.post(
    "/airtable/component/preview",
    response_model=AirtableEditorPreviewResponse,
    summary="Preview an Airtable widget's in-progress settings (Property Panel)",
    description="""
Preview settings that have not been saved yet — used by the Property Panel's
column dropdowns and the in-canvas edit preview.

Send **either** your own `pat` + `sourceUrl` (nothing is borrowed), **or** a
`link` alone (token and source URL both come from storage, and the caller
needs **edit** on the widget, otherwise 404: personalization and filters
come from this request, so view alone is not enough). Sending a `sourceUrl` that differs from the stored
one while relying on the stored token is rejected: a different table needs
its own token.

`fields` is computed without personalization so the dropdowns populate even
when your own row set is empty; `rows` reflects what you would actually see.
""",
    responses={403: {"description": "Caller does not satisfy the widget's access control"}},
)
async def preview_airtable_component(
    body: AirtableEditorPreviewRequest = Body(...),
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    user = current.info

    body_pat = (body.pat or "").strip()
    _reject_encrypted_caller_token(body_pat)
    # Program filter settings come from the BODY here (the unsaved panel
    # state, plan_airtable_program_filter_2026-11-25.md PF-3), the viewer's
    # access from the caller, exactly as the email filter uses the caller's
    # email. The `link` shape already needs edit (PF-1).
    program_on = bool(body.programFilterEnabled)
    program_access: ProgramAccess | None = None
    # Every program and cluster scope name, for the panel's "names that
    # match no Hub program" warning (plan §5.3, PF-4). Read only when the
    # body has the filter on with a field, in the same `to_thread` step.
    want_scope_names = program_on and bool((body.programFilterColumn or "").strip())
    program_scope_names: frozenset[str] | None = None
    body_url = (body.sourceUrl or "").strip()
    link = (body.link or "").strip()

    if body_pat:
        # Own-token shape: the caller already holds this credential, so there
        # is nothing to borrow and no widget to authorise against.
        if not body_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="sourceUrl is required when supplying a pat",
            )
        url, api_key = body_url, body_pat
        preview_field_names = None
        if program_on:
            # Own token: no component to resolve, but the program filter
            # still uses the CALLER's own programs (PF-3), off the event
            # loop like every other DB read here.
            def _own_token_program_reads():
                access_ = program_access_for_user(db, current.hub_user_id)
                names_ = all_program_scope_names(db) if want_scope_names else None
                return access_, names_

            program_access, program_scope_names = await asyncio.to_thread(
                _own_token_program_reads
            )

    elif link:
        # config + pat + access from one resolve rather than two. Plain sync
        # SQLAlchemy (finding #8) — off the event loop via to_thread, same
        # as every other call site of this accessor. §5 of
        # plan_ac_enforcement_closeout_2026-09-09.md gates only THIS
        # branch — the body-pat branch above never resolves a component and
        # needs no fold, the caller supplied their own credential.
        # EDIT, not view (plan_airtable_program_filter_2026-11-25.md §4.8):
        # personalizeEnabled/filters/selectedColumns come from the body
        # here, so a viewer could otherwise send `personalizeEnabled: false`
        # and read up to 100 unfiltered rows with the stored token.
        def _link_reads():
            bundle_, granted_, access_ = _resolve_airtable_read(
                db,
                link,
                current,
                require_edit=True,
                program_filter_enabled=program_on,
            )
            names_ = (
                all_program_scope_names(db)
                if want_scope_names and bundle_ is not None and granted_
                else None
            )
            return bundle_, granted_, access_, names_

        bundle, granted, program_access, program_scope_names = await asyncio.to_thread(
            _link_reads
        )
        if bundle is None or not granted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Airtable component not found",
            )
        config = bundle.config

        stored_url = (config.get("sourceUrl") or "").strip()

        # The stored token is only ever usable against the STORED url.
        # Without this, a caller who cannot read the token could still point
        # it at any other table in the same Airtable workspace.
        if body_url and body_url != stored_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Enter the access token for the new source URL — the "
                    "stored token is only valid for the stored URL."
                ),
            )

        if not stored_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This Airtable widget has no source URL configured",
            )

        stored_pat = bundle.pat
        if not stored_pat:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This Airtable widget has no access token configured",
            )

        url, api_key = stored_url, stored_pat
        preview_field_names = bundle.field_names

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide either a link, or a pat with a sourceUrl",
        )

    # FI-3 (§4.3, F2, F9): the body holds IDs (a new panel) or names (an old
    # one). The preview's ONE live schema read with this token now comes
    # first, so its field list resolves the body's names and is reported as
    # `field_list`; the service reuses the same read (`schema_read`). The
    # read goes by ID when the widget has a `fieldNames` record or the body
    # holds IDs; otherwise the records requests are exactly today's. Never
    # writes: no sync from a preview.
    body_settings = {
        "selectedColumns": body.selectedColumns,
        "filters": body.filters,
        "personalizeEnabled": bool(body.personalizeEnabled),
        "personalizeColumn": body.personalizeColumn,
        "programFilterEnabled": program_on,
        "programFilterColumn": body.programFilterColumn,
        "defaultSort": body.defaultSort,
        "defaultGroup": body.defaultGroup,
    }
    schema_read = None
    field_list = None
    list_status = None
    try:
        base_id, table_id, _view_id = AirtableService._parse_airtable_share_url(url)
    except Exception:
        base_id = table_id = None
    if base_id and table_id:
        schema_read, field_list, list_status = await airtable_service.preview_schema(
            base_id=base_id, table_id=table_id, api_key=api_key
        )
    resolution = await resolve_read(
        airtable_service,
        url=url,
        api_key=api_key,
        settings=body_settings,
        field_names=preview_field_names,
        field_list_override=(field_list, list_status) if base_id and table_id else None,
        check_sync=False,
    )
    # FI-4 (§4.4): the preview's own list was read just now with this token,
    # so a body field it lacks is deleted: the preview answers blocked, as a
    # viewer's read would, with the table's columns still listed so the
    # editor can pick another field. No records read, no extra schema read,
    # and nothing remembered for viewers (previews never write, F2).
    resolution, deleted = await confirm_deleted(
        airtable_service,
        resolution,
        url=url,
        settings=body_settings,
        field_names=preview_field_names,
        marker_link=None,
    )
    rs = resolution.settings
    field_list_out = (
        [{"id": info.id, "name": info.name} for info in field_list.fields]
        if field_list is not None
        else None
    )
    if deleted.blocked and schema_read is not None:
        field_types, schema_fields, field_types_available, program_filter_fields = schema_read
        columns = _blocked_columns(resolution, deleted)
        blocked_preview = AirtableEditorPreviewResponse(
            base_id=base_id,
            table_id=table_id,
            view_id=_view_id,
            fields=columns or list(schema_fields or []),
            rows=[],
            unpersonalized_row_count=0,
            field_types=field_types,
            field_types_available=field_types_available,
            program_filter_fields=program_filter_fields if field_types_available else None,
            **deleted.blocked_keys(),
            **deleted.response_keys(),
        )
        return blocked_preview.model_copy(
            update={
                "field_ids_enabled": bool(get_settings().AIRTABLE_FIELD_ID_CONVERSION)
                and field_list is not None,
                "field_list": field_list_out,
                "field_names": resolution.field_names_out(),
                "field_ids": resolution.field_ids_out(blocked_preview.fields),
            }
        )

    response = await airtable_service.preview_widget_config(
        url=url,
        api_key=api_key,
        caller_email=user.email,
        selected_columns=rs.get("selectedColumns") or None,
        filters=rs.get("filters") or None,
        personalize_enabled=bool(body.personalizeEnabled),
        personalize_column=rs.get("personalizeColumn"),
        program_filter=(
            ProgramFilter(
                enabled=True,
                column=rs.get("programFilterColumn"),
                access=program_access,
            )
            if program_on
            else None
        ),
        order=ao.widget_default_order(
            default_group=rs.get("defaultGroup"), default_sort=rs.get("defaultSort")
        ),
        program_scope_names=program_scope_names,
        id_read=resolution.id_read,
        schema_read=schema_read,
    )
    return _with_deleted(response, deleted).model_copy(
        update={
            "field_ids_enabled": bool(get_settings().AIRTABLE_FIELD_ID_CONVERSION)
            and field_list is not None,
            "field_list": field_list_out,
            "field_names": resolution.field_names_out(),
            "field_ids": resolution.field_ids_out(response.fields),
        }
    )


@router.get(
    "/get_total_amount_sum",
    response_model=AmountSumResponse,
    summary="Sum of Amount filtered by Opportunity Record Type and Fiscal Year",
)
@airtable_cache(table="TOTAL_MOVED_AND_DEPLOYED_TABLE_NAME")
async def get_total_amount_sum(
    opportunity_rec_type: list[str] | None = Query(
        default=None,
        description=(
            "Opportunity Record Type filter. Pass once for an equality match "
            "or repeat the parameter for an OR / IN match. Optional."
        ),
    ),
    eq_year: int | None = Query(default=None, description="Fiscal Year equals."),
    lt_year: int | None = Query(default=None, description="Fiscal Year strictly less than."),
    gt_year: int | None = Query(default=None, description="Fiscal Year strictly greater than."),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_total_amount_sum(
        opportunity_rec_type=opportunity_rec_type,
        eq_year=eq_year,
        lt_year=lt_year,
        gt_year=gt_year,
    )


@router.get(
    "/get_nb_unique_accounts",
    response_model=UniqueAccountsResponse,
    summary="Number of unique Account Name values matching the filters",
)
@airtable_cache(table="TOTAL_MOVED_AND_DEPLOYED_TABLE_NAME")
async def get_nb_unique_accounts(
    opportunity_rec_type: list[str] | None = Query(
        default=None,
        description=(
            "Opportunity Record Type filter. Pass once for an equality match "
            "or repeat the parameter for an OR / IN match. Optional."
        ),
    ),
    eq_year: int | None = Query(default=None, description="Fiscal Year equals."),
    lt_year: int | None = Query(default=None, description="Fiscal Year strictly less than."),
    gt_year: int | None = Query(default=None, description="Fiscal Year strictly greater than."),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_nb_unique_accounts(
        opportunity_rec_type=opportunity_rec_type,
        eq_year=eq_year,
        lt_year=lt_year,
        gt_year=gt_year,
    )


@router.get(
    "/get_opportunity_rec_type_distribution",
    response_model=DistributionResponse,
    summary="Percentage distribution of Opportunity Record Type values",
)
@airtable_cache(table="TOTAL_MOVED_AND_DEPLOYED_TABLE_NAME")
async def get_opportunity_rec_type_distribution(
    eq_year: int | None = Query(default=None, description="Fiscal Year equals."),
    lt_year: int | None = Query(default=None, description="Fiscal Year strictly less than."),
    gt_year: int | None = Query(default=None, description="Fiscal Year strictly greater than."),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_opportunity_rec_type_distribution(
        eq_year=eq_year, lt_year=lt_year, gt_year=gt_year
    )


@router.get(
    "/get_sum_amount_over_years",
    response_model=YearlyAmountResponse,
    summary="Sum of Amount per Fiscal Year for the given Opportunity Record Type(s)",
)
@airtable_cache(table="TOTAL_MOVED_AND_DEPLOYED_TABLE_NAME")
async def get_sum_amount_over_years(
    opportunity_rec_type: list[str] | None = Query(
        default=None,
        description=(
            "Opportunity Record Type filter. Pass once for an equality match "
            "or repeat the parameter for an OR / IN match. Optional."
        ),
    ),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_sum_amount_over_years(
        opportunity_rec_type=opportunity_rec_type,
    )


@router.get(
    "/get_sum_amount_by_opp_rec_type",
    response_model=OppRecTypeAmountResponse,
    summary="Sum of Amount per Opportunity Record Type within a Fiscal Year range",
)
@airtable_cache(table="TOTAL_MOVED_AND_DEPLOYED_TABLE_NAME")
async def get_sum_amount_by_opp_rec_type(
    eq_year: int | None = Query(default=None, description="Fiscal Year equals."),
    lt_year: int | None = Query(default=None, description="Fiscal Year strictly less than."),
    gt_year: int | None = Query(default=None, description="Fiscal Year strictly greater than."),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_sum_amount_by_opp_rec_type(
        eq_year=eq_year, lt_year=lt_year, gt_year=gt_year
    )


# ══════════════════════════════════════════════════════════════════════
#   Fund & Program Tracker endpoints
# ══════════════════════════════════════════════════════════════════════

_FIELDS_DESC = (
    "Optional list of field names to project. If omitted, all fields are "
    "returned. Repeat the query parameter to pass multiple values."
)


# ── #1 /get_funds_and_subprograms ─────────────────────────────────────
@router.get(
    "/get_funds_and_subprograms",
    response_model=list[MasterListFundsAndSubprogramsRecord],
    summary="List funds & subprograms with rich filtering",
)
@airtable_cache(table="MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE")
async def get_funds_and_subprograms(
    exclude_from_lists: bool | None = Query(default=None),
    exclude_from_reporting: bool | None = Query(default=None),
    status_list: list[str] | None = Query(default=None),
    status_empty: bool | None = Query(default=None),
    not_status_list: list[str] | None = Query(
        default=None,
        description="Exclude records whose Status is in this list.",
    ),
    sub_track_of: list[str] | None = Query(
        default=None,
        description="List of record IDs the Sub-Track Of must reference.",
    ),
    sub_track_empty: bool | None = Query(default=None),
    share_publicly: bool | None = Query(default=None),
    vetting: bool | None = Query(default=None),
    add_to_shareable_doc: bool | None = Query(default=None),
    restricted_names: list[str] | None = Query(default=None),
    scoping_prop_overview_empty: bool | None = Query(default=None),
    initiative_types: list[str] | None = Query(default=None),
    focus_areas: list[str] | None = Query(default=None),
    excluded_clusters: list[str] | None = Query(
        default=None,
        description=(
            "Cluster 'Name' values to exclude. Records linked to any of these "
            "clusters are omitted. Takes precedence over included_clusters on "
            "overlap."
        ),
    ),
    included_clusters: list[str] | None = Query(
        default=None,
        description=(
            "Cluster 'Name' values to require. Only records linked to at least "
            "one of these clusters are returned."
        ),
    ),
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_funds_and_subprograms(
        exclude_from_lists=exclude_from_lists,
        exclude_from_reporting=exclude_from_reporting,
        status_list=status_list,
        not_status_list=not_status_list,
        status_empty=status_empty,
        sub_track_of=sub_track_of,
        sub_track_empty=sub_track_empty,
        share_publicly=share_publicly,
        vetting=vetting,
        add_to_shareable_doc=add_to_shareable_doc,
        restricted_names=restricted_names,
        scoping_prop_overview_empty=scoping_prop_overview_empty,
        initiative_types=initiative_types,
        focus_areas=focus_areas,
        excluded_clusters=excluded_clusters,
        included_clusters=included_clusters,
        fields=fields,
    )


# ── #2 /get_glossary_data ─────────────────────────────────────────────
@router.get(
    "/get_glossary_data",
    response_model=list[GlossaryRecord],
    summary="List glossary entries",
)
@airtable_cache(table="GLOSSARY_TABLE")
async def get_glossary_data(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_glossary_data(fields=fields)


# ── #3 /get_org_friends ───────────────────────────────────────────────
@router.get(
    "/get_org_friends",
    response_model=list[OrgFriendsRecord],
    summary="List org friends",
)
@airtable_cache(table="ORG_FRIENDS_TABLE")
async def get_org_friends(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_org_friends(fields=fields)


# ── #4 /get_funders ───────────────────────────────────────────────────
@router.get(
    "/get_funders",
    response_model=list[FundersRecord],
    summary="List funders",
)
@airtable_cache(table="FUNDERS_TABLE")
async def get_funders(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_funders(fields=fields)


# ── /get_awarded_opportunities ──────────────────────────────────────
@router.get(
    "/get_awarded_opportunities",
    response_model=list[AwardedOpportunityRecord],
    summary=(
        "List awarded opportunities; the Master List lookup field is "
        "enriched server-side with selected master-list fields."
    ),
)
@airtable_cache(table="AWARDED_OPPORTUNITIES_TABLE")
async def get_awarded_opportunities(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_awarded_opportunities(fields=fields)


# ── #5 /get_funds_progs_monthly_checkin ───────────────────────────────
@router.get(
    "/get_funds_progs_monthly_checkin",
    response_model=list[MonthlyCheckinRecord],
    summary="Funds & programs monthly check-in records",
)
@airtable_cache(table=["FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE", "MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE", "CHECKIN_REPORTING_PERIODS_TABLE", "CLUSTERS_TABLE"])
async def get_funds_progs_monthly_checkin(
    eq_days_until_deadline: int | None = Query(default=None),
    lt_days_until_deadline: int | None = Query(default=None),
    gt_days_until_deadline: int | None = Query(default=None),
    submission_extension: bool | None = Query(default=None),
    user_id: str | None = Query(
        default=None,
        description="Reporting Lead Airtable user id.",
    ),
    checkin_user_id: str | None = Query(
        default=None,
        description=(
            "Filter by Airtable user id present in the linked program's "
            "Check-In History collaborator field."
        ),
    ),
    not_program_status: list[str] | None = Query(
        default=None,
        description="Exclude records whose linked program Status is in this list.",
    ),
    report_complete: bool | None = Query(default=None),
    flag_for_discussion: bool | None = Query(default=None),
    followup_indicated_not_empty: bool | None = Query(
        default=None,
        description=(
            "Filter on 'Followup Indicated': true → not empty, "
            "false → unchecked, omitted → no filter."
        ),
    ),
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_funds_progs_monthly_checkin(
        eq_days_until_deadline=eq_days_until_deadline,
        lt_days_until_deadline=lt_days_until_deadline,
        gt_days_until_deadline=gt_days_until_deadline,
        submission_extension=submission_extension,
        user_id=user_id,
        checkin_user_id=checkin_user_id,
        not_program_status=not_program_status,
        report_complete=report_complete,
        flag_for_discussion=flag_for_discussion,
        followup_indicated_not_empty=followup_indicated_not_empty,
        fields=fields,
    )


# ── #6 /get_funds_progs_monthly_checkin_count ─────────────────────────
@router.get(
    "/get_funds_progs_monthly_checkin_count",
    response_model=CountResponse,
    summary="Count of monthly check-in records matching filters",
)
@airtable_cache(table="FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE")
async def get_funds_progs_monthly_checkin_count(
    flag_for_discussion: bool | None = Query(default=None),
    checkin_in_reporting_periods: list[str] | None = Query(default=None),
    clusters: list[str] | None = Query(default=None),
    program_names: list[str] | None = Query(default=None),
    status_list: list[str] | None = Query(default=None),
    user_ids: list[str] | None = Query(default=None),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_funds_progs_monthly_checkin_count(
        flag_for_discussion=flag_for_discussion,
        checkin_in_reporting_periods=checkin_in_reporting_periods,
        clusters=clusters,
        program_names=program_names,
        status_list=status_list,
        user_ids=user_ids,
    )


# ── #7 /get_funds_progs_status_distribution ───────────────────────────
@router.get(
    "/get_funds_progs_status_distribution",
    response_model=DistributionResponse,
    summary="Distribution of Dashboard Display values for monthly check-ins",
)
@airtable_cache(table="FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE")
async def get_funds_progs_status_distribution(
    checkin_in_reporting_period: str | None = Query(default=None),
    cluster: str | None = Query(default=None),
    program_name: str | None = Query(default=None),
    status: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_funds_progs_status_distribution(
        checkin_in_reporting_period=checkin_in_reporting_period,
        cluster=cluster,
        program_name=program_name,
        status=status,
        user_id=user_id,
    )


# ── #8 /get_reports_with_followups ────────────────────────────────────
@router.get(
    "/get_reports_with_followups",
    response_model=list[MonthlyCheckinRecord],
    summary="Reports with optional follow-up filters",
)
@airtable_cache(table=["FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE", "MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE"])
async def get_reports_with_followups(
    follow_indicated_empty: bool | None = Query(default=None),
    report_complete: bool | None = Query(default=None),
    flag_for_discussion: bool | None = Query(default=None),
    checkin_in_reporting_period: str | None = Query(default=None),
    cluster: str | None = Query(default=None),
    program_name: str | None = Query(default=None),
    status: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_reports_with_followups(
        follow_indicated_empty=follow_indicated_empty,
        report_complete=report_complete,
        flag_for_discussion=flag_for_discussion,
        checkin_in_reporting_period=checkin_in_reporting_period,
        cluster=cluster,
        program_name=program_name,
        status=status,
        user_id=user_id,
        fields=fields,
    )


# ── #9 /get_checkin_reporting_periods ─────────────────────────────────
@router.post(
    "/get_checkin_reporting_periods",
    response_model=list[AirtableRecord],
    summary="Check-in reporting periods filtered by Deadline (OR of OR groups)",
)
@airtable_cache(table="CHECKIN_REPORTING_PERIODS_TABLE")
async def get_checkin_reporting_periods(
    date_filters: list[DateRangeFilter] = Body(
        default_factory=list,
        description=(
            "List of date-filter objects. Each object may set any subset "
            "of eq_date/lt_date/gt_date (ISO YYYY-MM-DD); predicates "
            "inside an object and across objects are all OR-combined."
        ),
    ),
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_checkin_reporting_periods(
        date_filters=date_filters, fields=fields
    )


# ── #10 /get_recent_complete_reports ──────────────────────────────────
@router.get(
    "/get_recent_complete_reports",
    response_model=list[MonthlyCheckinRecord],
    summary="Recent complete reports filtered by review window or days-until-deadline",
)
@airtable_cache(table=["FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE", "MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE", "CHECKIN_REPORTING_PERIODS_TABLE"])
async def get_recent_complete_reports(
    report_complete: bool | None = Query(default=None),
    eq_days_until_deadline: int | None = Query(default=None),
    lt_days_until_deadline: int | None = Query(default=None),
    gt_days_until_deadline: int | None = Query(default=None),
    eq_review_until: str | None = Query(default=None),
    lt_review_until: str | None = Query(default=None),
    gt_review_until: str | None = Query(default=None),
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_recent_complete_reports(
        report_complete=report_complete,
        eq_days_until_deadline=eq_days_until_deadline,
        lt_days_until_deadline=lt_days_until_deadline,
        gt_days_until_deadline=gt_days_until_deadline,
        eq_review_until=eq_review_until,
        lt_review_until=lt_review_until,
        gt_review_until=gt_review_until,
        fields=fields,
    )


# ── #11 /get_archived_reports_by_program ──────────────────────────────
@router.get(
    "/get_archived_reports_by_program",
    response_model=list[MonthlyCheckinRecord],
    summary="Reports filtered by Report Complete and program Status exclusion",
)
@airtable_cache(table=["FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE", "MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE"])
async def get_archived_reports_by_program(
    report_complete: bool | None = Query(default=None),
    not_program_status: str | None = Query(default=None),
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_archived_reports_by_program(
        report_complete=report_complete,
        not_program_status=not_program_status,
        fields=fields,
    )


# ── #12 /get_doc_titles ───────────────────────────────────────────────
@router.get(
    "/get_doc_titles",
    response_model=list[DocTitleRecord],
    summary="List doc titles",
)
@airtable_cache(table="DOC_TITLES_TABLE")
async def get_doc_titles(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_doc_titles(fields=fields)


# ── #20 /get_shareable_docs ───────────────────────────────────────────
@router.get(
    "/get_shareable_docs",
    response_model=list[ShareableDocsRecord],
    summary="List shareable docs",
)
@airtable_cache(table="SHAREABLE_DOCS_TABLE")
async def get_shareable_docs(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_shareable_docs(fields=fields)


# ── /get_onboarding_checklist ─────────────────────────────────
@router.get(
    "/get_onboarding_checklist",
    response_model=list[OnboardingChecklistRecord],
    summary="List onboarding checklist rows with linked Master List expanded",
)
@airtable_cache(table=["ONBOARDING_CHECKLIST_TABLE", "MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE"])
async def get_onboarding_checklist(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_onboarding_checklist(fields=fields)

# ── #14 /get_unique_checkin_reporting_periods ─────────────────────────
@router.get(
    "/get_unique_checkin_reporting_periods",
    response_model=list[CheckinReportingPeriodRecord],
    summary="Unique Check-In Reporting Period values (record_id + Period)",
)
@airtable_cache(table="CHECKIN_REPORTING_PERIODS_TABLE")
async def get_unique_checkin_reporting_periods(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_unique_checkin_reporting_periods()


# ── #15 /get_clusters ─────────────────────────────────────────────────
@router.get(
    "/get_clusters",
    response_model=list[ClusterRecord],
    summary="Unique Cluster values (record_id + Name)",
)
@airtable_cache(table="CLUSTERS_TABLE")
async def get_clusters(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_clusters()


# ── #16 /get_program_names ────────────────────────────────────────────
@router.get(
    "/get_program_names",
    response_model=list[IdNameItem],
    summary="Unique Program Name values (id + Name)",
)
@airtable_cache(table="MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE")
async def get_program_names(
    add_to_sharable_doc: bool | None = Query(
        default=None,
        description=(
            "Filter by the 'Add to New Shareable Doc' checkbox on the "
            "linked program: true → ticked only, false → unticked only, "
            "omitted → no filter."
        ),
    ),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_program_names(
        add_to_sharable_doc=add_to_sharable_doc,
    )


# ── #17 /get_status_values ────────────────────────────────────────────
@router.get(
    "/get_status_values",
    response_model=list[str],
    summary="Unique Status values from monthly check-in",
)
@airtable_cache(table="FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE")
async def get_status_values(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_status_values()


# ── #18 /get_reporting_leads ──────────────────────────────────────────
@router.get(
    "/get_reporting_leads",
    summary="Unique Reporting Lead users (id, email, name)",
)
@airtable_cache(table="FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE")
async def get_reporting_leads(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_reporting_leads()


# ── #19 /get_airtable_user_id ─────────────────────────────────────────
@router.get(
    "/get_airtable_user_id",
    response_model=AirtableUserIdResponse,
    summary="Resolve an Airtable user id from an email",
)
@airtable_cache(table="USERS_TABLE")
async def get_airtable_user_id(
    email: str = Query(..., description="Email of the user to resolve."),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_airtable_user_id(email)


# ── #20 /get_active_programs_count ────────────────────────────────────
@router.get(
    "/get_active_programs_count",
    response_model=CountResponse,
    summary=(
        "Number of records in the Master List whose Status is "
        "'3. Active Program' or '4. Publicly Launched'"
    ),
)
@airtable_cache(table="MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE")
async def get_active_programs_count(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_active_programs_count()


# ── /get_active_programs ──────────────────────────────────────────────
@router.get(
    "/get_active_programs",
    response_model=list[ActiveProgramItem],
    summary=(
        "List active programs (Name + Program Lead/Fellow) from the "
        "Master List filtered to Status '3. Active Program' or "
        "'4. Publicly Launched'"
    ),
)
@airtable_cache(table="MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE")
async def get_active_programs(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_active_programs()


# ── #21 /get_distinct_fellows_count ───────────────────────────────────
@router.get(
    "/get_distinct_fellows_count",
    response_model=CountResponse,
    summary=(
        "Number of fellows: distinct Work Emails resolved from the Master "
        "List's 'Program Lead/Fellow' values (Fund Status = 'Fellowship') "
        "matched against the Users table by Name."
    ),
)
@airtable_cache(table=["MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE", "USERS_TABLE"])
async def get_distinct_fellows_count(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_distinct_fellows_count()


# ── /get_distinct_fellows ─────────────────────────────────────────────
@router.get(
    "/get_distinct_fellows",
    response_model=list[PersonContactItem],
    summary=(
        "Unique fellows (First Name, Last Name, Work Email) resolved from the "
        "Master List's 'Program Lead/Fellow' values (Fund Status = 'Fellowship') "
        "matched against the Users table by Name."
    ),
)
@airtable_cache(table=["MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE", "USERS_TABLE"])
async def get_distinct_fellows(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_distinct_fellows()


# ── #22 /get_team_size ───────────────────────────────────────
@router.get(
    "/get_team_size",
    response_model=CountResponse,
    summary="Number of distinct 'Name' values in the Users table where Status == 'Active'",
)
@airtable_cache(table="USERS_TABLE")
async def get_team_size(
    included_employment_types: list[str] | None = Query(
        default=None,
        description=(
            "Keep only users whose 'Employment Type' contains any of these "
            "values (substring, robust to spaces/dots/hyphens/case). "
            "Omit or leave empty to skip."
        ),
    ),
    excluded_employment_types: list[str] | None = Query(
        default=None,
        description=(
            "Drop users whose 'Employment Type' contains any of these values. "
            "Takes precedence over included_employment_types on conflict."
        ),
    ),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_team_size(
        included_employment_types=included_employment_types,
        excluded_employment_types=excluded_employment_types,
    )


# ── /get_team_members ─────────────────────────────────────────────────
@router.get(
    "/get_team_members",
    response_model=list[PersonContactItem],
    summary=(
        "Team members (First Name, Last Name, Work Email) from the Users "
        "table where Status == 'Active'"
    ),
)
@airtable_cache(table="USERS_TABLE")
async def get_team_members(
    included_employment_types: list[str] | None = Query(
        default=None,
        description=(
            "Keep only users whose 'Employment Type' contains any of these "
            "values (substring, robust to spaces/dots/hyphens/case). "
            "Omit or leave empty to skip."
        ),
    ),
    excluded_employment_types: list[str] | None = Query(
        default=None,
        description=(
            "Drop users whose 'Employment Type' contains any of these values. "
            "Takes precedence over included_employment_types on conflict."
        ),
    ),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_team_members(
        included_employment_types=included_employment_types,
        excluded_employment_types=excluded_employment_types,
    )


# ══════════════════════════════════════════════════════════════════════
#   Grant Application Resources endpoints
# ══════════════════════════════════════════════════════════════════════
@router.get(
    "/get_grant_app_resources",
    response_model=list[GrantAppResourceRecord],
    summary=(
        "List rows from the Grant Application Resources table "
        "(Id, Document, Document URL, Notes, Entity, Tabs). "
        "Document URL may be empty."
    ),
)
@airtable_cache(table="GRANT_APPLICATION_RESOURCES_TABLE")
async def get_grant_app_resources(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_grant_app_resources(fields=fields)


@router.post(
    "/partnerships_grant_app_resources",
    response_model=GrantAppResourceRecord,
    status_code=status.HTTP_201_CREATED,
    summary=(
        "Create a new Grant Application Resources record (admin only). "
        "'document' is required; other fields are optional."
    ),
)
@invalidates_cache(["get_grant_app_resources"])
async def create_grant_app_resource(
    payload: GrantAppResourceCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Admin privileges required to create Grant Application Resources records."
            ),
        )
    return await airtable_service.create_grant_app_resource(payload)


@router.patch(
    "/partnerships_grant_app_resources/{pf_id}",
    response_model=GrantAppResourceRecord,
    summary=(
        "Update a Grant Application Resources record by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_grant_app_resources"])
async def update_grant_app_resource(
    pf_id: int,
    payload: GrantAppResourceUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Admin privileges required to edit Grant Application Resources records."
            ),
        )
    return await airtable_service.update_grant_app_resource(pf_id, payload)


@router.delete(
    "/partnerships_grant_app_resources/{pf_id}",
    summary=(
        "Delete a Grant Application Resources record by its 'Id' "
        "(admin only)."
    ),
)
@invalidates_cache(["get_grant_app_resources"])
async def delete_grant_app_resource(
    pf_id: int,
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Admin privileges required to delete Grant Application Resources records."
            ),
        )
    return await airtable_service.delete_grant_app_resource(pf_id)


# ── /get_finance_links ────────────────────────────────────────────────
@router.get(
    "/get_finance_links",
    response_model=list[FinanceLinkRecord],
    summary="List rows from the Finance Links table (Id, Document, Document URL).",
)
@airtable_cache(table="FINANCE_LINKS_TABLE")
async def get_finance_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_finance_links(fields=fields)


# ── PATCH /finance_links ──────────────────────────────────────────────────────
@router.patch(
    "/finance_links",
    response_model=FinanceLinkRecord,
    summary=(
        "Update a Finance Links record identified by its 'Document URL' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_finance_links"])
async def update_finance_link(
    document_url: str = Query(
        ...,
        description="The current 'Document URL' of the record to update.",
    ),
    payload: FinanceLinkUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Finance Links records.",
        )
    return await airtable_service.update_finance_link_by_url(document_url, payload)


# ══════════════════════════════════════════════════════════════════════
#   Office Spaces endpoints
# ══════════════════════════════════════════════════════════════════════
@router.get(
    "/office_spaces",
    response_model=list[OfficeSpaceRecord],
    summary="List rows from the Office Spaces table (Id, Branch, Address, Details).",
)
@airtable_cache(table="OFFICE_SPACES_TABLE")
async def get_office_spaces(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_office_spaces(fields=fields)


@router.post(
    "/office_spaces",
    response_model=OfficeSpaceRecord,
    status_code=status.HTTP_201_CREATED,
    summary=(
        "Create a new Office Spaces record (admin only). "
        "'branch' and 'address' are required; 'details' is optional."
    ),
)
@invalidates_cache(["get_office_spaces"])
async def create_office_space(
    payload: OfficeSpaceCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create Office Spaces records.",
        )
    return await airtable_service.create_office_space(payload)


@router.patch(
    "/office_spaces",
    response_model=OfficeSpaceRecord,
    summary=(
        "Update an Office Spaces record identified by its 'Branch' value "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_office_spaces"])
async def update_office_space(
    branch: str = Query(
        ...,
        description="The current 'Branch' value of the record to update.",
    ),
    payload: OfficeSpaceUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Office Spaces records.",
        )
    return await airtable_service.update_office_space_by_branch(branch, payload)


# ── /get_google_docs_tabs ──────────────────────────────────────────────
@router.get(
    "/get_google_docs_tabs",
    response_model=list[GoogleDocsTabRecord],
    summary=(
        "List rows from the Google Docs Tabs table "
        "(Id, UI Page, Document Id, Tab Id). "
        "Optionally filter by 'UI Page'."
    ),
)
@airtable_cache(table="GOOGLE_DOCS_TABS_TABLE")
async def get_google_docs_tabs(
    ui_page: str | None = Query(
        default=None,
        description="If provided, return only records whose 'UI Page' equals this value.",
    ),
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_google_docs_tabs(
        ui_page=ui_page, fields=fields
    )


# ══════════════════════════════════════════════════════════════════════
#   Meeting Cadence / Useful Links / HR & Benefits / Onboarding endpoints
# ══════════════════════════════════════════════════════════════════════
@router.get(
    "/meeting_cadence",
    response_model=list[MeetingCadenceRecord],
    summary=(
        "List rows from the Meeting Cadence table "
        "(Meeting Title, Description, Attachment URL)."
    ),
)
@airtable_cache(table="MEETING_CADENCE_TABLE")
async def get_meeting_cadence(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_meeting_cadence(fields=fields)


@router.get(
    "/useful_links",
    response_model=list[UsefulLinkRecord],
    summary=(
        "List rows from the Useful Links table "
        "(Document, Document URL, Description)."
    ),
)
@airtable_cache(table="USEFUL_LINKS_TABLE")
async def get_useful_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_useful_links(fields=fields)


@router.get(
    "/hr_and_benefits",
    response_model=list[HrAndBenefitsRecord],
    summary=(
        "List rows from the HR & Benefits table "
        "(Document, Document URL, Description)."
    ),
)
@airtable_cache(table="HR_AND_BENEFITS_TABLE")
async def get_hr_and_benefits(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_hr_and_benefits(fields=fields)


@router.get(
    "/get_partnerships_links",
    response_model=list[PartnershipsLinkRecord],
    summary=(
        "List rows from the Partnerships Links table "
        "(Id, Text, Link, Category, Type), optionally filtered by Category."
    ),
)
@airtable_cache(table="PARTNERSHIPS_LINKS_TABLE")
async def get_partnerships_links(
    category: str | None = Query(
        default=None,
        description="If provided, return only rows whose 'Category' equals this value.",
    ),
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_partnerships_links(
        category=category, fields=fields
    )


@router.post(
    "/partnerships_links",
    response_model=PartnershipsLinkRecord,
    status_code=status.HTTP_201_CREATED,
    summary=(
        "Create a new Partnerships Links record (admin only). "
        "'text' and 'link' are required; 'category' and 'type' are optional."
    ),
)
@invalidates_cache(["get_partnerships_links"])
async def create_partnerships_link(
    payload: PartnershipsLinkCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create Partnerships Links records.",
        )
    return await airtable_service.create_partnerships_link(payload)


@router.patch(
    "/partnerships_links",
    response_model=PartnershipsLinkRecord,
    summary=(
        "Update a Partnerships Links record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_partnerships_links"])
async def update_partnerships_link(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: PartnershipsLinkUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Partnerships Links records.",
        )
    return await airtable_service.update_partnerships_link(id, payload)


@router.delete(
    "/partnerships_links",
    summary=(
        "Delete a Partnerships Links record by its 'Id' (admin only). "
        "If 'id' is omitted, ALL records in the table are deleted."
    ),
)
@invalidates_cache(["get_partnerships_links"])
async def delete_partnerships_link(
    id: int | None = Query(
        default=None,
        description=(
            "Value of the 'Id' (autonumber) field of the record to delete. "
            "Omit to delete every record in the table."
        ),
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete Partnerships Links records.",
        )
    return await airtable_service.delete_partnerships_link(id)


# ═════════════════════════════════════════════════════════════════════
#   Policy Links endpoints
# ═════════════════════════════════════════════════════════════════════
@router.get(
    "/get_policy_links",
    response_model=list[PolicyLinkRecord],
    summary="List rows from the Policy Links table (Id, Text, URL).",
)
@airtable_cache(table="POLICY_LINKS_TABLE")
async def get_policy_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_policy_links(fields=fields)


@router.post(
    "/policy_links",
    response_model=PolicyLinkRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new Policy Links record (admin only).",
)
@invalidates_cache(["get_policy_links"])
async def create_policy_link(
    payload: PolicyLinkCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create Policy Links records.",
        )
    return await airtable_service.create_policy_link(payload)


@router.patch(
    "/policy_links",
    response_model=PolicyLinkRecord,
    summary=(
        "Update a Policy Links record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_policy_links"])
async def update_policy_link(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: PolicyLinkUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Policy Links records.",
        )
    return await airtable_service.update_policy_link(id, payload)


@router.delete(
    "/policy_links",
    summary="Delete a Policy Links record by its 'Id' (admin only).",
)
@invalidates_cache(["get_policy_links"])
async def delete_policy_link(
    id: int = Query(
        ...,
        description="Value of the 'Id' (autonumber) field of the record to delete.",
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete Policy Links records.",
        )
    return await airtable_service.delete_policy_link(id)


# ═════════════════════════════════════════════════════════════════════
#   Events Quick Links endpoints
# ═════════════════════════════════════════════════════════════════════
@router.get(
    "/get_events_quick_links",
    response_model=list[EventsQuickLinkRecord],
    summary=(
        "List rows from the Events Quick Links table "
        "(Id, Title, Anchor Text, Type, URL, Email)."
    ),
)
@airtable_cache(table="EVENTS_QUICK_LINKS_TABLE")
async def get_events_quick_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_events_quick_links(fields=fields)


@router.post(
    "/events_quick_links",
    response_model=EventsQuickLinkRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new Events Quick Links record (admin only).",
)
@invalidates_cache(["get_events_quick_links"])
async def create_events_quick_link(
    payload: EventsQuickLinkCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create Events Quick Links records.",
        )
    return await airtable_service.create_events_quick_link(payload)


@router.patch(
    "/events_quick_links",
    response_model=EventsQuickLinkRecord,
    summary=(
        "Update an Events Quick Links record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_events_quick_links"])
async def update_events_quick_link(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: EventsQuickLinkUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Events Quick Links records.",
        )
    return await airtable_service.update_events_quick_link(id, payload)


@router.delete(
    "/events_quick_links",
    summary="Delete an Events Quick Links record by its 'Id' (admin only).",
)
@invalidates_cache(["get_events_quick_links"])
async def delete_events_quick_link(
    id: int = Query(
        ...,
        description="Value of the 'Id' (autonumber) field of the record to delete.",
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete Events Quick Links records.",
        )
    return await airtable_service.delete_events_quick_link(id)


# ═════════════════════════════════════════════════════════════════════
#   Finance Quick Links endpoints
# ═════════════════════════════════════════════════════════════════════
@router.get(
    "/get_finance_quick_links",
    response_model=list[FinanceQuickLinkRecord],
    summary="List rows from the Finance Quick Links table (Id, Anchor Text, URL).",
)
@airtable_cache(table="FINANCE_QUICK_LINKS_TABLE")
async def get_finance_quick_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_finance_quick_links(fields=fields)


@router.post(
    "/finance_quick_links",
    response_model=FinanceQuickLinkRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new Finance Quick Links record (admin only).",
)
@invalidates_cache(["get_finance_quick_links"])
async def create_finance_quick_link(
    payload: FinanceQuickLinkCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create Finance Quick Links records.",
        )
    return await airtable_service.create_finance_quick_link(payload)


@router.patch(
    "/finance_quick_links",
    response_model=FinanceQuickLinkRecord,
    summary=(
        "Update a Finance Quick Links record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_finance_quick_links"])
async def update_finance_quick_link(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: FinanceQuickLinkUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Finance Quick Links records.",
        )
    return await airtable_service.update_finance_quick_link(id, payload)


@router.delete(
    "/finance_quick_links",
    summary="Delete a Finance Quick Links record by its 'Id' (admin only).",
)
@invalidates_cache(["get_finance_quick_links"])
async def delete_finance_quick_link(
    id: int = Query(
        ...,
        description="Value of the 'Id' (autonumber) field of the record to delete.",
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete Finance Quick Links records.",
        )
    return await airtable_service.delete_finance_quick_link(id)


# ═════════════════════════════════════════════════════════════════════
#   Comms Quick Links endpoints
# ═════════════════════════════════════════════════════════════════════
@router.get(
    "/get_comms_quick_links",
    response_model=list[CommsQuickLinkRecord],
    summary="List rows from the Comms Quick Links table (Id, Anchor Text, Type, URL, Email).",
)
@airtable_cache(table="COMMS_QUICK_LINKS_TABLE")
async def get_comms_quick_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_comms_quick_links(fields=fields)


@router.post(
    "/comms_quick_links",
    response_model=CommsQuickLinkRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new Comms Quick Links record (admin only).",
)
@invalidates_cache(["get_comms_quick_links"])
async def create_comms_quick_link(
    payload: CommsQuickLinkCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create Comms Quick Links records.",
        )
    return await airtable_service.create_comms_quick_link(payload)


@router.patch(
    "/comms_quick_links",
    response_model=CommsQuickLinkRecord,
    summary=(
        "Update a Comms Quick Links record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_comms_quick_links"])
async def update_comms_quick_link(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: CommsQuickLinkUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Comms Quick Links records.",
        )
    return await airtable_service.update_comms_quick_link(id, payload)


@router.delete(
    "/comms_quick_links",
    summary="Delete a Comms Quick Links record by its 'Id' (admin only).",
)
@invalidates_cache(["get_comms_quick_links"])
async def delete_comms_quick_link(
    id: int = Query(
        ...,
        description="Value of the 'Id' (autonumber) field of the record to delete.",
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete Comms Quick Links records.",
        )
    return await airtable_service.delete_comms_quick_link(id)


# ═════════════════════════════════════════════════════════════════════
#   HR Quick Links endpoints
# ═════════════════════════════════════════════════════════════════════
@router.get(
    "/get_hr_quick_links",
    response_model=list[HrQuickLinkRecord],
    summary="List rows from the HR Quick Links table (Id, Anchor Text, Type, URL, Email).",
)
@airtable_cache(table="HR_QUICK_LINKS_TABLE")
async def get_hr_quick_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_hr_quick_links(fields=fields)


@router.post(
    "/hr_quick_links",
    response_model=HrQuickLinkRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new HR Quick Links record (admin only).",
)
@invalidates_cache(["get_hr_quick_links"])
async def create_hr_quick_link(
    payload: HrQuickLinkCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create HR Quick Links records.",
        )
    return await airtable_service.create_hr_quick_link(payload)


@router.patch(
    "/hr_quick_links",
    response_model=HrQuickLinkRecord,
    summary=(
        "Update an HR Quick Links record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_hr_quick_links"])
async def update_hr_quick_link(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: HrQuickLinkUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit HR Quick Links records.",
        )
    return await airtable_service.update_hr_quick_link(id, payload)


@router.delete(
    "/hr_quick_links",
    summary="Delete an HR Quick Links record by its 'Id' (admin only).",
)
@invalidates_cache(["get_hr_quick_links"])
async def delete_hr_quick_link(
    id: int = Query(
        ...,
        description="Value of the 'Id' (autonumber) field of the record to delete.",
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete HR Quick Links records.",
        )
    return await airtable_service.delete_hr_quick_link(id)


# ═════════════════════════════════════════════════════════════════════
#   RenPhil Due Diligence Links endpoints
# ═════════════════════════════════════════════════════════════════════
@router.get(
    "/get_renphil_due_diligence_links",
    response_model=list[RenphilDueDiligenceLinkRecord],
    summary=(
        "List rows from the RenPhil Due Diligence Links table "
        "(Id, Anchor Text, URL)."
    ),
)
@airtable_cache(table="RENPHIL_DUE_DILIGENCE_LINKS_TABLE")
async def get_renphil_due_diligence_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_renphil_due_diligence_links(fields=fields)


@router.post(
    "/renphil_due_diligence_links",
    response_model=RenphilDueDiligenceLinkRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new RenPhil Due Diligence Links record (admin only).",
)
@invalidates_cache(["get_renphil_due_diligence_links"])
async def create_renphil_due_diligence_link(
    payload: RenphilDueDiligenceLinkCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Admin privileges required to create RenPhil Due Diligence Links records."
            ),
        )
    return await airtable_service.create_renphil_due_diligence_link(payload)


@router.patch(
    "/renphil_due_diligence_links",
    response_model=RenphilDueDiligenceLinkRecord,
    summary=(
        "Update a RenPhil Due Diligence Links record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_renphil_due_diligence_links"])
async def update_renphil_due_diligence_link(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: RenphilDueDiligenceLinkUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Admin privileges required to edit RenPhil Due Diligence Links records."
            ),
        )
    return await airtable_service.update_renphil_due_diligence_link(id, payload)


@router.delete(
    "/renphil_due_diligence_links",
    summary="Delete a RenPhil Due Diligence Links record by its 'Id' (admin only).",
)
@invalidates_cache(["get_renphil_due_diligence_links"])
async def delete_renphil_due_diligence_link(
    id: int = Query(
        ...,
        description="Value of the 'Id' (autonumber) field of the record to delete.",
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Admin privileges required to delete RenPhil Due Diligence Links records."
            ),
        )
    return await airtable_service.delete_renphil_due_diligence_link(id)


# ═════════════════════════════════════════════════════════════════════
#   Board Member List endpoints
# ═════════════════════════════════════════════════════════════════════
@router.get(
    "/get_board_members",
    response_model=list[BoardMemberRecord],
    summary=(
        "List rows from the Board Member List table "
        "(Id, Title, Full Name, Role, Organization, Contact, Entity, Tabs)."
    ),
)
@airtable_cache(table="BOARD_MEMBER_LIST_TABLE")
async def get_board_members(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_board_members(fields=fields)


@router.post(
    "/board_members",
    response_model=BoardMemberRecord,
    status_code=status.HTTP_201_CREATED,
    summary=(
        "Create a new Board Member List record (admin only). "
        "'full_name' and 'contact' are required; title, role, organization, "
        "entity, and tabs are optional."
    ),
)
@invalidates_cache(["get_board_members"])
async def create_board_member(
    payload: BoardMemberCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create Board Member List records.",
        )
    return await airtable_service.create_board_member(payload)


@router.patch(
    "/board_members",
    response_model=BoardMemberRecord,
    summary=(
        "Update a Board Member List record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_board_members"])
async def update_board_member(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: BoardMemberUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Board Member List records.",
        )
    return await airtable_service.update_board_member(id, payload)


@router.delete(
    "/board_members",
    summary="Delete a Board Member List record by its 'Id' (admin only).",
)
@invalidates_cache(["get_board_members"])
async def delete_board_member(
    id: int = Query(
        ...,
        description="Value of the 'Id' (autonumber) field of the record to delete.",
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete Board Member List records.",
        )
    return await airtable_service.delete_board_member(id)


# ═════════════════════════════════════════════════════════════════════
#   Organization Info endpoints
# ═════════════════════════════════════════════════════════════════════
@router.get(
    "/get_organization_info",
    response_model=list[OrganizationInfoRecord],
    summary=(
        "List rows from the Organization Info table "
        "(Id, Title, Content, Entity, Tabs)."
    ),
)
@airtable_cache(table="ORGANIZATION_INFO_TABLE")
async def get_organization_info(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_organization_info(fields=fields)


@router.post(
    "/organization_info",
    response_model=OrganizationInfoRecord,
    status_code=status.HTTP_201_CREATED,
    summary=(
        "Create a new Organization Info record (admin only). "
        "'title' and 'content' are required; 'entity' and 'tabs' are optional."
    ),
)
@invalidates_cache(["get_organization_info"])
async def create_organization_info(
    payload: OrganizationInfoCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create Organization Info records.",
        )
    return await airtable_service.create_organization_info(payload)


@router.patch(
    "/organization_info",
    response_model=OrganizationInfoRecord,
    summary=(
        "Update an Organization Info record identified by its 'Id' "
        "(admin only). Any subset of fields may be provided."
    ),
)
@invalidates_cache(["get_organization_info"])
async def update_organization_info(
    id: int = Query(..., description="Value of the 'Id' (autonumber) field."),
    payload: OrganizationInfoUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to edit Organization Info records.",
        )
    return await airtable_service.update_organization_info(id, payload)


@router.delete(
    "/organization_info",
    summary="Delete an Organization Info record by its 'Id' (admin only).",
)
@invalidates_cache(["get_organization_info"])
async def delete_organization_info(
    id: int = Query(
        ...,
        description="Value of the 'Id' (autonumber) field of the record to delete.",
    ),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete Organization Info records.",
        )
    return await airtable_service.delete_organization_info(id)


@router.get(
    "/onboarding",
    response_model=list[OnboardingLinkRecord],
    summary=(
        "List rows from the Onboarding table "
        "(Document, Document URL, Notes)."
    ),
)
@airtable_cache(table="ONBOARDING_TABLE")
async def get_onboarding_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_onboarding_links(fields=fields)


@router.get(
    "/onboarding_calls",
    response_model=list[OnboardingCallRecord],
    summary="List rows from the Onboarding Calls table (Date, Notes).",
)
@airtable_cache(table="ONBOARDING_CALLS_TABLE")
async def get_onboarding_calls(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_onboarding_calls(fields=fields)


# ══════════════════════════════════════════════════════════════════════
#   Quick Links endpoints
# ══════════════════════════════════════════════════════════════════════
@router.get(
    "/quick_links",
    response_model=list[QuickLinkRecord],
    summary="List rows from the Quick Links table.",
)
@airtable_cache(table="QUICK_LINKS_TABLE")
async def get_quick_links(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_quick_links(fields=fields)


@router.post(
    "/quick_links",
    response_model=QuickLinkRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new Quick Link (admin only)",
)
@invalidates_cache(["get_quick_links"])
async def create_quick_link(
    payload: QuickLinkCreate,
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create a quick link.",
        )
    return await airtable_service.create_quick_link(payload)


@router.patch(
    "/quick_links/{quick_link_id}",
    response_model=QuickLinkRecord,
    summary="Update a Quick Link by its Id (admin only)",
)
@invalidates_cache(["get_quick_links"])
async def update_quick_link(
    payload: QuickLinkUpdate,
    quick_link_id: int = Path(..., description="Value of the 'Id' (Autonumber) field."),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to update a quick link.",
        )
    return await airtable_service.update_quick_link(quick_link_id, payload)


@router.delete(
    "/quick_links/{quick_link_id}",
    summary="Delete a Quick Link by its Id (admin only)",
)
@invalidates_cache(["get_quick_links"])
async def delete_quick_link(
    quick_link_id: int = Path(..., description="Value of the 'Id' (Autonumber) field."),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete a quick link.",
        )
    return await airtable_service.delete_quick_link(quick_link_id)


# ══════════════════════════════════════════════════════════════════════
#   Quick Actions endpoints
# ══════════════════════════════════════════════════════════════════════
@router.get(
    "/quick_actions",
    response_model=list[QuickActionRecord],
    summary="List rows from the Quick Actions table (Id, Action).",
)
@airtable_cache(table="QUICK_ACTIONS_TABLE")
async def get_quick_actions(
    fields: list[str] | None = Query(default=None, description=_FIELDS_DESC),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_quick_actions(fields=fields)


@router.post(
    "/quick_actions",
    response_model=QuickActionRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new Quick Action from an 'Action' value (admin only)",
)
@invalidates_cache(["get_quick_actions", "get_quick_links"])
async def create_quick_action(
    payload: QuickActionCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to create a quick action.",
        )
    return await airtable_service.create_quick_action(payload)


@router.patch(
    "/quick_actions/{quick_action_id}",
    response_model=QuickActionRecord,
    summary="Update a Quick Action's 'Action' text by its Id (admin only)",
)
@invalidates_cache(["get_quick_actions", "get_quick_links"])
async def update_quick_action(
    payload: QuickActionUpdate,
    quick_action_id: int = Path(..., description="Value of the 'Id' (Autonumber) field."),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to update a quick action.",
        )
    return await airtable_service.update_quick_action(quick_action_id, payload)


@router.delete(
    "/quick_actions/{quick_action_id}",
    summary="Delete a Quick Action by its Id (admin only)",
)
@invalidates_cache(["get_quick_actions", "get_quick_links"])
async def delete_quick_action(
    quick_action_id: int = Path(..., description="Value of the 'Id' (Autonumber) field."),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete a quick action.",
        )
    return await airtable_service.delete_quick_action(quick_action_id)


# ══════════════════════════════════════════════════════════════════════
#   Announcements endpoints
# ══════════════════════════════════════════════════════════════════════
@router.post(
    "/announcements",
    response_model=AnnouncementRecord,
    summary="Create a new announcement (Status defaults to 'Drafted')",
)
@invalidates_cache(["list_announcements", "get_announcement_categories", "list_announcements_by_author"])
async def create_announcement(
    payload: AnnouncementCreate = Body(...),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.create_announcement(payload)


@router.post(
    "/feedbacks",
    response_model=FeedbackRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a new feedback (Date & Time set server-side)",
)
async def create_feedback(
    request: Request,
    response: Response,
    current: CurrentHubUser = Depends(get_current_hub_user),
):
    from app.routers.hub_feedback import PRIVATE, submit_legacy_feedback
    response.headers.update(PRIVATE)
    return await submit_legacy_feedback(request, current)


@router.patch(
    "/announcements/{announcement_id}",
    response_model=AnnouncementRecord,
    summary="Update one or more fields on an announcement by its Announcement Id",
)
@invalidates_cache(["list_announcements", "get_announcement_categories", "list_announcements_by_author"])
async def update_announcement(
    announcement_id: int = Path(..., description="Value of the 'Announcement Id' (Autonumber) field."),
    payload: AnnouncementUpdate = Body(...),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.update_announcement(announcement_id, payload)


# Dependency form — enforces the admin check for ``?all=true`` BEFORE the
# cache layer, so a non-admin can never receive a cached full-list response.
async def _list_announcements_authz(
    all: bool = Query(default=False),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> None:
    if all and not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to list all announcements.",
        )


@router.get(
    "/announcements",
    response_model=list[AnnouncementRecord],
    dependencies=[Depends(_list_announcements_authz)],
    summary="List announcements (published only by default; admins may list all)",
)
@airtable_cache(table="ANNOUNCEMENTS_TABLE")
async def list_announcements(
    all: bool = Query(
        default=False,
        description=(
            "If true, return ALL announcements (any Status). Requires the "
            "authenticated user to be an admin. If false (default), only "
            "announcements with Status='Published' are returned."
        ),
    ),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if all:
        return await airtable_service.list_announcements(published_only=False)
    return await airtable_service.list_announcements(published_only=True)


@router.get(
    "/announcements/get_categories",
    response_model=list[str],
    summary="Unique Category values used across announcements",
)
@airtable_cache(table="ANNOUNCEMENTS_TABLE")
async def get_announcement_categories(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_announcement_categories()


@router.get(
    "/announcements/by-author/{author_email}",
    response_model=list[AnnouncementRecord],
    summary="List announcements authored by a specific email",
)
@airtable_cache(table="ANNOUNCEMENTS_TABLE")
async def list_announcements_by_author(
    author_email: str = Path(..., description="Author email to filter by."),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.list_announcements_by_author(author_email)


@router.delete(
    "/announcements/{announcement_id}",
    summary="Delete an announcement by its Id (admin only)",
)
@invalidates_cache(["list_announcements", "get_announcement_categories", "list_announcements_by_author"])
async def delete_announcement(
    announcement_id: int = Path(..., description="Value of the 'Id' (Autonumber) field."),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required to delete an announcement.",
        )
    return await airtable_service.delete_announcement(announcement_id)


# ══════════════════════════════════════════════════════════════════════
#   Access Control endpoints
# ══════════════════════════════════════════════════════════════════════
_ADMIN_REQUIRED_DETAIL = "Admin privileges required to manage access control."


def _require_admin(db: Session, current: CurrentHubUser) -> None:
    if not is_hub_admin(db, current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_ADMIN_REQUIRED_DETAIL,
        )


# Dependency form — runs BEFORE the cache layer so cached responses can never
# be served to a non-admin.
async def _require_admin_dep(
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> None:
    _require_admin(db, current)


@router.get(
    "/access-control/team-emails",
    response_model=list[str],
    summary="Unique Work Email values from the Teams table",
)
@airtable_cache(table="TEAMS_TABLE")
async def get_team_emails(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_unique_team_emails()


@router.get(
    "/access-control/roles",
    response_model=list[Role],
    summary="Roles from the Roles table with their resolved Permissions",
)
@airtable_cache(table="ROLES_TABLE")
async def get_roles(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_unique_roles()


@router.get(
    "/access-control/permissions",
    response_model=list[Permission],
    summary="Permissions from the Permissions table (id + Permission Name + Description)",
)
@airtable_cache(table="PERMISSIONS_TABLE")
async def get_permissions(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.get_unique_permissions()


@router.post(
    "/access-control/roles",
    response_model=Role,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new Role (admin only)",
)
@invalidates_cache(["get_roles"])
async def create_role(
    payload: RoleCreate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service.create_role(payload)


@router.patch(
    "/access-control/roles/{role_id}",
    response_model=Role,
    summary="Update a Role: name, scope, and/or permissions (admin only)",
)
@invalidates_cache(["get_roles"])
async def update_role(
    role_id: str = Path(..., description="Role record id."),
    payload: RoleUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service.update_role(role_id, payload)


@router.delete(
    "/access-control/roles/{role_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a Role (admin only)",
)
@invalidates_cache(["get_roles"])
async def delete_role(
    role_id: str = Path(..., description="Role record id."),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    await airtable_service.delete_role(role_id)
    return None


# ═══════════════════════════════════════════════════════════════════
#   Admin record updates for typed data tables
# ═══════════════════════════════════════════════════════════════════
#
# Each endpoint takes:
#   * Path  : the Airtable record id (e.g. "rec...")
#   * Body  : { "fields": { "<Airtable Field Name>": value, ... } }
#
# Keys in ``fields`` are the exact Airtable column names (which match the
# alias of the corresponding attribute on the typed record model).
# Values follow Airtable's own JSON shape (string, number, bool, list of
# strings for multi-select / linked-record fields, etc.). ``typecast``
# is enabled server-side so single/multi-select values can be sent as
# plain strings.
#
# Returns the refreshed record using the same model as the matching GET.

@router.patch(
    "/funds_and_subprograms/{record_id}",
    response_model=MasterListFundsAndSubprogramsRecord,
    summary="Update a Master List fund/subprogram record (admin only)",
)
@invalidates_cache([
    "get_funds_and_subprograms",
    "get_active_programs_count",
    "get_active_programs",
    "get_program_names",
    "get_onboarding_checklist",
    "get_awarded_opportunities",
    "get_funds_progs_monthly_checkin",
    "get_funds_progs_monthly_checkin_count",
    "get_funds_progs_status_distribution",
    "get_reports_with_followups",
    "get_recent_complete_reports",
    "get_archived_reports_by_program",
    "get_distinct_fellows_count",
    "get_distinct_fellows",
])
async def update_funds_and_subprograms_record(
    record_id: str = Path(..., description="Airtable record id."),
    payload: RecordFieldsUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service._update_typed_record(
        airtable_service._master_list_table(),
        record_id,
        payload.fields,
        MasterListFundsAndSubprogramsRecord,
    )


@router.patch(
    "/glossary/{record_id}",
    response_model=GlossaryRecord,
    summary="Update a Glossary record (admin only)",
)
@invalidates_cache(["get_glossary_data"])
async def update_glossary_record(
    record_id: str = Path(..., description="Airtable record id."),
    payload: RecordFieldsUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service._update_typed_record(
        airtable_service._glossary_table(),
        record_id,
        payload.fields,
        GlossaryRecord,
    )


@router.patch(
    "/org_friends/{record_id}",
    response_model=OrgFriendsRecord,
    summary="Update an Org Friends record (admin only)",
)
@invalidates_cache(["get_org_friends"])
async def update_org_friends_record(
    record_id: str = Path(..., description="Airtable record id."),
    payload: RecordFieldsUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service._update_typed_record(
        airtable_service._org_friends_table(),
        record_id,
        payload.fields,
        OrgFriendsRecord,
    )


@router.patch(
    "/funders/{record_id}",
    response_model=FundersRecord,
    summary="Update a Funders record (admin only)",
)
@invalidates_cache(["get_funders"])
async def update_funders_record(
    record_id: str = Path(..., description="Airtable record id."),
    payload: RecordFieldsUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service._update_typed_record(
        airtable_service._funders_table(),
        record_id,
        payload.fields,
        FundersRecord,
    )


@router.patch(
    "/monthly_checkin/{record_id}",
    response_model=MonthlyCheckinRecord,
    summary="Update a Funds & Programs Monthly Check-In record (admin only)",
)
@invalidates_cache([
    "get_funds_progs_monthly_checkin",
    "get_funds_progs_monthly_checkin_count",
    "get_funds_progs_status_distribution",
    "get_reports_with_followups",
    "get_recent_complete_reports",
    "get_archived_reports_by_program",
    "get_status_values",
    "get_reporting_leads",
])
async def update_monthly_checkin_record(
    record_id: str = Path(..., description="Airtable record id."),
    payload: RecordFieldsUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service._update_typed_record(
        airtable_service._monthly_checkin_table(),
        record_id,
        payload.fields,
        MonthlyCheckinRecord,
    )


@router.patch(
    "/checkin_reporting_periods/{record_id}",
    response_model=CheckinReportingPeriodRecord,
    summary="Update a Check-In Reporting Period record (admin only)",
)
@invalidates_cache(["get_checkin_reporting_periods", "get_unique_checkin_reporting_periods"])
async def update_checkin_reporting_period_record(
    record_id: str = Path(..., description="Airtable record id."),
    payload: RecordFieldsUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service._update_typed_record(
        airtable_service._checkin_periods_table(),
        record_id,
        payload.fields,
        CheckinReportingPeriodRecord,
        id_key="record_id",
    )


@router.patch(
    "/shareable_docs/{record_id}",
    response_model=ShareableDocsRecord,
    summary="Update a Shareable Docs record (admin only)",
)
@invalidates_cache(["get_shareable_docs"])
async def update_shareable_docs_record(
    record_id: str = Path(..., description="Airtable record id."),
    payload: RecordFieldsUpdate = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    _require_admin(db, current)
    return await airtable_service._update_typed_record(
        airtable_service._shareable_docs_table(),
        record_id,
        payload.fields,
        ShareableDocsRecord,
    )


# ═══════════════════════════════════════════════════════════════════
#   Tickets endpoints
# ═══════════════════════════════════════════════════════════════════
@router.get(
    "/tickets",
    response_model=list[TicketRecord],
    summary="List all tickets",
)
@airtable_cache(table="TICKETS_TABLE")
async def list_tickets(
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.list_tickets()


@router.get(
    "/tickets/by-assignee/{assignee_email}",
    response_model=list[TicketRecord],
    summary="List tickets assigned to a specific assignee email",
)
@airtable_cache(table="TICKETS_TABLE")
async def list_tickets_by_assignee(
    assignee_email: str = Path(..., description="Assignee email to filter by."),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.list_tickets_by_assignee(assignee_email)


@router.post(
    "/tickets",
    response_model=TicketRecord,
    summary="Create a new ticket",
)
@invalidates_cache(["list_tickets", "list_tickets_by_assignee"])
async def create_ticket(
    payload: TicketCreate = Body(...),
    _user: UserInfo = Depends(get_current_user),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    return await airtable_service.create_ticket(payload)


# @router.post(
#     "/tickets/webhook/slack",
#     response_model=TicketRecord,
#     summary=(
#         "Webhook: create a ticket from Slack. Source is forced to 'Slack' "
#         "and Created Date is set server-side; Status is left empty so "
#         "Airtable applies its default ('Open')."
#     ),
# )
# async def slack_ticket_webhook(
#     payload: SlackTicketWebhookPayload = Body(...),
#     x_webhook_secret: str | None = Header(
#         default=None,
#         alias="X-Webhook-Secret",
#         description=(
#             "Shared secret. Required when SLACK_WEBHOOK_SECRET is "
#             "configured on the server."
#         ),
#     ),
#     airtable_service: AirtableService = Depends(get_airtable_service),
# ):
#     expected = get_settings().SLACK_WEBHOOK_SECRET
#     if expected:
#         if not x_webhook_secret or x_webhook_secret != expected:
#             raise HTTPException(
#                 status_code=status.HTTP_401_UNAUTHORIZED,
#                 detail="Invalid or missing webhook secret.",
#             )
#     return await airtable_service.create_ticket_from_slack(payload)


# ── Slack ``/tickets`` slash-command webhook ───────────────────────────


async def _llm_extract_ticket_fields(
    text: str, gemini_service: GeminiService
) -> dict[str, str | None]:
    """Run Gemini against the ticket-parsing prompt.

    Returns a dict shaped like:
        {
          "title": str | None,
          "description": str | None,
          "assignee":  str | None,    # mapped from prompt's ``assignee_email``
          "due_date":  str | None,    # ISO YYYY-MM-DD when present
        }
    """
    try:
        parsed = await gemini_service.extract_ticket_fields(text)
    except HTTPException:
        # Re-raise so the background task surfaces a useful error to the
        # Slack user via the failure branch in ``_process_slack_ticket``.
        raise
    except Exception:
        logger.exception("Gemini ticket extraction failed unexpectedly.")
        raise

    return {
        "title": parsed.get("title"),
        "description": parsed.get("description"),
        "assignee": parsed.get("assignee_email"),
        "assignee_full_name": parsed.get("assignee_full_name"),
        "due_date": parsed.get("due_date"),
    }


def _resolve_assignee_email(
    extracted: dict[str, str | None], org_domain: str | None
) -> str | None:
    """Resolve the assignee email from the LLM extraction result.

    Preference order:
      1. ``assignee`` (from ``assignee_email`` in the prompt) used as-is.
      2. ``assignee_full_name`` converted to ``first.last.…@<ORG_DOMAIN>``
         (lower-cased, whitespace collapsed). Requires ``org_domain``.
      3. ``None`` if neither is available (or domain missing when needed).
    """
    email = (extracted.get("assignee") or "").strip()
    if email:
        return email

    full_name = (extracted.get("assignee_full_name") or "").strip()
    if not full_name or not org_domain:
        return None

    parts = [p for p in full_name.split() if p]
    if not parts:
        return None
    local = ".".join(parts).lower()
    return f"{local}@{org_domain}"


async def _process_slack_ticket(
    text: str,
    user_id: str,
    user_name: str,
    response_url: str,
    airtable_service: AirtableService,
    gemini_service: GeminiService,
) -> None:
    """Background task triggered by the Slack ``/tickets`` slash command.

    1. Build ``assigned_by`` from ``user_name`` + ``ORG_DOMAIN``.
    2. Run the LLM to extract ticket fields from ``text``.
    3. If both title AND description are missing, abort with a hint to the user.
    4. Otherwise, resolve the assignee email (from the LLM's ``assignee_email``
       or from the ``assignee_full_name`` joined with dots + ORG_DOMAIN) and
       create the ticket with whatever fields are available.
    """
    try:
        # ── Step 1: Build ``assigned_by`` from user_name + ORG_DOMAIN ────────
        settings = get_settings()
        if not settings.ORG_DOMAIN:
            logger.error(
                "Slack /tickets: ORG_DOMAIN is not configured; cannot build assigned_by email."
            )
            await post_to_response_url(
                response_url,
                "❌ Ticket creation is misconfigured (missing organization domain). "
                "Please contact an administrator.",
            )
            return

        if not user_name:
            logger.warning(
                "Slack /tickets: missing user_name in Slack payload (slack_user=%s).",
                user_id,
            )
            await post_to_response_url(
                response_url,
                "❌ Could not determine your Slack username. Please try again.",
            )
            return

        assigned_by_email = f"{user_name}@{settings.ORG_DOMAIN}"
        logger.info(
            "Slack /tickets: built assigned_by (slack_user=%s, user_name=%s, email=%s)",
            user_id,
            user_name,
            assigned_by_email,
        )

        # ── Step 2: LLM extraction ───────────────────────────────────
        logger.info(
            "Slack /tickets: starting LLM extraction (slack_user=%s, text_len=%d)",
            user_id,
            len(text or ""),
        )
        extracted = await _llm_extract_ticket_fields(text, gemini_service)
        logger.debug(
            "Slack /tickets: LLM extraction result (slack_user=%s): %s",
            user_id,
            {k: extracted.get(k) for k in (
                "title",
                "description",
                "assignee",
                "assignee_full_name",
                "due_date",
            )},
        )

        # ── Step 3: Require at least a title or a description ───────────
        title = extracted.get("title")
        description = extracted.get("description")
        if not title and not description:
            logger.warning(
                "Slack /tickets: LLM produced neither title nor description "
                "(slack_user=%s) — prompting retry.",
                user_id,
            )
            await post_to_response_url(
                response_url,
                (
                    "⚠️ I could not find a *title* or *description* for the ticket.\n\n"
                    "Please try again with at least one of them, for example:\n"
                    "```/tickets Fix login bug — users can't log in on mobile, "
                    "assign to John Doe, due 2026-06-01```"
                ),
            )
            return

        # ── Step 4: Resolve the assignee email ──────────────────────────
        assignee_email = _resolve_assignee_email(extracted, settings.ORG_DOMAIN)
        logger.info(
            "Slack /tickets: resolved assignee (slack_user=%s, assignee=%s)",
            user_id,
            assignee_email,
        )

        # ── Step 5: Create the ticket with the available fields ─────────
        logger.info(
            "Slack /tickets: creating ticket (slack_user=%s, assignee=%s, "
            "assigned_by=%s, has_title=%s, has_description=%s)",
            user_id,
            assignee_email,
            assigned_by_email,
            bool(title),
            bool(description),
        )
        ticket = await airtable_service.create_ticket_partial(
            source="Slack",
            assigned_by=assigned_by_email,
            title=title,
            description=description,
            assignee=assignee_email,
            due_date=extracted.get("due_date"),
        )
        logger.info(
            "Slack /tickets: ticket created (slack_user=%s, airtable_id=%s, ticket_id=%s)",
            user_id,
            getattr(ticket, "id", None),
            getattr(ticket, "ticket_id", None),
        )

        # ── Step 6: Confirm to the user ─────────────────────────────────
        if assignee_email:
            confirmation = f"✅ Ticket assigned to *{assignee_email}* successfully."
        else:
            confirmation = "✅ Ticket created successfully (no assignee detected)."
        await post_to_response_url(response_url, confirmation)

    except Exception as exc:  # noqa: BLE001
        logger.exception(
            "Slack /tickets: failed to process command (slack_user=%s)", user_id
        )
        await post_to_response_url(
            response_url,
            (
                "❌ Something went wrong while creating your ticket. "
                f"Please try again.\n_Error: {exc}_"
            ),
        )


@router.post(
    "/tickets/webhook/slack",
    summary="Slash-command webhook: receives the /tickets command from Slack.",
)
@invalidates_cache(["list_tickets", "list_tickets_by_assignee"])
async def slack_ticket_webhook(
    request: Request,
    airtable_service: AirtableService = Depends(get_airtable_service),
    gemini_service: GeminiService = Depends(get_gemini_service),
):
    """Entry point for the Slack ``/tickets`` slash command.

    Verifies the Slack signature, enforces the allowed-channel restriction,
    schedules a background task to run the LLM extraction and create the
    ticket, and immediately returns an ephemeral acknowledgement so Slack
    does not time out (the 3-second limit).
    """
    settings = get_settings()

    # ── Step 1: Read the raw body and verify the Slack signature ────────
    # We must read the raw body BEFORE parsing the form, because the
    # signature is computed over the exact bytes Slack sent. We then parse
    # the form ourselves from those bytes so the stream is only consumed once.
    body = await request.body()
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
    signature = request.headers.get("X-Slack-Signature", "")

    if not settings.SLACK_SIGNING_SECRET:
        logger.error(
            "Slack /tickets: SLACK_SIGNING_SECRET is not configured; rejecting request."
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Slack signature.",
        )

    if not verify_slack_signature(
        signing_secret=settings.SLACK_SIGNING_SECRET,
        request_body=body,
        timestamp=timestamp,
        signature=signature,
    ):
        logger.warning("Slack /tickets: signature verification failed.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Slack signature.",
        )

    # ── Step 2: Parse the urlencoded form payload from the raw body ─────
    form = parse_qs(body.decode("utf-8"))

    def _field(name: str) -> str:
        values = form.get(name) or []
        return values[0] if values else ""

    text = _field("text")
    user_id = _field("user_id")
    user_name = _field("user_name")
    channel_id = _field("channel_id")
    response_url = _field("response_url")

    logger.info(
        "Slack /tickets webhook received (slack_user=%s, user_name=%s, channel_id=%s)",
        user_id,
        user_name,
        channel_id,
    )

    # ── Step 3: Enforce channel restriction ─────────────────────────────
    allowed_channel = settings.SLACK_TICKETS_ALLOWED_CHANNEL_ID
    if allowed_channel and channel_id != allowed_channel:
        # Silently drop the request: do NOT post anything back to Slack.
        # We only record it server-side for observability.
        logger.warning(
            "Slack /tickets: command invoked from disallowed channel "
            "(slack_user=%s, channel_id=%s, allowed_channel=%s) — ignored.",
            user_id,
            channel_id,
            allowed_channel,
        )
        return None

    # ── Step 4: Respond immediately to avoid the 3-second timeout ──────────
    logger.info(
        "Slack /tickets: scheduling background processing (slack_user=%s, channel_id=%s)",
        user_id,
        channel_id,
    )
    asyncio.create_task(
        _process_slack_ticket(
            text=text,
            user_id=user_id,
            user_name=user_name,
            response_url=response_url,
            airtable_service=airtable_service,
            gemini_service=gemini_service,
        )
    )

    return {
        "response_type": "ephemeral",
        "text": "⏳ Creating the ticket...",
    }


async def _process_email_ticket(
    assigned_by_raw: str,
    email_content: str,
    airtable_service: AirtableService,
    gemini_service: GeminiService,
) -> None:
    """Background task triggered by the email-based ticket-assignment webhook.

    1. Normalize ``assigned_by`` (strip "Name <email>" wrapper if present).
    2. Run the LLM to extract ticket fields from ``email_content``.
    3. If both ``title`` AND ``description`` are missing, drop the ticket
       (we need at least one of them). Otherwise create with whatever the
       LLM returned plus the resolved ``assigned_by``.
    """
    try:
        # ── Step 1: Normalize assigned_by ───────────────────────────────
        _, parsed_email = parseaddr(assigned_by_raw or "")
        assigned_by_email = (parsed_email or assigned_by_raw or "").strip()
        if not assigned_by_email:
            logger.warning(
                "Email /tickets: missing assigned_by in payload; aborting."
            )
            return
        logger.info(
            "Email /tickets: resolved assigned_by (raw=%r, email=%s)",
            assigned_by_raw,
            assigned_by_email,
        )

        # ── Step 2: LLM extraction ──────────────────────────────────────
        logger.info(
            "Email /tickets: starting LLM extraction (assigned_by=%s, content_len=%d)",
            assigned_by_email,
            len(email_content or ""),
        )
        extracted = await _llm_extract_ticket_fields(
            email_content or "", gemini_service
        )
        logger.debug(
            "Email /tickets: LLM extraction result (assigned_by=%s): %s",
            assigned_by_email,
            {k: extracted.get(k) for k in (
                "title",
                "description",
                "assignee",
                "assignee_full_name",
                "due_date",
            )},
        )

        # ── Step 3: Require at least a title or a description ───────────
        title = extracted.get("title")
        description = extracted.get("description")
        if not title and not description:
            logger.warning(
                "Email /tickets: LLM produced neither title nor description "
                "(assigned_by=%s) — skipping ticket creation.",
                assigned_by_email,
            )
            return

        # ── Step 4: Resolve the assignee email ──────────────────────────
        settings = get_settings()
        assignee_email = _resolve_assignee_email(extracted, settings.ORG_DOMAIN)
        logger.info(
            "Email /tickets: resolved assignee (assigned_by=%s, assignee=%s)",
            assigned_by_email,
            assignee_email,
        )

        # ── Step 5: Create the ticket ───────────────────────────────────
        logger.info(
            "Email /tickets: creating ticket (assigned_by=%s, assignee=%s, "
            "has_title=%s, has_description=%s)",
            assigned_by_email,
            assignee_email,
            bool(title),
            bool(description),
        )
        ticket = await airtable_service.create_ticket_from_email(
            assigned_by=assigned_by_email,
            title=title,
            description=description,
            assignee=assignee_email,
            due_date=extracted.get("due_date"),
        )
        logger.info(
            "Email /tickets: ticket created (assigned_by=%s, airtable_id=%s, ticket_id=%s)",
            assigned_by_email,
            getattr(ticket, "id", None),
            getattr(ticket, "ticket_id", None),
        )

    except Exception:  # noqa: BLE001
        logger.exception(
            "Email /tickets: failed to process email ticket (assigned_by=%r)",
            assigned_by_raw,
        )


@router.post(
    "/tickets/webhook/email",
    summary="Webhook: create a ticket from an email-based assignment.",
)
@invalidates_cache(["list_tickets", "list_tickets_by_assignee"])
async def email_ticket_webhook(
    payload: EmailTicketWebhookPayload = Body(...),
    airtable_service: AirtableService = Depends(get_airtable_service),
    gemini_service: GeminiService = Depends(get_gemini_service),
):
    """Entry point for the email-based ticket-assignment integration.

    The caller (e.g. a Google Apps Script Gmail forwarder) posts the raw
    email payload here. The handler immediately schedules a background
    task to run the LLM extraction and create the ticket, and returns
    202 so the caller does not block on Airtable/LLM latency.

    ``payload.source`` is informational and intentionally unused.
    """
    logger.info(
        "Email /tickets webhook received (assigned_by=%r, received_by=%r, source=%r, content_len=%d)",
        payload.assigned_by,
        payload.received_by,
        payload.source,
        len(payload.email_content or ""),
    )

    asyncio.create_task(
        _process_email_ticket(
            assigned_by_raw=payload.assigned_by,
            email_content=payload.email_content,
            airtable_service=airtable_service,
            gemini_service=gemini_service,
        )
    )

    return {"status": "accepted"}


def _ticket_field_email(record: dict, field: str) -> str | None:
    value = (record.get("fields", {}) or {}).get(field)
    if not value:
        return None
    return str(value).strip().lower()


def _is_ticket_owner(record: dict, email: str) -> bool:
    """Return True if ``email`` matches the ticket's 'Assigned By' field."""
    if not email:
        return False
    owner = _ticket_field_email(record, "Assigned By")
    return owner is not None and owner == email.strip().lower()


def _is_ticket_assignee(record: dict, email: str) -> bool:
    """Return True if ``email`` matches the ticket's 'Assignee' field."""
    if not email:
        return False
    assignee = _ticket_field_email(record, "Assignee")
    return assignee is not None and assignee == email.strip().lower()


@router.patch(
    "/tickets/{ticket_id}",
    response_model=TicketRecord,
    summary=(
        "Update a ticket (admins or the original creator may edit any field; "
        "the assignee may edit only the Status)"
    ),
)
@invalidates_cache(["list_tickets", "list_tickets_by_assignee"])
async def update_ticket(
    ticket_id: int = Path(..., description="Value of the 'Id' (Autonumber) field."),
    payload: TicketUpdate = Body(...),
    user: UserInfo = Depends(get_current_user),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    existing = await airtable_service.get_ticket_by_id(ticket_id)
    is_admin = is_hub_admin(db, current)
    is_owner = _is_ticket_owner(existing, user.email)
    is_assignee = _is_ticket_assignee(existing, user.email)

    if not (is_admin or is_owner or is_assignee):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Only admins, the user who created the ticket (Assigned By), "
                "or the assignee may update it."
            ),
        )

    # Assignee-only callers (not admin and not the creator) may edit
    # only 'status' and/or 'comments'.
    if not (is_admin or is_owner):
        provided = set(payload.model_fields_set)
        assignee_editable = {"status", "comments"}
        if provided - assignee_editable:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "The assignee may only update the 'status' and/or "
                    "'comments' fields."
                ),
            )
        if not (provided & assignee_editable):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "The assignee must provide at least one of 'status' "
                    "or 'comments' to update."
                ),
            )

    return await airtable_service.update_ticket(
        ticket_id,
        payload,
        updated_by_email=user.email,
        existing=existing,
    )


@router.delete(
    "/tickets/{ticket_id}",
    summary="Delete a ticket (admins or the original creator only)",
)
@invalidates_cache(["list_tickets", "list_tickets_by_assignee"])
async def delete_ticket(
    ticket_id: int = Path(..., description="Value of the 'Id' (Autonumber) field."),
    user: UserInfo = Depends(get_current_user),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
    airtable_service: AirtableService = Depends(get_airtable_service),
):
    existing = await airtable_service.get_ticket_by_id(ticket_id)
    is_admin = is_hub_admin(db, current)
    if not (is_admin or _is_ticket_owner(existing, user.email)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Only admins or the user who created the ticket "
                "(Assigned By) may delete it."
            ),
        )
    return await airtable_service.delete_ticket(ticket_id, existing=existing)


# ══════════════════════════════════════════════════════════════════════
#   Users endpoints
# ══════════════════════════════════════════════════════════════════════
# Fields a non-admin user is permitted to update on their own record.
_USER_SELF_EDITABLE_FIELDS = {"dob", "home_address", "personal_email"}


@router.get(
    "/users/by-email/{work_email}",
    response_model=UserRecord,
    summary="Get a user by Work Email",
)
@airtable_cache(table="USERS_TABLE")
async def get_user_by_email(
    work_email: str = Path(..., description="Work Email of the user to fetch."),
    _user: UserInfo = Depends(get_current_user),
    db: Session = Depends(get_db_v2),
):
    return await asyncio.to_thread(
        user_db_service.get_user_by_work_email, db, work_email
    )


@router.patch(
    "/users/{work_email}",
    response_model=UserRecord,
    summary=(
        "Update a user by Work Email. Admins may update any field; "
        "the user themselves may only update DOB, Home Address, and "
        "Personal Email."
    ),
)
@invalidates_cache([
    "get_user_by_email",
    "get_distinct_fellows_count",
    "get_distinct_fellows",
    "get_team_size",
    "get_team_members",
    "get_airtable_user_id",
])
async def update_user_by_email(
    work_email: str = Path(..., description="Work Email of the user to update."),
    payload: UserUpdate = Body(...),
    user: UserInfo = Depends(get_current_user),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
):
    is_admin = is_hub_admin(db, current)
    is_self = (user.email or "").strip().lower() == (work_email or "").strip().lower()

    if not (is_admin or is_self):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins or the user themselves may update this record.",
        )

    provided = set(payload.model_fields_set)
    if not provided:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one field must be provided to update.",
        )

    if not is_admin:
        disallowed = provided - _USER_SELF_EDITABLE_FIELDS
        if disallowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "You may only update the following fields: "
                    f"{sorted(_USER_SELF_EDITABLE_FIELDS)}. "
                    f"Disallowed fields: {sorted(disallowed)}."
                ),
            )

    return await asyncio.to_thread(
        user_db_service.update_user_by_work_email, db, work_email, payload
    )


