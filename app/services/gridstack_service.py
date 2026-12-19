"""
Phase 3 v2 service layer: CRUD + GridCanvasContent<->rows translation for the
normalized tabs/gridstacks/components/page_content schema (app.db_v2).

Every function here mirrors a same-named function in tab_service.py, but the
response shapes match exactly (TabSummaryResponse / TabWorkspaceResponse /
PageContentWorkspaceResponse) so the v2 router can reuse the v1 Pydantic
schemas unchanged, and so the frontend needs no new data model for v2 tabs.

A "tab" the frontend addresses via documentId is either a TabV2 (root) or a
nested GridstackV2 (sub-tab) — both have their own document_id, and every
lookup here goes through GridstackV2.document_id (a root's own gridstack row
carries the same document_id as its TabV2, see create_tab_v2).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from uuid import uuid4
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.config import get_settings
from app.db_v2.models.tab import TabV2
from app.db_v2.models.gridstack import GridstackV2
from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2
from app.db_v2.models.nav_tab import NavTabV2

from app.services.access_visibility_service import (
    AccessDeniedError,
    NodeNotViewableError,
    ViewerAccess,
    refreshed_viewer_access,
    require_edit,
    require_force_allowed,
    resolve_gridstack_node,
    resolve_gridstack_parent_node,
)
from app.services.tab_service import DEFAULT_ACCESS_CONTROL
from app.services.content_link_registry import (
    mark_component_links_deleted,
    mark_components_acl_refresh,
    sync_component_links,
)
from app.services.task_flow_service import assert_no_linked_flows
from app.services.task_manager_service import assert_no_linked_tasks
from app.helpers import airtable_field_ids as field_ids
from app.helpers import secret_box


# ---------------------------------------------------------
# Constants shared with tab_service.py's validation rules
# ---------------------------------------------------------

MAX_TITLE_LENGTH = 255
MAX_DOCUMENT_ID_LENGTH = 255
MAX_LOCKED_BY_LENGTH = 255

MIN_ORDER_VALUE = -2147483648
MAX_ORDER_VALUE = 2147483647

RESTRICTED_WIDGET_TYPE = "restricted"
MIRROR_WIDGET_TYPE = "mirror"

# A Super Block Note's own top-level widget row (super_blocknote_service.py
# re-exports this as `SBN_ROOT_TYPE`; defined HERE because that module
# imports from this one, so this is the only direction that isn't circular).
# The one widget type that is itself a container of further AC nodes — see
# `_apply_visibility_to_content`'s revealed-root branch.
SBN_ROOT_WIDGET_TYPE = "super_block_note"

# A component row that represents a gridstack itself (see ComponentV2's
# current_grid_id), not a real widget on any canvas. Every gridstack gets
# exactly one, created alongside it. Starts as GRIDSTACK_WIDGET_TYPE; flips
# to SUPER_GRIDSTACK_WIDGET_TYPE while its gridstack's settings.sgs tab-bar
# config is set, and back when it's cleared (see the sync in
# update_tab_content_v2). Never a pickable/renderable widget — every query
# that lists "real" components on a canvas must exclude both types.
GRIDSTACK_WIDGET_TYPE = "gridstack"
SUPER_GRIDSTACK_WIDGET_TYPE = "super_gridstack"
GRIDSTACK_REPRESENTATION_TYPES = (GRIDSTACK_WIDGET_TYPE, SUPER_GRIDSTACK_WIDGET_TYPE)

AIRTABLE_WIDGET_TYPE = "airtable"

# A second airtable-backed widget type (single-number Count/Sum card, see
# AI Docs — Airtable Metric Component). Structurally identical to the table
# widget for every concern in this module: it holds its own PAT/sourceUrl
# (+ optional Personalize Results, same as the table widget), needs the
# exact same protected-field stripping, and must be discoverable by the
# cache-refresh sweep. AIRTABLE_LIKE_WIDGET_TYPES is the membership check
# used everywhere the old code compared a component/widget type against
# AIRTABLE_WIDGET_TYPE for one of those reasons — there is currently no
# genuinely table-specific check in this file that needs to stay narrow.
AIRTABLE_METRIC_WIDGET_TYPE = "airtable_metric"

# A third airtable-backed widget type (grouped Count/Sum bar/line/pie, see
# plan_airtable_chart_widget_2026-08-13.md). Same structural shape as the
# other two — own PAT/sourceUrl/Personalize Results, same protected-field
# stripping, same cache-refresh discoverability — so it joins
# AIRTABLE_LIKE_WIDGET_TYPES rather than getting a parallel, narrower check.
# This is also what makes the widget's own access_control protected against
# the canvas save (plan §0.2/§4) — the same behaviour Table and Metric
# widgets already have.
AIRTABLE_CHART_WIDGET_TYPE = "chart"
AIRTABLE_LIKE_WIDGET_TYPES = (
    AIRTABLE_WIDGET_TYPE,
    AIRTABLE_METRIC_WIDGET_TYPE,
    AIRTABLE_CHART_WIDGET_TYPE,
)

# Keys on an `airtable`/`airtable_metric` widget's data blob that decide WHO sees WHICH rows,
# name the data source, or hold the credential used to fetch it.
#
# `PUT /v2/tabs/{document_id}/content` — the canvas save that lands in
# update_tab_content_v2 below — requires a valid login (tabs_v2.py's router-
# level `Depends(get_current_user)`), but that dependency is authentication
# only: it decodes the JWT and returns whoever is logged in, with no per-tab
# or per-widget authorization check — the exact same shallow gate the
# "authenticated" config endpoint below uses. So anything writable through
# the canvas save is writable by any logged-in user, not just someone
# entitled to edit THIS widget. Without this list, an attacker who can no
# longer *read* the PAT (it is stripped on the way out) could still
# neutralise the personalize filter around it and have the server fetch
# every row under the stored token. These keys are therefore read back from
# storage on every canvas save and the incoming values discarded; the only
# way to change them is the authenticated
# `PUT /data/airtable/component/{link}/config` endpoint — not because that
# endpoint is held to a higher authorization bar (it isn't), but because it
# is the only code path this module ever lets write them, so a routine
# drag/resize save can never touch them as a side effect.
#
# The component's own `access_control` COLUMN is protected the same way (it
# is absent from this tuple only because it is a column, not blob data) —
# see the two call sites in update_tab_content_v2.
#
# NEVER add a field to the frontend's AirtableWidgetData that decides
# visibility, names the data source, or holds a secret without adding it
# here too: omitting one silently reopens the bypass this list exists to
# close. Background: AI Docs/plan_airtable_personalize_backend_enforcement.md
#
# The stored `pat` may be CIPHERTEXT (`enc:v1:<kid>:...`,
# plan_airtable_pat_encryption_2026-12-08.md): read it only through
# `_airtable_pat_view` / `_airtable_config_view` or `secret_box`, never as
# `data["pat"]`. The paths that copy it through untouched (this list's
# canvas save, `update_component_content`, `sync_field_ids`) are right to
# copy the stored bytes as they are: re-encrypting would change them.
AIRTABLE_PROTECTED_DATA_FIELDS = (
    "pat",
    "patUpdatedAt",
    "sourceUrl",
    "personalizeEnabled",
    "personalizeColumn",
    # Program filter (plan_airtable_program_filter_2026-11-25.md §4.1): decides
    # which rows a viewer sees, so the canvas save must never write it.
    "programFilterEnabled",
    "programFilterColumn",
    # Field IDs (plan_airtable_field_ids_2026-11-26.md F1): `{fldId: [current
    # name, older names...]}`, written ONLY by the server (`sync_field_ids`,
    # airtable_field_id_sync.py). It is the record that this widget's own
    # token read the field list (§4.2) and the translation table for names
    # arriving from old tabs (F12), so the browser must never write it. It is
    # not in the client-facing data either (`_sanitised_component_data`): the
    # config GET shows its current names as `field_names`.
    "fieldNames",
)

# D9 (plan_airtable_program_filter_2026-11-25.md §4.1): the program filter can
# not be saved ON with no field. User-facing, so no em dashes.
PROGRAM_FILTER_FIELD_REQUIRED_MESSAGE = (
    "Select a field for the program filter, or turn it off. "
    "This component's Airtable settings were not saved."
)

# plan_airtable_pat_encryption_2026-12-08.md §4.2: a token arriving in a
# request must be the clear token from Airtable. An `enc:` value stored in
# clear would read as ciphertext later, and sent onward it would reach
# Airtable as a token. User-facing (the config PUT's 400 and the caller-token
# previews), so no em dashes, and never the value itself.
ENCRYPTED_TOKEN_INPUT_MESSAGE = (
    "This is not an Airtable token (it starts with \"enc:\"). Paste the token "
    "from Airtable. This component's Airtable settings were not saved."
)


def reject_encrypted_token_input(pat: Any) -> None:
    """`ValueError(ENCRYPTED_TOKEN_INPUT_MESSAGE)` for an incoming token
    that starts with `enc:` (after strip). Routers turn it into a 400."""
    if secret_box.is_encrypted(pat):
        raise ValueError(ENCRYPTED_TOKEN_INPUT_MESSAGE)


def _pat_log_context(component: ComponentV2) -> str:
    """The label `secret_box` logs an unreadable token under (D4: once per
    component per process)."""
    return f"component {component.id}"


# Keys the SERVER derives on every read and must never store. `hasPat` stands
# in for the stripped `pat` so the UI can render "configured" without ever
# seeing the token. It rides the same blob that round-trips through the canvas
# save, so it has to be dropped on the way back in — otherwise a client could
# assert `hasPat: true` for a widget with no token, and the stored value would
# be indistinguishable from the computed one on the next read.
AIRTABLE_COMPUTED_DATA_FIELDS = ("hasPat",)


# ---------------------------------------------------------
# Small validation / generation helpers
# ---------------------------------------------------------

def _slugify_title(title: str) -> str:
    """Mirrors the frontend's slugifyTitle (DashboardV2Page.tsx), which is
    what turns a tab title into its URL segment.

    Lives in this module rather than nav_tab_service so both slug namespaces
    share one implementation: nav-tab slugs (stored, via _resolve_nav_slug)
    and root-tab slugs (derived at render time, enforced here by
    _root_tab_with_conflicting_slug). Import direction is one-way —
    nav_tab_service imports from here, never the reverse — so this is the
    only place the two can share it.
    """
    value = (title or "").lower()
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = re.sub(r"[^a-z0-9]+", "-", value)
    value = value.strip("-")
    return value[:80]


def _validate_title(title: str | None) -> str | None:
    if title is None:
        return None
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Title cannot be empty")
    if len(clean_title) > MAX_TITLE_LENGTH:
        raise ValueError(f"Title cannot be longer than {MAX_TITLE_LENGTH} characters")
    return clean_title


def _validate_document_id_value(document_id: str | None, field_name: str = "documentId") -> str | None:
    if document_id is None:
        return None
    clean_document_id = document_id.strip()
    if not clean_document_id:
        raise ValueError(f"{field_name} cannot be empty")
    if len(clean_document_id) > MAX_DOCUMENT_ID_LENGTH:
        raise ValueError(f"{field_name} cannot be longer than {MAX_DOCUMENT_ID_LENGTH} characters")
    return clean_document_id


def _validate_locked_by(value: str | None) -> str | None:
    if value is None:
        return None
    clean_value = value.strip()
    if len(clean_value) > MAX_LOCKED_BY_LENGTH:
        raise ValueError(f"locked_by cannot be longer than {MAX_LOCKED_BY_LENGTH} characters")
    return clean_value


def _validate_order(order: int | None) -> int | None:
    if order is None:
        return None
    if order < MIN_ORDER_VALUE or order > MAX_ORDER_VALUE:
        raise ValueError(f"Order must be between {MIN_ORDER_VALUE} and {MAX_ORDER_VALUE}")
    return order


def _generate_id() -> str:
    return str(uuid4())


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# plan_access_control_algorithm_2026-08-27.md §6.6 Fix 2 — shared by BOTH
# lock systems: TabV2.locked_at (a real column, below) and an SBN node's
# component.props["locked_at"] (a JSONB key, no column — see
# super_blocknote_service.py). One helper, one TTL setting
# (Settings.TAB_LOCK_TTL_SECONDS), so the two cannot drift onto different
# staleness rules.
def is_lock_stale(locked_at: datetime | None) -> bool:
    """True if a lock taken at `locked_at` is old enough to be claimed by
    anyone, without needing `force`.

    `locked_at is None` returns True (STALE), not False. This covers every
    lock taken before this column/key existed — including the live tab 42,
    locked since 2026-08-07 with no `locked_at` at all — per the model
    comment on TabV2.locked_at: a NULL lock predates the TTL concept
    entirely, so there is no acquisition time to compare against, and
    treating it as fresh would leave exactly the stranded locks this fix
    exists to release. Same "missing timestamp ⇒ treat as stale, never as
    fresh" convention `airtable_service._envelope_age_seconds` already uses
    for cache envelopes.

    Defends against a naive `locked_at` the same way
    `airtable_service._envelope_age_seconds` does: SQLite (the test suite's
    engine) does not round-trip tzinfo through a DateTime column, so a value
    read back mid-test can be naive even though `_utc_now()` always writes
    an aware one. Comparing a naive and an aware datetime raises at runtime
    (hazard 7) — the exact place a TTL check would silently break."""
    if locked_at is None:
        return True
    if locked_at.tzinfo is None:
        locked_at = locked_at.replace(tzinfo=timezone.utc)
    age_seconds = (_utc_now() - locked_at).total_seconds()
    return age_seconds > get_settings().TAB_LOCK_TTL_SECONDS


def _access_control_or_default(access_control: dict[str, Any] | None) -> dict[str, Any]:
    return access_control if access_control else DEFAULT_ACCESS_CONTROL


def _create_gridstack_component(
    db: Session, gridstack: GridstackV2, access_control: dict[str, Any] | None = None
) -> ComponentV2:
    """Create the ComponentV2 row that represents `gridstack` itself (see
    current_grid_id on the model). Called once per gridstack, right after it
    is flushed (so `gridstack.id` exists). Its type/props mirror the
    gridstack's own settings.sgs at creation time, matching the sync in
    update_tab_content_v2 — this lets a first tab-variant that inherits its
    root's settings (including an already-set sgs config) start out already
    flagged as a super gridstack, with no special-casing needed here.

    `access_control` is only ever passed for a sub-tab gridstack (a root or
    variant's own AC lives on its TabV2 row, never here) — see
    _safe_access_control_for_gridstack, the sub-tab branch of create_tab_v2,
    and the non-root branch of update_tab_by_document_id_v2."""
    sgs = (gridstack.settings or {}).get("sgs")
    component = ComponentV2(
        link=_generate_id(),
        title=None,
        description=None,
        type=SUPER_GRIDSTACK_WIDGET_TYPE if sgs else GRIDSTACK_WIDGET_TYPE,
        x=None,
        y=None,
        width=None,
        height=None,
        props={"sgs": sgs} if sgs else None,
        access_control=access_control,
        current_grid_id=gridstack.id,
        gridstack_id=gridstack.id,
        page_content_id=None,
        super_blocknote_id=None,
    )
    db.add(component)
    db.flush()
    return component


# ---------------------------------------------------------
# Lookup helpers
# ---------------------------------------------------------

def get_gridstack_by_document_id(db: Session, document_id: str) -> GridstackV2 | None:
    document_id = _validate_document_id_value(document_id, "document_id")
    return db.query(GridstackV2).filter(GridstackV2.document_id == document_id).first()


def _is_root(gridstack: GridstackV2) -> bool:
    return gridstack.parent_id is None


def _get_root_tab(db: Session, gridstack: GridstackV2) -> TabV2 | None:
    return db.query(TabV2).filter(TabV2.id == gridstack.parent_tab_id).first()


# Sentinel for the optional `root_tab` param on `_safe_locked_pair` /
# `_safe_access_control_for_gridstack` below — distinguishes "caller hasn't
# fetched the root tab, look it up yourself" from "caller already fetched it
# and it's genuinely None" (no matching TabV2 row), so a `None` result never
# triggers a wasted duplicate re-query. Profiling against live Neon found
# `_format_tab_summary`/`get_tab_workspace_v2` each fetching the SAME TabV2
# row 3 times (once directly, once via each of these two helpers) — at
# ~165ms/round-trip to the DB, that's ~330ms of pure duplicate work on every
# root-tab summary/workspace call. Callers that already have the tab (both
# functions above fetch it once up front when the gridstack is root) pass it
# through instead of letting these helpers re-fetch it.
_ROOT_TAB_NOT_FETCHED: Any = object()


def _get_gridstack_component(db: Session, gridstack_id: int) -> ComponentV2 | None:
    """The ComponentV2 row that represents `gridstack_id` itself (see
    current_grid_id on the model) — the sub-tab access_control migration's
    new home. May be None for a gridstack created before the current_grid_id
    backfill (migrate_subtab_access_control_to_components.py) has run for it."""
    return db.query(ComponentV2).filter(ComponentV2.current_grid_id == gridstack_id).first()


def _has_children(db: Session, gridstack_id: int) -> bool:
    return (
        db.query(GridstackV2.id)
        .filter(GridstackV2.parent_id == gridstack_id)
        .first()
        is not None
    )


def _has_content(db: Session, gridstack_id: int) -> bool:
    return (
        db.query(ComponentV2.id)
        .filter(
            ComponentV2.gridstack_id == gridstack_id,
            ComponentV2.type.notin_(GRIDSTACK_REPRESENTATION_TYPES),
        )
        .first()
        is not None
    )


def _safe_access_control_for_gridstack(
    db: Session,
    gridstack: GridstackV2,
    root_tab: TabV2 | None = _ROOT_TAB_NOT_FETCHED,
) -> dict[str, Any]:
    if _is_root(gridstack):
        tab = root_tab if root_tab is not _ROOT_TAB_NOT_FETCHED else _get_root_tab(db, gridstack)
        return _access_control_or_default(tab.access_control if tab else None)

    # A sub-tab's access_control lives on its own representation component
    # (current_grid_id) — see migrate_subtab_access_control_to_components.py,
    # which relocated it off the legacy gridstacks.settings["access_control"]
    # location (now unused; that migration + this read/write path have both
    # been deployed and verified).
    component = _get_gridstack_component(db, gridstack.id)
    return _access_control_or_default(component.access_control if component else None)


def _safe_locked_triple(
    db: Session,
    gridstack: GridstackV2,
    root_tab: TabV2 | None = _ROOT_TAB_NOT_FETCHED,
) -> tuple[bool, str, datetime | None]:
    """(locked, locked_by, locked_at). Was `_safe_locked_pair` — widened for
    plan §6.6 Fix 2 rather than adding a third parallel helper; both call
    sites already destructure it right where they need `is_lock_stale`.

    edit-mode-gap follow-up (2026-09-07): a non-root gridstack (a
    sub-gridstack) now carries its OWN locked/locked_by/locked_at, read
    directly off its own row — independent of its owning root/variant's
    TabV2-level lock and of any sibling sub-gridstack's. See
    `lock_tab_by_document_id_v2` / `unlock_tab_by_document_id_v2`, the only
    writers of either flavor of lock."""
    if _is_root(gridstack):
        tab = root_tab if root_tab is not _ROOT_TAB_NOT_FETCHED else _get_root_tab(db, gridstack)
        if tab is None:
            return False, "", None
        return bool(tab.locked), (tab.locked_by or ""), tab.locked_at
    return bool(gridstack.locked), (gridstack.locked_by or ""), gridstack.locked_at


def _has_variants(db: Session, tab_id: int) -> bool:
    return db.query(TabV2.id).filter(TabV2.parent_tab_id == tab_id).first() is not None


def _format_tab_summary(
    db: Session,
    gridstack: GridstackV2,
    *,
    access: ViewerAccess | None = None,
    # Typed `Any`, not `edit_lock_service.LockView | None` — importing that
    # module at top level here would be circular (edit_lock_service.py
    # imports `is_lock_stale`/`_validate_locked_by` FROM this file; see its
    # own comment). Every real caller passes an actual `LockView`.
    lock_view: Any = None,
) -> dict[str, Any]:
    is_root = _is_root(gridstack)
    # Fetched once here (only when root — non-root gridstacks never had this
    # query) and threaded into both helpers below instead of each re-fetching
    # the identical TabV2 row — see `_ROOT_TAB_NOT_FETCHED`'s doc comment.
    root_tab = _get_root_tab(db, gridstack) if is_root else None

    locked, locked_by, locked_at = _safe_locked_triple(db, gridstack, root_tab)
    node_id = gridstack.parent_tab_id if is_root else gridstack.id
    title = None
    order = gridstack.position if gridstack.position is not None else 0
    has_variants = False
    nav_tab_document_id = None
    nav_tab_title = None

    if is_root:
        title = root_tab.title if root_tab else gridstack.name
        order = root_tab.order if root_tab and root_tab.order is not None else order
        has_variants = _has_variants(db, root_tab.id) if root_tab is not None else False
        # Lets the mirror picker group roots by dashboard, and disambiguates
        # two roots that share a title across different nav tabs.
        if root_tab is not None and root_tab.nav_tab_id is not None:
            nav_tab = db.query(NavTabV2).filter(NavTabV2.id == root_tab.nav_tab_id).first()
            if nav_tab is not None:
                nav_tab_document_id = nav_tab.document_id
                nav_tab_title = nav_tab.title
    else:
        title = gridstack.name

    # this session: resolved once here (whether or not a caller passes
    # `access`) so every summary — including internal mutation-response
    # echoes — carries the real resource_grants node to edit, not just the
    # `id` above (which for a non-root gridstack is the SUB-GRID's own id,
    # not its representation component's — see `node_kind`/`node_id`'s own
    # doc comment on TabSummaryResponse).
    ac_node = resolve_gridstack_node(db, gridstack)

    summary = {
        "id": node_id,
        "documentId": gridstack.document_id,
        "title": title,
        "order": order,
        "locked": locked,
        "locked_by": locked_by,
        "locked_at": locked_at,
        "lock_is_stale": locked and is_lock_stale(locked_at),
        "has_children": _has_children(db, gridstack.id),
        "has_content": _has_content(db, gridstack.id),
        "has_variants": has_variants,
        "access_control": _safe_access_control_for_gridstack(db, gridstack, root_tab),
        "navTabDocumentId": nav_tab_document_id,
        "navTabTitle": nav_tab_title,
        "apiVersion": "v2",
        "node_kind": ac_node[0] if ac_node is not None else None,
        "node_id": ac_node[1] if ac_node is not None else None,
    }
    # plan_access_control_algorithm_2026-08-27.md §5.2's triple. Only added
    # when a caller passes `access` — every internal caller that doesn't
    # (mutation-response echoes; see gridstack_service.py's own call sites)
    # keeps returning exactly what it always has, `view`/`edit`/`revealed`
    # simply absent (the schema defaults them to None on the wire).
    if access is not None:
        verdict = access.verdict(ac_node)
        summary["view"] = verdict.view
        summary["edit"] = verdict.edit
        summary["revealed"] = verdict.revealed
        summary["edit_seed"] = verdict.edit_seed

    # plan_lock_propagation_2026-09-08.md §4.3 — additive, same "only when a
    # caller passes one" convention as the §5.2 triple above. `resolve_lock_node`
    # local-imported (see `lock_view`'s own param comment on why).
    if lock_view is not None:
        from app.services.edit_lock_service import resolve_lock_node

        lock_node_state = lock_view.state_for(resolve_lock_node(gridstack))
        summary["lock_state"] = lock_node_state.state
        summary["lock_holder"] = lock_node_state.holder
        summary["lock_holder_node_label"] = lock_node_state.node_label
        summary["lock_expires_at"] = lock_node_state.expires_at
        summary["lock_takeover_blocked"] = lock_node_state.takeover_blocked
    return summary


# ---------------------------------------------------------
# Content serialization: ComponentV2 rows <-> GridCanvasContent
# ---------------------------------------------------------

def _raw_component_data(
    db: Session,
    component: ComponentV2,
    preloaded_page_content: dict[int, Any] | None = None,
) -> dict[str, Any]:
    """The component's `data` blob EXACTLY as stored, secrets included.

    An Airtable widget's `pat` in it may be CIPHERTEXT
    (plan_airtable_pat_encryption_2026-12-08.md): read the token only
    through `_airtable_pat_view` / `_airtable_config_view` or `secret_box`,
    never as `raw["pat"]`; a caller that writes the blob back copies the
    stored value as it is.

    Server-internal only. Every client-facing path must go through
    `_resolve_component_data` below, which strips what viewers must not see.

    Callers that legitimately need the raw blob are the ones that read it in
    order to write it back (`update_airtable_component_config`,
    `_apply_airtable_protection`'s stored-value read) or that need the secret
    itself (`get_airtable_component_config`, `get_airtable_pat_for_component`).
    Reading the sanitised view in any of those would silently DELETE the PAT
    on the next write.

    Every component type's `data` lives in `page_content` via
    `page_content_id` (not `props` — see ComponentV2's docstring). `block_note`
    wraps the raw stored `Block[]` as `{"content": [...]}`; every other type's
    `page_content.content` already IS its `data` dict, returned as-is.

    Never called on a mirror component itself (only ever on mirror TARGETS,
    which by construction are never mirrors — see `_serialize_component`'s
    cycle guard) — falls back to `{}` rather than raising, since this is
    defense-in-depth for an invariant already enforced elsewhere, not a case
    that should ever surface a 500.

    Rows that predate this change (data still sitting in `props`, no
    `page_content_id` yet) fall back to reading `props` — purely transitional;
    any subsequent save through `update_tab_content_v2`/`_write_component_data`
    moves that row onto `page_content` for good.

    `preloaded_page_content` (keyed by `PageContentV2.id`) is an optional
    batch-fetched map — see `_serialize_gridstack_content`, which fetches
    every top-level component's page_content in ONE round trip instead of
    this function querying it individually per component (confirmed via
    profiling against live Neon to cost ~165ms/component). A miss (the id
    isn't in the map — e.g. a mirror's TARGET, which may live outside the
    batch that was built for the mirror's own gridstack) falls back to the
    original single-row query, so this is purely an optimization, never a
    correctness requirement — every caller that doesn't pass it (the single-
    component call sites: mirror-target/by-link resolution, Airtable config
    read/write) behaves exactly as before.
    """
    if component.type == MIRROR_WIDGET_TYPE:
        return {}

    if component.page_content_id is not None:
        if preloaded_page_content is not None and component.page_content_id in preloaded_page_content:
            stored = preloaded_page_content[component.page_content_id]
        else:
            page_content = (
                db.query(PageContentV2)
                .filter(PageContentV2.id == component.page_content_id)
                .first()
            )
            stored = page_content.content if page_content else None
        if component.type == "block_note":
            return {"content": stored if stored is not None else []}
        return stored if isinstance(stored, dict) else {}

    # Legacy fallback: no page_content_id yet — this row's data (if any) is
    # still sitting in `props` from before the universal page_content move.
    props = component.props or {}
    legacy_data = {k: v for k, v in props.items() if k not in ("min_w", "min_h", "locked", "locked_by", "order")}
    if component.type == "block_note":
        return {"content": legacy_data.get("content", [])}
    return legacy_data


def _resolve_component_data(
    db: Session,
    component: ComponentV2,
    preloaded_page_content: dict[int, Any] | None = None,
) -> dict[str, Any]:
    """The CLIENT-FACING `data` blob for one component — shared by the normal
    serializer path, a mirror's resolution of its target, and the by-link
    lookup endpoint, so all three agree on what a client is allowed to see.

    Identical to `_raw_component_data` except that an `airtable` widget's
    stored PAT is removed and replaced with the boolean `hasPat`. Doing it
    here rather than at each endpoint covers the tab serializer, mirror-target
    resolution and the by-link lookup in one place — including
    `GET /v2/tabs/{id}/content`, which has no auth dependency and would
    otherwise hand a workspace-scoped Airtable token to anyone who asked.

    `hasPat` is computed on every read and never persisted — see
    `_write_component_data`, which drops it again on the way back in.

    `preloaded_page_content` — see `_raw_component_data`'s doc comment; passed
    straight through.

    Split into a FETCH half (`_raw_component_data`) and a pure DERIVE half
    (`_sanitised_component_data`) so a caller that already holds the raw blob
    can derive this view without a second round trip — see
    `get_airtable_component_bundle`. This function's own behavior is unchanged.
    """
    return _sanitised_component_data(
        component, _raw_component_data(db, component, preloaded_page_content)
    )


def _sanitised_component_data(
    component: ComponentV2, raw: dict[str, Any]
) -> dict[str, Any]:
    """Pure derivation half of `_resolve_component_data` — no DB access.

    Given a component and its already-fetched raw blob, returns the
    client-facing view. Only `airtable`/`airtable_metric` widgets differ
    from their raw form; every other type's raw blob already IS the
    client-facing view and is returned unchanged, exactly as before this
    split.
    """
    if component.type not in AIRTABLE_LIKE_WIDGET_TYPES:
        return raw

    pat = raw.get("pat")
    data = {k: v for k, v in raw.items() if k not in AIRTABLE_COMPUTED_DATA_FIELDS}
    data.pop("pat", None)
    # Server-only (plan_airtable_field_ids_2026-11-26.md F1, §5): the
    # browser never sees the older names, and a key it can't write must not
    # sit in its copy of the canvas either (it would round-trip on every
    # save). The current names reach it as `field_names` on the config GET.
    data.pop(field_ids.FIELD_NAMES_KEY, None)
    data["hasPat"] = bool(isinstance(pat, str) and pat.strip())
    return data


def _write_component_data(db: Session, component: ComponentV2, data: dict[str, Any] | None) -> None:
    """Persists `data` into `page_content`, creating a new `PageContentV2` row
    on first write if `page_content_id` is still unset. Mirrors
    `_resolve_component_data`'s wrap/unwrap convention for `block_note`. Never
    called for a `mirror` component (its only persisted data is `target_link`,
    which lives in `props`, not `page_content` — see `update_tab_content_v2`).

    Server-derived keys (AIRTABLE_COMPUTED_DATA_FIELDS) are dropped here
    rather than at each caller: BOTH write paths — the canvas save and the
    config endpoint — funnel through this function, so stripping once here
    makes it impossible for a caller to forget."""
    stored = (data or {}).get("content", []) if component.type == "block_note" else (data or {})

    if component.type in AIRTABLE_LIKE_WIDGET_TYPES and isinstance(stored, dict):
        stored = {k: v for k, v in stored.items() if k not in AIRTABLE_COMPUTED_DATA_FIELDS}

    if component.page_content_id is not None:
        page_content = (
            db.query(PageContentV2)
            .filter(PageContentV2.id == component.page_content_id)
            .first()
        )
    else:
        page_content = None

    if page_content is not None:
        page_content.content = stored
    else:
        page_content = PageContentV2(content=stored)
        db.add(page_content)
        db.flush()
        component.page_content_id = page_content.id


def _apply_airtable_protection(
    stored: dict[str, Any] | None, incoming: dict[str, Any] | None
) -> dict[str, Any]:
    """Return `incoming` with every AIRTABLE_PROTECTED_DATA_FIELDS key forced
    back to its stored value, dropping the key entirely when nothing is
    stored yet.

    Called on the canvas-save path only, which requires login but no
    per-widget authorization — see AIRTABLE_PROTECTED_DATA_FIELDS for why
    that's still not enough. A brand-new airtable widget therefore lands
    with none of its protected fields set; the frontend follows the content
    save with a `PUT /data/airtable/component/{link}/config` call (the only
    path allowed to actually write them) to populate them.
    """
    incoming = incoming if isinstance(incoming, dict) else {}
    stored = stored if isinstance(stored, dict) else {}

    protected = {
        key: stored[key]
        for key in AIRTABLE_PROTECTED_DATA_FIELDS
        if key in stored
    }
    unprotected = {
        key: value
        for key, value in incoming.items()
        if key not in AIRTABLE_PROTECTED_DATA_FIELDS
    }
    merged = {**unprotected, **protected}
    # The draft's `sourceUrl` is untrusted and never stored from here (it is
    # protected, see above); it is only read to see that the editor is moving
    # the widget to another base or table. The names in such a draft belong
    # to the NEW table, so they must not be translated through the OLD
    # table's `fieldNames` (a "Status" picked on the new table would become
    # the old table's ID and show as deleted). They stay names; the config
    # PUT that follows changes the table and its sync resolves them there.
    # The worst a forged value can do is leave a name a name, which any
    # canvas save may store anyway. A draft without the key translates as
    # usual. The frontend must keep sending `sourceUrl` in the canvas body
    # for this to work (FI-6).
    if "sourceUrl" in incoming and airtable_table_of(
        incoming.get("sourceUrl")
    ) != airtable_table_of(stored.get("sourceUrl")):
        # GF-1 guard (plan_airtable_field_ids_gap_fixes_2026-12-04.md §3,
        # D2): the stored link is the one the widget reads. While it still
        # names the old table, the draft's field settings (cleared or picked
        # on the new table) are not stored: the stored ones stay, so a canvas
        # write that arrives without the config PUT (a rejected PUT, an old
        # tab, another client) never leaves the old table unfiltered or with
        # the new table's names. The frontend sends the config PUT first on a
        # table change, so this does not fire in the normal flow. Only when
        # both links parse: a blank or unparsable side (a new widget, a link
        # being typed) is stored as sent, as before.
        if airtable_table_of(incoming.get("sourceUrl")) is not None and (
            airtable_table_of(stored.get("sourceUrl")) is not None
        ):
            for key in field_ids.FIELD_REFERENCE_KEYS:
                if key in AIRTABLE_PROTECTED_DATA_FIELDS:
                    continue
                if key in stored:
                    merged[key] = stored[key]
                else:
                    merged.pop(key, None)
            return _translate_incoming_field_names(stored, merged)
        return merged
    return _translate_incoming_field_names(stored, merged)


def _translate_config_field(data: dict[str, Any], key: str, value: str | None) -> str | None:
    """F12 for the two field settings the config PUT writes
    (`personalizeColumn`, `programFilterColumn`): a NAME arriving from a copy
    older than the widget's conversion (an old tab, a variant or sub-tab
    baseline) is stored as the field's ID, through the stored `fieldNames`,
    with the canvas save's rules (`_translate_incoming_field_names`).
    Otherwise the name would overwrite the saved ID and the next sync would
    re-resolve it by whoever holds that name NOW: after a rename and a new
    field of the old name, the email filter would move to the wrong field
    (F6). `data` is the stored blob as this update has it so far: after a
    table change its `fieldNames` is already gone, so nothing is translated
    (the name belongs to the new table)."""
    if not value:
        return value
    return _translate_incoming_field_names(data, {key: value}).get(key)


def _translate_incoming_field_names(
    stored: dict[str, Any], data: dict[str, Any]
) -> dict[str, Any]:
    """F12 (plan_airtable_field_ids_2026-11-26.md §4.5, "Old tabs"): names
    arriving in a save are stored as field IDs, through the STORED
    `fieldNames` (current and older names), with no Airtable call and no
    query. The canvas save sends every widget of the canvas from the
    browser's copy, so a tab opened before the widget was converted would
    otherwise put names back, change `_component_persistence_signature` and
    make the Agent re-index on each save.

    A name `fieldNames` doesn't know stays a name (the next server pass
    converts it). While `AIRTABLE_FIELD_ID_CONVERSION` is off, a name is
    translated only to an ID the stored settings already hold, so the save
    never creates an ID the server had not saved (F15: no ID anywhere while
    the setting is off). Read here, not at import (`get_settings()` is not
    cached)."""
    field_names = stored.get(field_ids.FIELD_NAMES_KEY)
    if not field_names:
        return data
    if get_settings().AIRTABLE_FIELD_ID_CONVERSION:
        allowed = None
    else:
        allowed = field_ids.referenced_field_ids(stored)
        if not allowed:
            return data
    translated, _ = field_ids.translate_names(data, field_names, allowed_ids=allowed)
    return translated


def _pat_hint(pat: Any) -> str | None:
    """A non-secret identifier for a stored PAT, safe to show an editor.

    Airtable tokens are `pat<id>.<secret>`; the part before the dot is the
    token id Airtable's own token-management UI displays, so echoing it lets
    an admin match a widget against a token in that UI (which is the only
    way to answer "which widgets use the token I am about to revoke?" once
    the PAT itself is write-only).

    Any token not matching that shape is reduced to a short digest instead —
    never echo part of a secret whose structure we do not recognise.
    """
    if not isinstance(pat, str) or not pat.strip():
        return None
    token = pat.strip()
    prefix, separator, _secret = token.partition(".")
    if separator and prefix.startswith("pat") and len(prefix) > 3:
        return prefix
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _sbn_node_info(db: Session, component: ComponentV2) -> dict[str, Any] | None:
    """Derived descriptor for a component that is a Super Block Note SUB-TAB
    (an ordinary `ComponentV2` carrying `super_blocknote_id` — see
    super_blocknote_service.py) rather than a top-level canvas widget.
    `None` for everything else, which is every component that could be a
    mirror target before sub-tabs became pickable.

    Exists because both kinds serialize under the same `type`
    (`"block_note"`), so a client cannot otherwise tell them apart — and a
    mirror must, since a sub-tab with its own nested sub-tabs has to render
    as a Super Block Note scoped to that node (sidebar + content pane); a
    bare text pane would silently hide those children.

    Never persisted — recomputed on every read, exactly like the
    `mirroredType`/`mirroredData` it sits beside (a mirror's only stored
    state is `props.target_link`; see `update_tab_content_v2`). Costs one
    extra existence query, and only for a target that IS an SBN sub-tab.

    Deliberately duplicates super_blocknote_service's `_has_sbn_children`
    rather than importing it: that module imports from this one, so the
    dependency only runs in that direction.
    """
    if component.super_blocknote_id is None:
        return None
    has_children = (
        db.query(ComponentV2.id)
        .filter(ComponentV2.super_blocknote_id == component.id)
        .first()
        is not None
    )
    return {"hasChildren": has_children}


def _serialize_component(
    db: Session,
    component: ComponentV2,
    preloaded_page_content: dict[int, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Returns (layout_entry, widget_entry) for one component, matching
    gridContent.ts's GridWidgetLayout / GridWidgetEntry shapes.

    `preloaded_page_content` — see `_raw_component_data`'s doc comment; passed
    straight through to whichever `_resolve_component_data` call applies (the
    component itself, or a mirror's target)."""

    props = component.props or {}

    layout_entry: dict[str, Any] = {
        "id": str(component.id),
        "x": component.x if component.x is not None else 0,
        "y": component.y if component.y is not None else 0,
        "w": component.width if component.width is not None else 6,
        "h": component.height if component.height is not None else 6,
        "type": component.type,
    }
    if props.get("min_w") is not None:
        layout_entry["minW"] = props["min_w"]
    if props.get("min_h") is not None:
        layout_entry["minH"] = props["min_h"]

    if component.type == MIRROR_WIDGET_TYPE:
        target_link = props.get("target_link")
        target = (
            db.query(ComponentV2).filter(ComponentV2.link == target_link).first()
            if target_link
            else None
        )

        if target is None or target.type == MIRROR_WIDGET_TYPE:
            # Dangling target, or defensive cycle guard (a mirror should
            # never be able to target another mirror — the picker already
            # excludes mirrors as pickable targets; this is defense in depth).
            widget_entry = {
                "type": MIRROR_WIDGET_TYPE,
                "link": component.link,
                "data": {
                    "targetLink": target_link,
                    "mirroredType": None,
                    "mirroredData": None,
                    "mirroredSbn": None,
                },
            }
        else:
            widget_entry = {
                "type": MIRROR_WIDGET_TYPE,
                "link": component.link,
                "data": {
                    "targetLink": target_link,
                    "mirroredType": target.type,
                    "mirroredData": _resolve_component_data(db, target, preloaded_page_content),
                    # Non-null only when the target is a Super Block Note
                    # sub-tab — see `_sbn_node_info`.
                    "mirroredSbn": _sbn_node_info(db, target),
                },
            }
            # Key simplification: substitute the TARGET's own access_control
            # so filter_widget_content_for_user (unchanged) enforces exactly
            # the same visibility a direct view of the target would have.
            if target.access_control:
                widget_entry["access_control"] = target.access_control

        # A mirror has its own independent title/description (labeling the
        # mirror INSTANCE itself, e.g. "Announcements (mirrored)") — never
        # the target's, which stays fully separate metadata.
        widget_entry["title"] = component.title
        widget_entry["description"] = component.description

        return layout_entry, widget_entry

    data = _resolve_component_data(db, component, preloaded_page_content)

    # Every widget entry carries its own stable `link` (not just mirrors) —
    # this is how the mirror target picker learns what to reference; the
    # widget's `layout`/`widgets` KEY (str(component.id)) is only a local,
    # same-canvas identity and must never be used for cross-tab addressing.
    widget_entry = {
        "type": component.type,
        "link": component.link,
        "title": component.title,
        "description": component.description,
        "data": data,
    }
    if component.access_control:
        widget_entry["access_control"] = component.access_control

    return layout_entry, widget_entry


def _serialize_gridstack_content(db: Session, gridstack: GridstackV2) -> dict[str, Any]:
    # Excludes Super Block Note descendants (super_blocknote_id set) even
    # though they share this same gridstack_id (a NOT NULL column they must
    # still populate) — they're never real top-level canvas widgets, only
    # reachable through their own SBN tree (see super_blocknote_service.py).
    # Also excludes the gridstack's own self-representation component (see
    # current_grid_id on ComponentV2) — never a real widget either.
    components = (
        db.query(ComponentV2)
        .filter(
            ComponentV2.gridstack_id == gridstack.id,
            ComponentV2.super_blocknote_id.is_(None),
            ComponentV2.type.notin_(GRIDSTACK_REPRESENTATION_TYPES),
        )
        .order_by(ComponentV2.id.asc())
        .all()
    )

    # Batch-fetch every top-level component's page_content in ONE round trip
    # instead of `_raw_component_data` querying it individually per component
    # — confirmed via profiling against live Neon: each such query costs
    # ~165ms regardless of complexity (remote-DB round-trip latency, not
    # query cost), so this was the dominant per-widget cost on any
    # multi-widget canvas. A mirror's target may fall outside this batch (a
    # different gridstack) — `_raw_component_data` falls back to its own
    # single query in that case, so this is a pure optimization, not a
    # correctness dependency.
    page_content_ids = [c.page_content_id for c in components if c.page_content_id is not None]
    preloaded_page_content: dict[int, Any] = {}
    if page_content_ids:
        preloaded_page_content = {
            row.id: row.content
            for row in db.query(PageContentV2).filter(PageContentV2.id.in_(page_content_ids)).all()
        }

    layout: list[dict[str, Any]] = []
    widgets: dict[str, Any] = {}

    for component in components:
        layout_entry, widget_entry = _serialize_component(db, component, preloaded_page_content)
        layout.append(layout_entry)
        widgets[str(component.id)] = widget_entry

    content: dict[str, Any] = {
        "schemaVersion": 2,
        "layout": layout,
        "widgets": widgets,
    }

    settings = gridstack.settings or {}
    if settings.get("sgs"):
        content["sgs"] = settings["sgs"]

    return content


def _format_page_content(db: Session, gridstack: GridstackV2) -> dict[str, Any]:
    return {
        "documentId": gridstack.document_id,
        "content": _serialize_gridstack_content(db, gridstack),
    }


def _apply_visibility_to_content(
    content: dict[str, Any] | list[Any] | None, *, access: ViewerAccess
) -> dict[str, Any] | list[Any] | None:
    """New-model replacement for
    ``tab_service.filter_widget_content_for_user`` — same guard, same
    sentinel shape, driven by the resource_grants fold instead of Airtable
    role names, so the frontend's existing `isRestrictedWidgetType` handling
    needs no change.

    Only processes grid-canvas content (``schemaVersion == 2``), exactly
    like the function it replaces — BlockNote content and ``None`` pass
    through untouched.

    Runs the per-widget loop below even under ``access.full_access`` (the
    Hub Admin bypass) — unlike ``_format_tab_summary``/``_format_nav_tab``,
    which stamp `node_kind`/`node_id` unconditionally, an earlier version of
    this function short-circuited to `return content` for admins, on the
    theory that "the frontend already ORs every seed check with `isAdmin`".
    That's true for the pencil (gated on the owning canvas's `edit`, which
    IS admin-bypassed upstream) but not for the per-widget "Manage access"
    button (`TabGridCanvas.tsx`): it has no `isAdmin` of its own to OR in,
    and there is no boolean substitute for a real integer `node_id` — the
    modal needs one to fetch/write grants against. Skipping the loop left
    every widget's `node_id` `undefined` for a Hub Admin, permanently
    disabling that button with no error (a real live bug, found and fixed
    2026-09-08). `access.is_granted`/`access.verdict` already special-case
    `full_access=True` to report "granted"/"edit=True" unconditionally, so
    running the loop for admins redacts nothing — it only adds the metadata.

    Also stamps each SURVIVING widget's own `edit`/`node_kind`/`node_id` —
    added for the component-level "seed" pencil
    (plan_access_control_algorithm_2026-08-27.md §6.1/§9) — so the frontend
    can tell a component-only edit grant from one merely inherited from the
    owning canvas, the same way it already can for tabs/nav tabs.

    ``_serialize_gridstack_content`` keys ``widgets`` by
    ``str(component.id)`` (confirmed by reading it — NOT by ``link``), so
    the numeric id recovered from each key IS the component's AC node id
    with no lookup needed. A mirror's own key already reflects §3.4's
    conjunction (position AND target) because ``access.is_granted`` reads
    the fold's ``granted_view``, which ``_apply_mirror_substitution``
    already adjusted — no separate mirror handling belongs here. The
    redaction decision below MUST keep using ``is_granted``/``granted_view``
    rather than ``verdict().view``/``visible``: ``_apply_mirror_substitution``
    deliberately leaves ``visible`` untouched for a conjunction-failing
    mirror (so it still renders as a `restricted` shell, not a hole in the
    canvas) — reading `.view` here would show it in full instead.

    THE ONE EXCEPTION to that rule (plan_component_locking_and_sbn_2026-09-17
    §5.5, finding 9): a REVEALED-not-granted ``super_block_note`` root. A
    Super Block Note is the one widget type that is itself a container of
    further AC nodes — its sub-tabs are ``("component", …)`` nodes whose
    parent chain runs through the root. A viewer whose only grant is on
    sub-tab ``s1`` makes the root *revealed* (``_reveal_ancestors`` walks
    ``s1`` → root → tab → …) but never *granted*, so the ``is_granted``
    branch redacted the whole widget to the sentinel, the widget never
    mounted, and ``s1`` — the very thing they were granted — was
    unreachable from the canvas. The SBN service's own §5.2 shell
    (``_sbn_content_for`` → ``content: None``, children filtered on
    ``view``) was correct one hop too late. So that ONE type, when
    ``verdict(node).view`` holds, keeps its entry as a shell (``edit:
    False``, ``revealed: True``) so the widget mounts and the SBN service's
    reveal logic takes over. Deliberately NOT extended to any other type:
    reading ``.view`` for a mirror is exactly the conjunction hole the
    paragraph above warns about, and ``test_position_granted_but_target_
    not_redacts_the_mirror`` pins that it stays closed. The canvas-save
    round-trip hazard (§10 item 7) does not bite here: a revealed root
    always has at least one sub-tab (that is what revealed it), so its own
    content was already transplanted to "Overview" and its ``data`` is
    empty; and only a holder of ``edit(canvas)`` can save the canvas, who
    is granted everything beneath it and never receives this shell.
    """
    if not isinstance(content, dict) or content.get("schemaVersion") != 2:
        return content

    widgets = content.get("widgets")
    if not isinstance(widgets, dict):
        return content

    filtered_widgets: dict[str, Any] = {}
    for widget_id, widget_entry in widgets.items():
        try:
            component_id = int(widget_id)
        except (TypeError, ValueError):
            # Not a shape _serialize_gridstack_content ever produces; pass
            # through rather than guess, matching the old function's own
            # "not a dict → leave it" defensiveness one line up.
            filtered_widgets[widget_id] = widget_entry
            continue
        node = ("component", component_id)
        if access.is_granted(node):
            filtered_widgets[widget_id] = {
                **widget_entry,
                # `.edit` also reads `granted_edit`, which the same mirror
                # conjunction adjusts — safe to read via `verdict()` here
                # since `is_granted` already gated the branch.
                "edit": access.verdict(node).edit,
                "node_kind": "component",
                "node_id": component_id,
            }
        elif (
            isinstance(widget_entry, dict)
            and widget_entry.get("type") == SBN_ROOT_WIDGET_TYPE
            and access.verdict(node).view
        ):
            # §5.5 shell for the one widget type that is itself a container
            # of further AC nodes: keep the entry so the widget mounts and
            # its own service-level reveal logic (content None, children
            # filtered) takes over. NOT is_granted — that is exactly what a
            # revealed node fails. See the docstring's "ONE EXCEPTION".
            filtered_widgets[widget_id] = {
                **widget_entry,
                "edit": False,
                "revealed": True,
                "node_kind": "component",
                "node_id": component_id,
            }
        else:
            filtered_widgets[widget_id] = {"type": "restricted", "data": None}

    return {**content, "widgets": filtered_widgets}


def get_component_by_link_v2(db: Session, link: str) -> dict[str, Any] | None:
    """Resolves a component by its stable `link` — backs the mirror picker's
    "paste a link" flow (as opposed to browsing tabs/children/workspace).
    Returns None for an unknown link, or one that points at a mirror itself
    (cycle prevention — matches the picker's browse mode, which never lists
    mirrors as pickable targets)."""
    link = (link or "").strip()
    if not link:
        return None
    component = db.query(ComponentV2).filter(ComponentV2.link == link).first()
    if component is None or component.type == MIRROR_WIDGET_TYPE:
        return None
    return {
        # Added for session_handoff_2026-09-02-grant-editor.md §4.2: this was
        # the only client-facing way to resolve a `link` (a string) and it
        # returned no `id` (the integer `components.id`), so nothing could
        # turn a pasted link into the numeric id a component-kind resource
        # grant addresses. Additive — every existing caller (the mirror
        # target picker) reads `type`/`title`/`data`/`sbn` and ignores unknown
        # keys, so this changes nothing for them.
        "id": component.id,
        "type": component.type,
        "title": component.title,
        "data": _resolve_component_data(db, component),
        # Lets a pasted link to a Super Block Note sub-tab render the same
        # way a browsed one does, immediately, before the first save round
        # trip re-resolves it — see `_sbn_node_info`.
        "sbn": _sbn_node_info(db, component),
    }


# ---------------------------------------------------------
# Airtable widget configuration (protected fields)
#
# The only supported way to write AIRTABLE_PROTECTED_DATA_FIELDS or an
# airtable widget's access_control. Both endpoints backing these functions
# require authentication, unlike the canvas save.
# ---------------------------------------------------------

_UNSET: Any = object()


def _airtable_component_by_link(db: Session, link: str) -> ComponentV2 | None:
    link = (link or "").strip()
    if not link:
        return None
    component = db.query(ComponentV2).filter(ComponentV2.link == link).first()
    if component is None or component.type not in AIRTABLE_LIKE_WIDGET_TYPES:
        return None
    return component


def list_airtable_component_links(db: Session) -> list[str]:
    """Every airtable-like (table OR metric) widget's `link`, for cache
    warming (`POST /airtable/cache/refresh` —
    plan_airtable_widget_caching_2026-08-06.md §7.1). Server-internal.
    Widgets with a null/blank link can't be looked up by
    `_airtable_component_by_link` anyway, so they're excluded here.
    """
    rows = (
        db.query(ComponentV2.link)
        .filter(ComponentV2.type.in_(AIRTABLE_LIKE_WIDGET_TYPES))
        .all()
    )
    return [link for (link,) in rows if link and link.strip()]


def airtable_tables_in_use(db: Session, base_id: str) -> set[str]:
    """The table IDs of base `base_id` that any Table, Metric or Chart
    widget reads (its `sourceUrl`), for `also_cache` (FI-5,
    design_airtable_field_ids_fi5_refresh_hook §3.2.1): the cache refresh
    hook writes the field lists of these tables, and only these, from one
    schema read of the base. Read through the same raw-data reader as the
    bundle, so a legacy widget whose data is still in `props` counts too.
    Two queries (the components, their page contents in one batch);
    server-internal, never returns a token."""
    components = (
        db.query(ComponentV2)
        .filter(ComponentV2.type.in_(AIRTABLE_LIKE_WIDGET_TYPES))
        .all()
    )
    content_ids = [c.page_content_id for c in components if c.page_content_id is not None]
    preloaded: dict[int, Any] = {}
    if content_ids:
        for row_id, content in (
            db.query(PageContentV2.id, PageContentV2.content)
            .filter(PageContentV2.id.in_(content_ids))
            .all()
        ):
            preloaded[row_id] = content
    tables: set[str] = set()
    for component in components:
        raw = _raw_component_data(db, component, preloaded)
        table = airtable_table_of(raw.get("sourceUrl"))
        if table is not None and table[0] == base_id:
            tables.add(table[1])
    return tables


def get_airtable_component_config(db: Session, link: str) -> dict[str, Any] | None:
    """Non-secret view of one airtable widget's stored configuration.

    Never returns the PAT itself — `hasPat` says whether one is stored and
    `patHint` identifies WHICH token it is (see _pat_hint). Returns None for
    an unknown link or a component that is not an airtable widget.
    """
    component = _airtable_component_by_link(db, link)
    if component is None:
        return None

    # RAW: this function's whole job is to report ON the secret (hasPat /
    # patHint), which the sanitised view has already removed.
    return _airtable_config_view(component, _raw_component_data(db, component))


def _airtable_config_view(
    component: ComponentV2,
    raw: dict[str, Any],
    *,
    pat_read: secret_box.SecretRead | None = None,
) -> dict[str, Any]:
    """Pure derivation half of `get_airtable_component_config` — no DB access.

    Reports ON the secret (`hasPat`/`patHint`/`patUnreadable`) but never
    returns it. The stored value may be ciphertext
    (plan_airtable_pat_encryption_2026-12-08.md §4.3): `patHint` comes from
    the decrypted token. A value that can't be read (D4, D8) still counts as
    stored (`hasPat`), with `patUnreadable` and no hint, so the editor sees
    why the widget reads as "no token" and enters it again. `pat_read`: the
    caller's own `secret_box.read_secret` of this blob (the bundle reads
    once for both views).
    """
    if pat_read is None:
        pat_read = secret_box.read_secret(raw.get("pat"), context=_pat_log_context(component))
    return {
        "link": component.link,
        "sourceUrl": raw.get("sourceUrl") or "",
        "personalizeEnabled": bool(raw.get("personalizeEnabled")),
        "personalizeColumn": raw.get("personalizeColumn") or None,
        # Absent = off, so components saved before the program filter existed
        # read exactly as they did.
        "programFilterEnabled": bool(raw.get("programFilterEnabled")),
        "programFilterColumn": raw.get("programFilterColumn") or None,
        "hasPat": pat_read.status != secret_box.ABSENT,
        "patHint": _pat_hint(pat_read.value) if pat_read.value else None,
        "patUnreadable": pat_read.status == secret_box.UNREADABLE,
        "patUpdatedAt": raw.get("patUpdatedAt"),
        "access_control": component.access_control,
        # plan_airtable_field_ids_2026-11-26.md §5, recommendation h: field ID
        # → current name, so the panel has labels while the preview loads or
        # fails. Read-only (the config PUT's body forbids it), never the
        # older names.
        "field_names": field_ids.current_field_names(raw.get(field_ids.FIELD_NAMES_KEY)),
    }


def _airtable_pat_view(
    raw: dict[str, Any],
    *,
    context: str,
    pat_read: secret_box.SecretRead | None = None,
) -> str | None:
    """Pure derivation half of `get_airtable_pat_for_component` — no DB access.
    Returns the token in clear, or None when unset/blank or unreadable.

    The stored value may be ciphertext (plan_airtable_pat_encryption_2026-12-08.md
    §4.3): decrypted here, so every caller (the accessor, `bundle.pat`, every
    router use) gets the clear token. An unreadable value is None, "no
    token" (D4), logged once per `context` by `secret_box`, never raised.
    `context` is required: `_pat_log_context(component)`."""
    if pat_read is None:
        pat_read = secret_box.read_secret(raw.get("pat"), context=context)
    pat = pat_read.value
    return pat.strip() if isinstance(pat, str) and pat.strip() else None


def get_airtable_component_data(db: Session, link: str) -> dict[str, Any] | None:
    """The airtable widget's client-safe data blob (PAT already stripped).

    Used by the row-fetch endpoint to read the fields that are NOT part of
    the protected config — `selectedColumns`, `filters` — which the canvas
    save legitimately owns. Returns None for an unknown or non-airtable link.
    """
    component = _airtable_component_by_link(db, link)
    if component is None:
        return None
    return _resolve_component_data(db, component)


def get_airtable_pat_for_component(db: Session, link: str) -> str | None:
    """The stored PAT for one airtable widget, in clear.

    SERVER-INTERNAL. The only legitimate consumers are the endpoints that
    fetch rows on the caller's behalf — the token must never leave the
    server. Deliberately does NOT go through `_resolve_component_data`, which
    strips exactly this value on every client-facing path.

    Returns None for an unknown link, a non-airtable component, or a widget
    with no token configured.
    """
    component = _airtable_component_by_link(db, link)
    if component is None:
        return None
    return _airtable_pat_view(
        _raw_component_data(db, component), context=_pat_log_context(component)
    )


@dataclass(frozen=True)
class AirtableComponentBundle:
    """All three views of ONE airtable widget, resolved from a single pair of
    queries instead of three independent pairs.

    SERVER-INTERNAL. Deliberately exposes ONLY the three derived views and
    NEVER the raw blob (plan_airtable_cache_scaling_2026-08-08.md, landmine
    L12): `_raw_component_data` returns the PAT in clear, and
    `_resolve_component_data` exists precisely so no client-facing path ever
    sees it. A bundle carrying both the raw and sanitised blobs would be
    exactly the shape where a later caller returns the wrong one — so the raw
    blob stays local to `get_airtable_component_bundle` and dies there.

    `widget_type` (plan_warm_key_divergence_2026-08-14.md §3.3) is `.type`
    off the `ComponentV2` ROW, not a view of the raw data blob — it does not
    touch L12's guarantee. It exists so `warm_widget_cache`'s two callers
    (`_warm_after_config_save`, `_refresh_one`) can tell it which
    `widget_rows` fingerprint shape the widget's cache entry actually uses
    (see `AirtableService._widget_cache_fingerprint`), rather than the warm
    path building a fingerprint blind to widget type — which is what let a
    Metric/Chart widget's warm silently land on a key its own read path
    never looked up.

    Use `.data` for anything client-facing and `.pat` ONLY for the outbound
    Airtable call.

    `component_id` (plan_ac_enforcement_closeout_2026-09-09.md §5.4) is the
    component ROW's own `.id` — added so the six gated routes in
    `app/routers/airtable.py` can ask `access.is_granted(("component",
    bundle.component_id))` without a second `_airtable_component_by_link`
    lookup. It is not secret and not a derived view of the raw blob (L12
    above is only about the raw `page_content` blob); exposing it costs
    nothing extra to compute since `get_airtable_component_bundle` already
    holds the `ComponentV2` row when it builds every other field here.
    """

    #: Non-secret configuration — same shape as `get_airtable_component_config`.
    config: dict[str, Any]
    #: The token in clear (decrypted), or None when unset or unreadable.
    #: Must never leave the server.
    pat: str | None
    #: Client-safe data blob, PAT stripped — same as `get_airtable_component_data`.
    data: dict[str, Any]
    #: One of AIRTABLE_LIKE_WIDGET_TYPES — the component ROW's own `.type`.
    widget_type: str
    #: The component ROW's own `.id` — the access-control node's node_id.
    component_id: int
    #: The stored `fieldNames` (plan_airtable_field_ids F1), cleaned:
    #: `{fldId: [current name, older names...]}`, or None when the server
    #: has no record that this widget's own token read the field list
    #: (§4.2's token rule: such a widget holding names stays on the
    #: name-only path). Not secret, but server-only (the client-facing
    #: `data` leaves it out), so the read paths (FI-3) take it from here.
    field_names: dict[str, list[str]] | None = None
    #: True when the component has no `page_content_id` (its data is still
    #: in `props`). `sync_field_ids` can't write such a widget, so the cache
    #: refresh hook (FI-5) skips it without a schema read.
    legacy: bool = False


def get_airtable_component_bundle(
    db: Session, link: str
) -> AirtableComponentBundle | None:
    """Config + PAT + client-safe data for one airtable widget, in 2 queries.

    `get_airtable_component_config`, `get_airtable_pat_for_component` and
    `get_airtable_component_data` each independently run
    `_airtable_component_by_link` (a `ComponentV2` query) followed by
    `_raw_component_data` (a `PageContentV2` fetch). A caller needing all
    three therefore issued SIX queries to read the SAME TWO ROWS — measured at
    ~165 ms per Neon round trip. This resolves them once and derives all three
    views from that single result.

    The single-view accessors above are unchanged and remain the right choice
    for a caller that needs exactly one view.

    Returns None for an unknown link or a component that is not an airtable
    widget — same contract as the three accessors it replaces.
    """
    component = _airtable_component_by_link(db, link)
    if component is None:
        return None

    # RAW, and it stays here: every field below is a DERIVED view of this
    # blob, and the blob itself is never put on the bundle (L12).
    raw = _raw_component_data(db, component)
    # One read of the stored token (one settings read, one decryption, at
    # most one log line) for both views.
    pat_read = secret_box.read_secret(raw.get("pat"), context=_pat_log_context(component))

    return AirtableComponentBundle(
        config=_airtable_config_view(component, raw, pat_read=pat_read),
        pat=_airtable_pat_view(raw, context=_pat_log_context(component), pat_read=pat_read),
        data=_sanitised_component_data(component, raw),
        widget_type=component.type,
        component_id=component.id,
        field_names=(
            field_ids.clean_field_names(raw[field_ids.FIELD_NAMES_KEY])
            if isinstance(raw.get(field_ids.FIELD_NAMES_KEY), dict)
            else None
        ),
        legacy=component.page_content_id is None,
    )


_AIRTABLE_BASE_RE = re.compile(r"app[A-Za-z0-9]{14,}")
_AIRTABLE_TABLE_RE = re.compile(r"tbl[A-Za-z0-9]{14,}")


def airtable_table_of(url: Any) -> tuple[str, str] | None:
    """`(base_id, table_id)` of an Airtable share URL, None when it has no
    base and table. The same matching as
    `AirtableService._parse_airtable_share_url` (not imported:
    airtable_service imports this module, so the reverse import would be
    circular), so a URL that one parses this one parses the same way. Compared instead of the URL string, so a view
    change or a reformatted URL is not a table change."""
    text = url if isinstance(url, str) else ""
    base = _AIRTABLE_BASE_RE.search(text)
    table = _AIRTABLE_TABLE_RE.search(text)
    if not base or not table:
        return None
    return base.group(0), table.group(0)


def update_airtable_component_config(
    db: Session,
    link: str,
    *,
    source_url: Any = _UNSET,
    pat: Any = _UNSET,
    personalize_enabled: Any = _UNSET,
    personalize_column: Any = _UNSET,
    program_filter_enabled: Any = _UNSET,
    program_filter_column: Any = _UNSET,
    access_control: Any = _UNSET,
    access: ViewerAccess | None = None,
    session: Any = None,
) -> dict[str, Any] | None:
    """Write one or more protected fields. Arguments left at `_UNSET` are
    untouched, so a caller can update a single field without resending the
    rest (and, critically, without having to resend a PAT it cannot read).

    plan_lock_propagation_2026-09-08.md §5.3 — this endpoint had NO
    `require_edit` gate at all before this plan, despite being called
    inside the canvas Save wave (`handleSave` step 4): "add both gates
    here, or a stale session keeps a live door into widget config." BOTH
    gates means the full mechanical pair (`require_edit` then
    `require_live_session`), the same as every other mirrored site — NOT
    decision 6's ancestor-only treatment (`update_component_content`'s own
    docstring), because this write is part of the SAME save wave the
    canvas save's own token already covers, not a standalone per-widget
    editor with no session of its own.

    Token encryption (plan_airtable_pat_encryption_2026-12-08.md §4.2): an
    incoming token starting with `enc:` is a `ValueError` (400), nothing
    written. The incoming token is compared with the DECRYPTED stored one;
    only a token that changes is encrypted (`secret_box.encrypt_secret`, in
    clear while no key is configured), so a resend leaves the stored bytes,
    `patUpdatedAt`, `fieldNames` and the persistence signature alone. A
    stored value that can't be read counts as different from any token, so
    re-entering it replaces it. A legacy clear value is never re-encrypted
    here (the migration script does that).

    `pat` has three-way semantics, because "leave it alone" and "clear it"
    must be distinguishable in a write-only field:
      * omitted, or an empty/whitespace string → preserve the stored token
        (what the UI sends when the admin edited other fields but did not
        type a new token);
      * a non-empty string → replace, refreshing `patUpdatedAt`;
      * an explicit ``None`` → clear the token and its timestamp.

    Program filter (plan_airtable_program_filter_2026-11-25.md §4.1, D9):
    when this call sends `program_filter_enabled` or `program_filter_column`,
    the RESULTING state (stored values overlaid with this partial update)
    must not be "on with a blank field". The two settings can arrive in
    separate requests, so the check is on the result, not on the request.
    It raises `ValueError` before anything is written, so the WHOLE update
    is rejected (a new token, URL or access_control sent with it included)
    and the router turns it into a 400. A call that sends neither setting is
    never checked, and turning the filter off is always allowed (the saved
    field is kept).

    Returns the updated config (same shape as get_airtable_component_config),
    or None if the link is unknown / not an airtable widget.
    """
    component = _airtable_component_by_link(db, link)
    if component is None:
        return None

    require_edit(access, ("component", component.id))
    _require_live_session(db, session, ("component", component.id))

    try:
        if pat is not _UNSET:
            reject_encrypted_token_input(pat)

        # RAW: this reads the blob in order to write it back. Reading the
        # sanitised view would drop the stored `pat` from `data` and so
        # delete the token whenever any OTHER field is updated.
        data = dict(_raw_component_data(db, component))

        # The stored token in clear, read once (it may be ciphertext). None
        # when nothing is stored or it can't be read: then any incoming
        # token is a change. Only read when this call sends `pat`.
        stored_clear = (
            secret_box.decrypt_secret(data.get("pat"), context=_pat_log_context(component))
            if pat is not _UNSET
            else None
        )

        # D9, checked BEFORE any field is applied or written.
        if program_filter_enabled is not _UNSET or program_filter_column is not _UNSET:
            resulting_enabled = (
                bool(program_filter_enabled)
                if program_filter_enabled is not _UNSET
                else bool(data.get("programFilterEnabled"))
            )
            resulting_column = (
                program_filter_column
                if program_filter_column is not _UNSET
                else data.get("programFilterColumn")
            )
            if resulting_enabled and not str(resulting_column or "").strip():
                raise ValueError(PROGRAM_FILTER_FIELD_REQUIRED_MESSAGE)

        if source_url is not _UNSET:
            new_url = (source_url or "").strip()
            # Field IDs belong to one table (plan_airtable_field_ids F11, owner
            # 2026-11-30): on a move to another base or table the old table's
            # names are dropped; the panel resets the field settings itself
            # (FI-6) and the config-save sync rebuilds `fieldNames` from the
            # new table. No schema read and no rejection here. A view change
            # on the same table changes nothing.
            if airtable_table_of(data.get("sourceUrl")) != airtable_table_of(new_url):
                data.pop(field_ids.FIELD_NAMES_KEY, None)
            data["sourceUrl"] = new_url

        if personalize_enabled is not _UNSET:
            data["personalizeEnabled"] = bool(personalize_enabled)

        # Both columns are translated against the blob BEFORE either is
        # written, so each sees the IDs the stored settings hold.
        new_personalize_column = (
            _translate_config_field(
                data, "personalizeColumn", (personalize_column or "").strip() or None
            )
            if personalize_column is not _UNSET
            else _UNSET
        )
        new_program_filter_column = (
            _translate_config_field(
                data, "programFilterColumn", (program_filter_column or "").strip() or None
            )
            if program_filter_column is not _UNSET
            else _UNSET
        )

        if new_personalize_column is not _UNSET:
            data["personalizeColumn"] = new_personalize_column

        if program_filter_enabled is not _UNSET:
            data["programFilterEnabled"] = bool(program_filter_enabled)

        if new_program_filter_column is not _UNSET:
            data["programFilterColumn"] = new_program_filter_column

        # `fieldNames` is the record that THIS widget's token read the field
        # list (plan_airtable_field_ids §4.2). A token that is replaced or
        # cleared has read nothing yet, so the record goes with the old one
        # and the config-save sync writes it again once the new token has
        # read the list. Without this, a sync that gets no answer (cache
        # off, rate limit) would leave the old token's record standing. A
        # widget holding IDs keeps it: it can't go back to names, and these
        # are its last known labels (§4.3).
        token_replaced = pat is not _UNSET and (
            pat is None or (str(pat).strip() and str(pat).strip() != stored_clear)
        )
        if token_replaced and not field_ids.holds_field_ids(data):
            data.pop(field_ids.FIELD_NAMES_KEY, None)

        if pat is not _UNSET:
            if pat is None:
                data.pop("pat", None)
                data.pop("patUpdatedAt", None)
            elif str(pat).strip():
                new_pat = str(pat).strip()
                # Only stamp when the token actually CHANGES. The client may
                # resend the same value (it still round-trips in the widget
                # blob until the read-side strip lands), and bumping the
                # timestamp on every save would turn "when was this token last
                # rotated" into "when was this widget last saved" — destroying
                # the one signal that makes a write-only PAT auditable.
                #
                # Compared with the DECRYPTED stored token, and encrypted
                # only here, on a change: the ciphertext differs on every
                # call (a random nonce), so re-encrypting an unchanged token would change the
                # stored bytes and with them the persistence signature
                # (an Agent re-index on every save).
                if new_pat != stored_clear:
                    data["pat"] = secret_box.encrypt_secret(new_pat)
                    data["patUpdatedAt"] = _utc_now().isoformat()

        if access_control is not _UNSET:
            # §4.2 (plan_airtable_chart_widget_2026-08-13.md) — this endpoint
            # is the ONLY place an airtable-like widget's access_control can
            # be written (the canvas save protects it, see
            # AIRTABLE_PROTECTED_DATA_FIELDS). It used to be checked against
            # the gridstack's resolved ceiling; there is no ceiling any more,
            # so the value is stored as given.
            component.access_control = access_control

        _write_component_data(db, component, data)
        db.flush()
        sync_component_links(db, component)
        db.commit()

        config = get_airtable_component_config(db, link)
        if config is not None:
            config["search_updates"] = [
                {"component_id": component.id, "action": "upsert"}
            ]
        return config

    except Exception:
        db.rollback()
        raise


def update_component_content(
    db: Session,
    link: str,
    *,
    title: Any = _UNSET,
    description: Any = _UNSET,
    data: Any = _UNSET,
    access: ViewerAccess | None = None,
    session: Any = None,
) -> dict[str, Any] | None:
    """Write one component's own content fields, addressed by its stable
    `link`. Arguments left at `_UNSET` are untouched, so a caller can change
    a title without resending the widget's whole data blob.

    §6.7 of plan_access_control_algorithm_2026-08-27.md — THE RULE THIS
    EXISTS FOR: *a caller whose edit region begins at a component writes
    through a per-component endpoint, never through `PUT /{id}/content`.*

    WHY THE CANVAS SAVE CANNOT BE USED FOR THIS. `update_tab_content_v2` is a
    whole-gridstack diff: it compares EVERY component on the canvas against
    the payload, and **components absent from the payload are deleted**.
    Routing a component-scoped editor through it therefore puts every sibling
    in the request body, which is wrong twice over — they can rewrite widgets
    they hold no grant on, and they can delete those widgets by simply
    omitting them. This function reads and writes exactly one row (plus that
    row's own `page_content`), so a sibling cannot be touched by a request
    that never mentions it, and nothing is ever deleted.

    Same shape as `update_airtable_component_config` above, which §6.7 names
    as the sanctioned precedent: named fields, one component, addressed by
    `link`, `_UNSET` to keep "not sent" and "set to null" distinguishable.

    ── WHAT IS DELIBERATELY NOT WRITABLE HERE ───────────────────────────────

    `x` / `y` / `width` / `height` — **repositioning is NOT implemented, on
    purpose.** §11.3 defers it pending team discussion and §6.7 says so
    twice: position is a property of the canvas, and the canvas belongs to
    the tab, so whether a one-widget editor may relocate their widget inside
    someone else's arrangement is a product question that is not settled. It
    is additive once this endpoint exists (a four-column write plus a
    box-intersection check against siblings), so nothing is lost by leaving
    it out. **Do not add it because a caller asks; it needs the decision
    first.**

    `access_control` — authorization, not content. §6.3 routes "edit `n`'s
    grants" through the grants surface with its own delegation gate, not
    through a content write. Adding it here would give a component-scoped
    editor a second door to the very ACL that gates their own widget.
    (Airtable-like widgets already have a single sanctioned door for theirs:
    `update_airtable_component_config`.)

    `type` — a type change re-interprets the stored blob, and it is the only
    route by which the `restricted` redaction sentinel could reach
    `components.type`. The request schema is `extra="forbid"`, so a client
    that naively posts a whole serialized widget entry (which carries
    `type`, `link` and the layout keys) gets a 422 rather than a partial
    write. See the sentinel guard below, which is the second half of that.

    ── AUTHORIZATION: EDIT(N), THEN A LIVE SESSION ──────────────────────────

    Updated by project_ac_enforcement_gap.md item 2, which is the "§10 flips
    enforcement" trigger the paragraph below used to point at — this
    function and `update_tab_content_v2` gained the grant check TOGETHER, as
    promised, via the same `require_edit(access, node)` call shape. Kept
    here rather than deleted, because the reasoning for what is STILL not
    checked still matters:

      * **Grant check: now live.** `require_edit` below raises
        `NodeNotViewableError` (404) or `NodeNotEditableError` (403) against
        this component's OWN node — `("component", component.id)` — the
        §6.3 "change a canvas, widget config, or text → n" row. `access=None`
        (every caller that predates this change, and any future internal
        caller that never intended to gate its own write) is a no-op, so
        this is additive for every caller that opts in by passing one.
      * **Lock check — one gate for every row, since 2026-09-17.** The
        2026-09-16 TTL fix put an ordinary widget's write behind the same
        `require_live_session` gate the whole-canvas save has (a session
        that is never validated on write is one whose TTL means nothing —
        a modal whose lock had expired an hour ago still saved), and kept
        decision 6's tokenless ancestor-only check for SBN descendants
        because the SBN editor took no lock. plan_component_locking_and_sbn
        _2026-09-17.md reverses that scope-out: every real component — SBN
        members included — is now its own lock node (decision A), every
        SBN write carries a session, and the branch is gone exactly as its
        own last sentence anticipated. The gate is on THIS component's own
        node; `lock_node_of` resolves it to the row itself, so the session
        chain is `[component, (SBN parents…), canvas, tab, nav_tab]` — a
        narrow editor's own widget token passes, an SBN root/sub-tab
        session covers its subtree, and an admin's canvas-edit-mode token
        one hop up passes as it always has for sub-grid widgets. A missing,
        expired, or taken-over token is refused with its own §5.5 code so
        the client can offer re-acquire & retry.

    Returns the updated component view, or None for an unknown `link` (404 at
    the router). Raises ValueError — 400 — for a link that resolves to
    something with no content of its own to write.
    """
    link = (link or "").strip()
    if not link:
        return None

    component = db.query(ComponentV2).filter(ComponentV2.link == link).first()
    if component is None:
        return None

    # Checked BEFORE the type-specific rejections below (sentinel/mirror/
    # representation), not after: a caller who cannot edit this component
    # should not learn what KIND of unwritable thing it is as a side effect
    # of being refused. `("component", component.id)` is this row's own AC
    # node regardless of its `type` — mirrors and gridstack-representation
    # rows are still ordinary "component" nodes in the tree (§3.1), even
    # though none of them accept a content write.
    require_edit(access, ("component", component.id))
    # See "Lock check — one gate for every row" in this function's own
    # docstring. `session=None` is the internal-caller no-op, same as
    # `access=None` above.
    _require_live_session(db, session, ("component", component.id))

    # THE REDACTION SENTINEL, GUARDED ON ITS OWN RATHER THAN INHERITED.
    # `update_tab_content_v2` got its own guard on 2026-08-30, and §6.7 is
    # explicit that each write path must hold independently ("the canvas save
    # must hold on its own"), so this one does not lean on that one.
    #
    # Two halves, because the sentinel can arrive two ways:
    #  - INBOUND, as `type: 'restricted'` in the body. Closed structurally:
    #    `type` is not a field on the request schema and the schema forbids
    #    extras, so such a body is a 422 before reaching here.
    #  - STORED, as a row whose own type is already the sentinel. That row
    #    should not exist — nothing persists it — but if one ever did,
    #    writing content into it would be operating on a redaction artifact
    #    and would make a real widget's replacement permanent. Refused.
    #
    # Note the trap this deliberately does NOT repeat: stripping sentinels
    # client-side does not preserve a widget on the CANVAS path, it DELETES
    # it, because the delete pass keys on a missing key. That trap is
    # specific to the whole-canvas diff and cannot arise here — this function
    # has no delete pass at all.
    if component.type == RESTRICTED_WIDGET_TYPE:
        raise ValueError(
            "This component is a redaction sentinel and cannot be written to"
        )

    # A mirror holds no content of its own — its only persisted state is
    # `target_link` in `props`, and everything it renders is resolved from
    # its target at read time (`_serialize_component`). `_write_component_data`
    # documents that it is never called for a mirror. Editing "a mirror's
    # content" means editing the target, which the caller addresses by the
    # TARGET's link.
    if component.type == MIRROR_WIDGET_TYPE:
        raise ValueError(
            "This link points at a mirror, which has no content of its own — "
            "write to the target component instead"
        )

    # A gridstack's self-representation row (`current_grid_id`) stands in for
    # a sub-tab, not a widget. It is excluded from every canvas query and has
    # no page_content; writing a data blob into it would invent content for
    # something that never renders one.
    if component.type in GRIDSTACK_REPRESENTATION_TYPES:
        raise ValueError(
            "This link points at a sub-tab representation, not a widget"
        )

    try:
        before_signature = _component_persistence_signature(db, component)

        if title is not _UNSET:
            component.title = title

        if description is not _UNSET:
            component.description = description

        if data is not _UNSET:
            incoming = data if isinstance(data, dict) else {}
            if component.type in AIRTABLE_LIKE_WIDGET_TYPES:
                # NOT OPTIONAL, and the reason is the same one
                # AIRTABLE_PROTECTED_DATA_FIELDS spells out at its
                # definition: this path's authorization is edit(n) — same as
                # the canvas save (project_ac_enforcement_gap.md item 2) — not
                # a PAT-specific check. Without this, a plain content write
                # would clobber the stored PAT with whatever the client sent (or
                # with nothing), and would let a caller flip
                # `personalizeEnabled` / `sourceUrl` — the fields that decide
                # what rows the Airtable endpoints will serve. RAW, not the
                # sanitised view: the sanitised one has `pat` stripped, so
                # preserving from it would delete the token on every save.
                incoming = _apply_airtable_protection(
                    _raw_component_data(db, component), incoming
                )
            _write_component_data(db, component, incoming)

        db.flush()
        changed = before_signature != _component_persistence_signature(db, component)
        if changed:
            sync_component_links(db, component)
        db.commit()

        response: dict[str, Any] = {
            "link": component.link,
            "type": component.type,
            "title": component.title,
            "description": component.description,
            "data": _resolve_component_data(db, component),
            "sbn": _sbn_node_info(db, component),
        }
        # Same convention as `update_sbn_content`, the other single-component
        # content write: emit a receipt only when persisted state actually
        # changed, so a no-op save does not churn the search index.
        response["search_updates"] = (
            _search_update_receipts({component.id: "upsert"}) if changed else []
        )
        return response

    except Exception:
        db.rollback()
        raise


def _get_gridstack_ancestor_chain(db: Session, gridstack: GridstackV2) -> list[str]:
    """Root-first ordered `document_id`s from the root's immediate child
    down to (and including) `gridstack` itself — i.e. the sequence of SGS/
    nav-tree sub-tab clicks needed to reach `gridstack`'s own canvas. Empty
    if `gridstack` is already the root (`_is_root`)."""
    chain: list[str] = []
    current: GridstackV2 | None = gridstack
    while current is not None and current.parent_id is not None:
        chain.append(current.document_id)
        current = db.query(GridstackV2).filter(GridstackV2.id == current.parent_id).first()
    chain.reverse()
    return chain


def _get_sbn_ancestor_chain(db: Session, component: ComponentV2) -> list[str]:
    """Root-first ordered component `link`s from the top-level Super Block
    Note widget down to (and including) `component` itself. Empty if
    `component` isn't an SBN descendant (`super_blocknote_id is None`) —
    i.e. it's already a top-level canvas widget, addressed directly via its
    own gridstack location instead."""
    if component.super_blocknote_id is None:
        return []
    chain: list[str] = [component.link]
    current = component
    while current.super_blocknote_id is not None:
        current = db.query(ComponentV2).filter(ComponentV2.id == current.super_blocknote_id).first()
        if current is None:
            break
        chain.append(current.link)
    chain.reverse()
    return chain


def get_component_by_link_for_access_check_v2(db: Session, link: str) -> ComponentV2 | None:
    """Returns the raw component row for `link` — None for an unknown link,
    or one that points at a mirror (same cycle-prevention convention as
    `resolve_component_location_v2`, which this is meant to be called
    alongside: a mirror is never a navigable "original", so it's never a
    visibility-checkable target either).

    Lets a caller (the `.../location` router) run its own visibility check
    against the component's own `access_control` BEFORE calling
    `resolve_component_location_v2` — keeping the permission decision in the
    router rather than teaching the resolver itself about the caller's
    identity."""
    link = (link or "").strip()
    if not link:
        return None
    component = db.query(ComponentV2).filter(ComponentV2.link == link).first()
    if component is None or component.type == MIRROR_WIDGET_TYPE:
        return None
    return component


def resolve_component_location_v2(db: Session, link: str) -> dict[str, Any] | None:
    """Resolves a component's `link` into the full path needed to navigate
    to and locate it in the UI — backs the mirror widget's "jump to
    original" affordance. Returns None for an unknown link, or one that
    points at a mirror itself (same cycle-prevention convention as
    `get_component_by_link_v2` — a mirror is never a navigable "original").

    Callers reachable from outside the app (the `.../location` router) must
    run their own visibility check first, via
    `get_component_by_link_for_access_check_v2` — this function performs
    none itself, matching `get_component_by_link_v2`'s existing contract."""
    link = (link or "").strip()
    if not link:
        return None
    component = db.query(ComponentV2).filter(ComponentV2.link == link).first()
    if component is None or component.type == MIRROR_WIDGET_TYPE:
        return None

    sbn_path = _get_sbn_ancestor_chain(db, component)
    # An SBN descendant's own gridstack_id is its SBN root's — see
    # ComponentV2's docstring — so the gridstack/tab lookup below must
    # always resolve against the top-level widget, not the descendant.
    top_level_component = component
    if sbn_path:
        top_level_component = db.query(ComponentV2).filter(ComponentV2.link == sbn_path[0]).first()
        if top_level_component is None:
            return None

    gridstack = (
        db.query(GridstackV2).filter(GridstackV2.id == top_level_component.gridstack_id).first()
    )
    if gridstack is None:
        return None

    root_tab = _get_root_tab(db, gridstack)
    if root_tab is None:
        return None

    # A tab VARIANT is itself a TabV2 with parent_tab_id set (see
    # create_tab_variant_v2), and it owns its own root gridstack — so for a
    # component living inside a variant, `_get_root_tab` returns the VARIANT
    # row, not the tab shown in the tab bar. Report the two separately: the
    # real root to switch to, and the variant to select once there.
    #
    # Collapsing them (returning only the variant) is what made
    # cross-variant navigation land on the wrong canvas: the frontend looks
    # `rootTabDocumentId` up in its root-tab list, which excludes variants,
    # finds nothing, gives up, and leaves the user on whichever variant is
    # active by default — the first one. That silently *looks* correct
    # whenever the target happens to live in the first variant.
    variant_document_id = None
    if root_tab.parent_tab_id is not None:
        variant_document_id = root_tab.document_id
        parent_tab = db.query(TabV2).filter(TabV2.id == root_tab.parent_tab_id).first()
        if parent_tab is None:
            return None
        root_tab = parent_tab

    nav_tab_document_id = None
    if root_tab.nav_tab_id is not None:
        nav_tab = db.query(NavTabV2).filter(NavTabV2.id == root_tab.nav_tab_id).first()
        nav_tab_document_id = nav_tab.document_id if nav_tab is not None else None

    return {
        "rootTabDocumentId": root_tab.document_id,
        "variantDocumentId": variant_document_id,
        "navTabDocumentId": nav_tab_document_id,
        "gridstackPath": _get_gridstack_ancestor_chain(db, gridstack),
        "sbnPath": sbn_path,
        "componentLink": component.link,
    }


# ---------------------------------------------------------
# Read API
# ---------------------------------------------------------

def get_root_tabs_v2(
    db: Session,
    nav_tab_id: int | None = None,
    *,
    access: ViewerAccess | None = None,
    lock_view: Any = None,  # see `_format_tab_summary`'s identical param comment
) -> list[dict[str, Any]]:
    # A root gridstack whose owning TabV2 itself has parent_tab_id set is a
    # tab variant, not a top-level tab — it must only ever surface via
    # get_tab_variants_v2, never duplicated into the main tab bar.
    #
    # `nav_tab_id` defaults to None, which preserves the historical unscoped
    # behaviour — every root across every nav tab. GET /v2/tabs/root and the
    # mirror picker rely on that default; only the scoped
    # GET /v2/nav-tabs/{document_id}/tabs endpoint passes a value.
    query = (
        db.query(GridstackV2)
        .join(TabV2, GridstackV2.parent_tab_id == TabV2.id)
        .filter(GridstackV2.parent_id.is_(None), TabV2.parent_tab_id.is_(None))
    )
    if nav_tab_id is not None:
        query = query.filter(TabV2.nav_tab_id == nav_tab_id)
    root_gridstacks = query.all()
    summaries = [_format_tab_summary(db, g, access=access, lock_view=lock_view) for g in root_gridstacks]
    # §5.2: `visible` gates the CHROME — an invisible root tab must not
    # appear in the tab bar at all, not merely render disabled. `access is
    # None` (an internal caller with no user context) skips this filter
    # entirely, matching every other caller of this function unchanged.
    if access is not None:
        summaries = [s for s in summaries if s["view"]]
    summaries.sort(key=lambda s: (s["order"], s["id"] or 0))
    return summaries


def get_tab_variants_v2(
    db: Session,
    parent_document_id: str,
    *,
    access: ViewerAccess | None = None,
    lock_view: Any = None,  # see `_format_tab_summary`'s identical param comment
) -> list[dict[str, Any]] | None:
    parent_gridstack = get_gridstack_by_document_id(db, parent_document_id)
    if parent_gridstack is None or not _is_root(parent_gridstack):
        return None
    parent_tab = _get_root_tab(db, parent_gridstack)
    if parent_tab is None:
        return None
    # The parent itself must be visible, or listing its variants leaks more
    # than the accepted §5.2 reveal does (it would expose "these variants
    # exist" for a node the caller cannot even see the existence of). Same
    # None-means-404 convention every other function below uses.
    if access is not None and not access.verdict(("tab", parent_tab.id)).view:
        return None

    variant_tabs = db.query(TabV2).filter(TabV2.parent_tab_id == parent_tab.id).all()
    summaries: list[dict[str, Any]] = []
    for variant_tab in variant_tabs:
        variant_gridstack = (
            db.query(GridstackV2)
            .filter(GridstackV2.parent_tab_id == variant_tab.id, GridstackV2.parent_id.is_(None))
            .first()
        )
        if variant_gridstack is None:
            continue
        summaries.append(_format_tab_summary(db, variant_gridstack, access=access, lock_view=lock_view))

    if access is not None:
        summaries = [s for s in summaries if s["view"]]
    summaries.sort(key=lambda s: (s["order"], s["id"] or 0))
    return summaries


def _migrate_root_content_to_variant(
    db: Session,
    root_gridstack: GridstackV2,
    variant_gridstack: GridstackV2,
    variant_tab: TabV2,
) -> None:
    """Move a root tab's entire canvas into its first variant's gridstack.

    Once any variant exists, the root's own canvas is no longer rendered (the
    variant shown in its place is — see DashboardV2Page), so on the 0->1
    transition the root's content must move into this first variant or it's
    stranded (reachable only by deleting the variant). Mirrors the same
    "first child adopts the content, container is left empty" pattern already
    used by SGS's own 0->1 sub-tab migration and the SBN root-content
    transplant.

    Two things carry the content, and they're structural, not a serialized
    blob — which is exactly why the frontend `updateTabContentV2` path can't
    do this (it only diffs top-level widgets within one gridstack):
      1. Direct child gridstacks (the root's SGS sub-tab subtree) are
         re-parented onto the variant's gridstack. Their descendants keep
         their own parent_id chain but all adopt the variant tab as their
         owning tab (parent_tab_id) — matching move_tab_by_document_id_v2's
         cascade on an ordinary move.
      2. Top-level components sitting directly on the root canvas are moved
         across. Super Block Note descendants (super_blocknote_id set) aren't
         top-level and are skipped here, but cascade with their SBN root via
         _cascade_gridstack_id_to_sbn_descendants (same rule as the by-link
         re-parenting branch in update_tab_content_v2).
    The root gridstack is left empty — a pure container from then on.
    """
    child_gridstacks = (
        db.query(GridstackV2).filter(GridstackV2.parent_id == root_gridstack.id).all()
    )
    for child in child_gridstacks:
        child.parent_id = variant_gridstack.id
        child.parent_tab_id = variant_tab.id
        for descendant_id in get_descendant_gridstack_ids(db, child.id):
            descendant = db.query(GridstackV2).filter(GridstackV2.id == descendant_id).first()
            if descendant is not None:
                descendant.parent_tab_id = variant_tab.id

    top_level_components = (
        db.query(ComponentV2)
        .filter(
            ComponentV2.gridstack_id == root_gridstack.id,
            ComponentV2.super_blocknote_id.is_(None),
            ComponentV2.type.notin_(GRIDSTACK_REPRESENTATION_TYPES),
        )
        .all()
    )
    for component in top_level_components:
        component.gridstack_id = variant_gridstack.id
        _cascade_gridstack_id_to_sbn_descendants(db, component.id, variant_gridstack.id)


def create_tab_variant_v2(
    db: Session,
    parent_document_id: str,
    title: str,
    access_control: dict[str, Any] | None = None,
    order: int | None = None,
    *,
    access: ViewerAccess | None = None,
    session: Any = None,
) -> dict[str, Any]:
    try:
        title = _validate_title(title)
        if not title:
            raise ValueError("Title is required")
        parent_document_id = _validate_document_id_value(parent_document_id, "parentDocumentId")
        order = _validate_order(order)

        parent_gridstack = get_gridstack_by_document_id(db, parent_document_id)
        if parent_gridstack is None or not _is_root(parent_gridstack):
            raise ValueError("Parent tab does not exist")

        # plan §6.3 "create a child of n" → n: creating a variant is a new
        # TAB node whose parent is the ROOT tab addressed by
        # `parent_document_id` — structurally identical to the sub-tab
        # branch of `create_tab_v2` below, just on the variant axis instead
        # of the gridstack-nesting one (project_ac_enforcement_gap.md item 2
        # §2's resolved reading: root vs. variant creation are the same
        # case, both "create a child of n"). Checked before the sibling-title
        # uniqueness query below so a caller without edit never learns
        # whether a title collision exists.
        require_edit(access, resolve_gridstack_node(db, parent_gridstack))
        _require_live_session(db, session, resolve_gridstack_node(db, parent_gridstack))

        parent_tab = _get_root_tab(db, parent_gridstack)
        if parent_tab is None:
            raise ValueError("Parent tab does not exist")

        if parent_tab.parent_tab_id is not None:
            raise ValueError("A tab variant cannot itself have tab variants")

        existing = (
            db.query(TabV2)
            .filter(TabV2.parent_tab_id == parent_tab.id, TabV2.title == title)
            .first()
        )
        if existing is not None:
            raise ValueError("A tab variant with this title already exists under the same parent")

        # The first variant created under a root adopts the root's entire
        # existing canvas (see _migrate_root_content_to_variant); later
        # variants start blank. Determine this before the new variant row is
        # added below so the count reflects only pre-existing variants.
        is_first_variant = (
            db.query(TabV2).filter(TabV2.parent_tab_id == parent_tab.id).count() == 0
        )

        now = _utc_now()
        new_tab = TabV2(
            document_id=_generate_id(),
            title=title,
            order=order,
            # Whatever the caller asked for, or nothing. A variant used to
            # inherit its parent tab's access_control; there is no
            # inheritance any more.
            access_control=access_control,
            locked=False,
            locked_by="",
            parent_tab_id=parent_tab.id,
            # A variant carries the same nav_tab_id as its parent tab — it is
            # not an independent placement (see NavTabV2's docstring).
            nav_tab_id=parent_tab.nav_tab_id,
            created_at=now,
            updated_at=now,
        )
        db.add(new_tab)
        db.flush()

        new_gridstack = GridstackV2(
            document_id=new_tab.document_id,
            name=title,
            # The first variant inherits the root gridstack's settings (e.g.
            # the SGS tab-bar position) since it adopts the root's whole
            # canvas; later variants start with a blank settings dict.
            settings=dict(parent_gridstack.settings or {}) if is_first_variant else {},
            position=order,
            parent_id=None,
            parent_tab_id=new_tab.id,
        )
        db.add(new_gridstack)
        db.flush()
        _create_gridstack_component(db, new_gridstack)

        if is_first_variant:
            _migrate_root_content_to_variant(db, parent_gridstack, new_gridstack, new_tab)

        affected_component_ids = _component_ids_for_gridstack_tree(db, new_gridstack)
        db.commit()
        # Echo the real view/edit so the frontend never falls back to its
        # legacy role check (plan_login_airtable_removal_2026-10-31.md Step 3).
        response = _format_tab_summary(
            db, new_gridstack, access=refreshed_viewer_access(db, access)
        )
        response["search_updates"] = [
            {"component_id": component_id, "action": "upsert"}
            for component_id in affected_component_ids
        ]
        return response

    except Exception:
        db.rollback()
        raise


def reorder_tab_variants_v2(
    db: Session,
    parent_document_id: str,
    ordered_document_ids: list[str],
    *,
    access: ViewerAccess | None = None,
    holder: str | None = None,
) -> list[dict[str, Any]] | None:
    try:
        parent_gridstack = get_gridstack_by_document_id(db, parent_document_id)
        if parent_gridstack is None or not _is_root(parent_gridstack):
            return None

        # plan §6.3 "reorder n → parent(n)": each variant's parent is the
        # SAME root tab `create_tab_variant_v2` above checks edit(n) on — a
        # variant-reorder touches only the ORDER column of existing sibling
        # rows, never their own content, which is squarely "changes the
        # parent's arrangement of its children" (project_ac_enforcement_gap.md
        # item 2 §2). `resolve_gridstack_node` on `parent_gridstack` (a ROOT
        # gridstack) already returns that tab's own node directly.
        require_edit(access, resolve_gridstack_node(db, parent_gridstack))

        parent_tab = _get_root_tab(db, parent_gridstack)
        if parent_tab is None:
            return None

        variants_by_document_id = {
            v.document_id: v
            for v in db.query(TabV2).filter(TabV2.parent_tab_id == parent_tab.id).all()
        }
        for doc_id in ordered_document_ids:
            if doc_id not in variants_by_document_id:
                raise ValueError(f"{doc_id} is not a tab variant of this tab")

        # plan_lock_propagation_2026-09-08.md §5.4, decision 9 — one of the
        # two dedicated reorder endpoints named explicitly there: session-
        # EXEMPT (no token), but refused if any variant BEING REORDERED
        # (exactly `ordered_document_ids`, not necessarily every variant
        # under the parent) is held fresh by someone else. `holder=None`
        # (no check requested) matches every other optional identity/
        # session param in this module.
        if holder:
            from app.services import edit_lock_service

            edit_lock_service.refuse_if_any_held(
                db,
                [("tab", variants_by_document_id[doc_id].id) for doc_id in ordered_document_ids],
                holder,
            )

        for index, doc_id in enumerate(ordered_document_ids):
            variant_tab = variants_by_document_id[doc_id]
            variant_tab.order = index
            variant_tab.updated_at = _utc_now()
            variant_gridstack = (
                db.query(GridstackV2)
                .filter(GridstackV2.parent_tab_id == variant_tab.id, GridstackV2.parent_id.is_(None))
                .first()
            )
            if variant_gridstack is not None:
                variant_gridstack.position = index

        db.commit()
        # Position is UI-only. Component ingestion does not store variant
        # order, so reordering must not create a Qdrant update job.
        return get_tab_variants_v2(db, parent_document_id)

    except Exception:
        db.rollback()
        raise


def get_tab_children_v2(
    db: Session,
    document_id: str,
    *,
    access: ViewerAccess | None = None,
    lock_view: Any = None,  # see `_format_tab_summary`'s identical param comment
) -> list[dict[str, Any]] | None:
    gridstack = get_gridstack_by_document_id(db, document_id)
    if gridstack is None:
        return None
    # Same fail-closed convention as get_tab_variants_v2 above: a caller who
    # cannot see `gridstack` itself does not get to learn what is under it.
    if access is not None and not access.verdict(resolve_gridstack_node(db, gridstack)).view:
        return None

    children = (
        db.query(GridstackV2)
        .filter(GridstackV2.parent_id == gridstack.id)
        .all()
    )
    summaries = [_format_tab_summary(db, c, access=access, lock_view=lock_view) for c in children]
    if access is not None:
        summaries = [s for s in summaries if s["view"]]
    summaries.sort(key=lambda s: (s["order"], s["id"] or 0))
    return summaries


def get_tab_content_v2(
    db: Session, document_id: str, *, access: ViewerAccess | None = None
) -> dict[str, Any] | None:
    gridstack = get_gridstack_by_document_id(db, document_id)
    if gridstack is None:
        return None
    if access is not None and not access.verdict(resolve_gridstack_node(db, gridstack)).view:
        return None
    content = _format_page_content(db, gridstack)
    if access is not None:
        content["content"] = _apply_visibility_to_content(content["content"], access=access)
    return content


def get_tab_workspace_v2(
    db: Session,
    document_id: str,
    *,
    access: ViewerAccess | None = None,
    lock_view: Any = None,  # see `_format_tab_summary`'s identical param comment
) -> dict[str, Any] | None:
    gridstack = get_gridstack_by_document_id(db, document_id)
    if gridstack is None:
        return None

    # plan §9: a deep link to a HIDDEN node fails closed as 404, same as one
    # that does not exist, so it does not confirm the node's existence — the
    # router's existing `if workspace is None: raise 404` already produces
    # that response; returning None here for "exists but invisible" is what
    # makes the two indistinguishable from outside, as designed.
    # this session: resolved unconditionally, same reasoning as
    # `_format_tab_summary`'s identical line — the workspace response needs
    # the real resource_grants node regardless of whether a caller passes
    # `access`.
    ac_node = resolve_gridstack_node(db, gridstack)
    own_verdict = None
    if access is not None:
        own_verdict = access.verdict(ac_node)
        if not own_verdict.view:
            return None

    is_root = _is_root(gridstack)
    # Fetched once here (only when root) and threaded into both
    # `_safe_locked_pair`/`_safe_access_control_for_gridstack` calls below
    # instead of each re-fetching the identical TabV2 row — see
    # `_ROOT_TAB_NOT_FETCHED`'s doc comment.
    root_tab = _get_root_tab(db, gridstack) if is_root else None

    has_variants = False
    if is_root:
        node_id = root_tab.id if root_tab else None
        title = root_tab.title if root_tab else gridstack.name
        order = root_tab.order if root_tab and root_tab.order is not None else (gridstack.position or 0)
        has_variants = _has_variants(db, root_tab.id) if root_tab is not None else False
    else:
        node_id = gridstack.id
        title = gridstack.name
        order = gridstack.position if gridstack.position is not None else 0

    parent = None
    if gridstack.parent_id is not None:
        parent_gridstack = db.query(GridstackV2).filter(GridstackV2.id == gridstack.parent_id).first()
        if parent_gridstack is not None:
            parent = {
                "id": parent_gridstack.id,
                "documentId": parent_gridstack.document_id,
                "title": parent_gridstack.name,
                "order": parent_gridstack.position if parent_gridstack.position is not None else 0,
            }

    children = (
        db.query(GridstackV2)
        .filter(GridstackV2.parent_id == gridstack.id)
        .all()
    )
    child_summaries = [_format_tab_summary(db, c, access=access, lock_view=lock_view) for c in children]
    if access is not None:
        child_summaries = [s for s in child_summaries if s["view"]]
    child_summaries.sort(key=lambda s: (s["order"], s["id"] or 0))

    locked, locked_by, locked_at = _safe_locked_triple(db, gridstack, root_tab)

    page_content = _format_page_content(db, gridstack)
    if access is not None:
        page_content["content"] = _apply_visibility_to_content(page_content["content"], access=access)

    workspace = {
        "id": node_id,
        "documentId": gridstack.document_id,
        "title": title,
        "order": order,
        "parent": parent,
        "page_content": page_content,
        "access_control": _safe_access_control_for_gridstack(db, gridstack, root_tab),
        "locked": locked,
        "locked_by": locked_by,
        "locked_at": locked_at,
        "lock_is_stale": locked and is_lock_stale(locked_at),
        "children": child_summaries,
        "has_variants": has_variants,
        "apiVersion": "v2",
        "node_kind": ac_node[0] if ac_node is not None else None,
        "node_id": ac_node[1] if ac_node is not None else None,
    }
    if own_verdict is not None:
        workspace["view"] = own_verdict.view
        workspace["edit"] = own_verdict.edit
        workspace["revealed"] = own_verdict.revealed
        workspace["edit_seed"] = own_verdict.edit_seed

    if lock_view is not None:
        from app.services.edit_lock_service import resolve_lock_node

        lock_node_state = lock_view.state_for(resolve_lock_node(gridstack))
        workspace["lock_state"] = lock_node_state.state
        workspace["lock_holder"] = lock_node_state.holder
        workspace["lock_holder_node_label"] = lock_node_state.node_label
        workspace["lock_expires_at"] = lock_node_state.expires_at
        workspace["lock_takeover_blocked"] = lock_node_state.takeover_blocked
    return workspace


# ---------------------------------------------------------
# Content write: diff incoming GridCanvasContent against existing rows
# ---------------------------------------------------------

def _cascade_gridstack_id_to_sbn_descendants(
    db: Session, component_id: int, new_gridstack_id: int
) -> list[int]:
    """When a Super Block Note's top-level widget is re-parented into a
    different gridstack (see the by-`link` re-parenting branch in
    `update_tab_content_v2`), every descendant (`super_blocknote_id` chain)
    must move with it. Several other code paths assume a whole SBN tree
    shares one `gridstack_id` and use it to find/delete the tree as a unit —
    `delete_tab_subtree_by_document_id_v2`'s own component-deletion query
    (`ComponentV2.gridstack_id == gid`) is the concrete case that surfaced
    this: without this cascade, deleting the gridstack the root moved into
    finds only the root, not its children, which still reference it via
    `super_blocknote_id` — a foreign key violation."""
    changed_ids: list[int] = []
    children = db.query(ComponentV2).filter(ComponentV2.super_blocknote_id == component_id).all()
    for child in children:
        child.gridstack_id = new_gridstack_id
        changed_ids.append(child.id)
        changed_ids.extend(
            _cascade_gridstack_id_to_sbn_descendants(db, child.id, new_gridstack_id)
        )
    return changed_ids


def _collect_sbn_descendant_ids(db: Session, component_id: int) -> list[int]:
    """Every component reachable from `component_id` via the `super_blocknote_id`
    chain, at any depth. When a Super Block Note's top-level widget is removed
    from a canvas (see the delete branch in `update_tab_content_v2`), these
    must be deleted before `component_id` itself — they still reference it via
    that self-referential FK, and deleting only the top-level row is a
    foreign key violation (the same reasoning `_cascade_gridstack_id_to_sbn_
    descendants` above documents for the re-parent case)."""
    ids: list[int] = []
    children = db.query(ComponentV2.id).filter(ComponentV2.super_blocknote_id == component_id).all()
    for (child_id,) in children:
        ids.append(child_id)
        ids.extend(_collect_sbn_descendant_ids(db, child_id))
    return ids


def _delete_component_and_page_content(db: Session, component: ComponentV2) -> None:
    if component.page_content_id is not None:
        page_content = (
            db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).first()
        )
        if page_content is not None:
            db.delete(page_content)
    db.delete(component)


def _component_persistence_signature(db: Session, component: ComponentV2) -> dict[str, Any]:
    """Return only database state that can affect this component's index.

    Comparing the committed representation here is more reliable than a
    frontend event registry: widget editors can emit multiple equivalent
    objects, while this signature changes only when persisted component
    state actually changes.
    """
    page_content: Any = None
    if component.page_content_id is not None:
        stored = (
            db.query(PageContentV2)
            .filter(PageContentV2.id == component.page_content_id)
            .first()
        )
        page_content = stored.content if stored is not None else None
    return {
        "type": component.type,
        "title": component.title,
        "description": component.description,
        "x": component.x,
        "y": component.y,
        "width": component.width,
        "height": component.height,
        "props": component.props,
        "access_control": component.access_control,
        "gridstack_id": component.gridstack_id,
        "super_blocknote_id": component.super_blocknote_id,
        "current_grid_id": component.current_grid_id,
        "page_content": page_content,
    }


def _search_update_receipts(updates: dict[int, str]) -> list[dict[str, Any]]:
    return [
        {"component_id": component_id, "action": action}
        for component_id, action in updates.items()
    ]


def _component_ids_for_gridstack_tree(
    db: Session,
    gridstack: GridstackV2,
    *,
    include_variants: bool = False,
) -> list[int]:
    """Return every component whose searchable metadata owns this path."""
    gridstack_ids = [gridstack.id, *get_descendant_gridstack_ids(db, gridstack.id)]
    if include_variants and _is_root(gridstack):
        tab = _get_root_tab(db, gridstack)
        if tab is not None:
            variants = db.query(TabV2).filter(TabV2.parent_tab_id == tab.id).all()
            for variant in variants:
                variant_gridstack = (
                    db.query(GridstackV2)
                    .filter(GridstackV2.document_id == variant.document_id)
                    .first()
                )
                if variant_gridstack is not None:
                    gridstack_ids.extend(
                        [
                            variant_gridstack.id,
                            *get_descendant_gridstack_ids(db, variant_gridstack.id),
                        ]
                    )
    rows = (
        db.query(ComponentV2.id)
        .filter(ComponentV2.gridstack_id.in_(set(gridstack_ids)))
        .all()
    )
    return [row[0] for row in rows]


def update_tab_content_v2(
    db: Session,
    document_id: str,
    content: dict[str, Any] | list[Any] | None,
    *,
    access: ViewerAccess | None = None,
    session: Any = None,
) -> dict[str, Any] | None:
    try:
        gridstack = get_gridstack_by_document_id(db, document_id)
        if gridstack is None:
            return None

        # plan §6.3 "change a canvas, widget config, or text → n": the
        # canvas save's own node is whatever `resolve_gridstack_node`
        # resolves this gridstack to (the tab itself for a root/variant
        # canvas, the sub-grid's representation component for a nested one).
        # `access=None` (every internal caller — e.g. `create_tab_v2` seeding
        # a brand-new tab's initial content) is a no-op, matching every other
        # `require_edit` call site.
        require_edit(access, resolve_gridstack_node(db, gridstack))
        # plan_lock_propagation_2026-09-08.md decision 4 / §7's advisory
        # reversal: THIS is the canvas save §12 used to leave unenforced —
        # `TestLockingStaysAdvisory` pinned that on purpose and is reversed
        # by this exact call (see the class's new docstring in
        # tests/test_tab_locking.py). `session=None` mirrors `access=None`.
        _require_live_session(db, session, resolve_gridstack_node(db, gridstack))

        search_updates: dict[int, str] = {}
        incoming = content if isinstance(content, dict) else {}
        incoming_layout = {entry.get("id"): entry for entry in (incoming.get("layout") or [])}
        incoming_widgets = incoming.get("widgets") or {}

        # Excludes Super Block Note descendants (super_blocknote_id set) and
        # the gridstack's own self-representation component (current_grid_id)
        # — both share this gridstack_id but are never part of the top-level
        # canvas diff; without this filter, every save of an unrelated
        # top-level widget would see them as "removed" (never present in
        # incoming_widgets, which only ever carries top-level entries) and
        # delete them. Matches _serialize_gridstack_content's same filter.
        existing_components = {
            str(c.id): c
            for c in db.query(ComponentV2)
            .filter(
                ComponentV2.gridstack_id == gridstack.id,
                ComponentV2.super_blocknote_id.is_(None),
                ComponentV2.type.notin_(GRIDSTACK_REPRESENTATION_TYPES),
            )
            .all()
        }

        incoming_ids = set(incoming_widgets.keys())

        # A Task Manager / Task Flow that still has tasks / flows can't be deleted: refuse the
        # whole save before any deletion step (SBN descendants included).
        removed_component_ids: list[int] = []
        for existing_id, component in existing_components.items():
            if existing_id not in incoming_ids:
                removed_component_ids.append(component.id)
                removed_component_ids.extend(_collect_sbn_descendant_ids(db, component.id))
        assert_no_linked_tasks(db, removed_component_ids)
        assert_no_linked_flows(db, removed_component_ids)

        # Delete components removed from the canvas. A removed component may
        # be a Super Block Note's top-level widget, in which case its whole
        # descendant tree (`super_blocknote_id` chain) must go first — those
        # rows still reference it via that self-referential FK, and deleting
        # only the top-level row is a foreign key violation. Descendant ids
        # are always strictly higher than their SBN parent's (a child can't
        # reference a parent that doesn't exist yet), so deleting in
        # descending-id order is child-before-parent; flushing each delete
        # forces SQLAlchemy to execute them in that order rather than batching
        # same-table deletes into one arbitrary-order executemany (same
        # reasoning as delete_tab_subtree_by_document_id_v2's per-node flush).
        for existing_id, component in list(existing_components.items()):
            if existing_id not in incoming_ids:
                search_updates[component.id] = "delete"
                descendant_ids = sorted(
                    _collect_sbn_descendant_ids(db, component.id), reverse=True
                )
                for descendant_id in descendant_ids:
                    descendant = (
                        db.query(ComponentV2).filter(ComponentV2.id == descendant_id).first()
                    )
                    if descendant is None:
                        continue
                    mark_component_links_deleted(db, descendant.id)
                    _delete_component_and_page_content(db, descendant)
                    db.flush()
                mark_component_links_deleted(db, component.id)
                _delete_component_and_page_content(db, component)
                db.flush()
                del existing_components[existing_id]

        # A widget entry can legitimately arrive here still carrying its OLD,
        # already-persisted `link` even though the row currently belongs to a
        # DIFFERENT gridstack — e.g. SgsCanvasHost migrating a plain canvas's
        # content into a freshly-created SGS sub-tab. `existing_components`
        # above is scoped to THIS gridstack, so such a widget would otherwise
        # look "new" and get a freshly-generated row/link below — orphaning
        # any Super Block Note children (`super_blocknote_id` points at the
        # OLD row's id, never carried over) and breaking any mirror already
        # targeting the OLD `link`. Resolving by `link` first lets the
        # existing row be re-parented (gridstack_id updated) in place instead.
        incoming_links = {
            entry.get("link")
            for entry in incoming_widgets.values()
            if isinstance(entry, dict) and entry.get("link")
        }
        components_by_link: dict[str, ComponentV2] = {}
        if incoming_links:
            components_by_link = {
                c.link: c
                for c in db.query(ComponentV2).filter(ComponentV2.link.in_(incoming_links)).all()
            }

        # Update-in-place or insert.
        for widget_id, widget_entry in incoming_widgets.items():
            if not isinstance(widget_entry, dict):
                continue

            layout_entry = incoming_layout.get(widget_id) or {}
            widget_type = widget_entry.get("type")
            widget_data = widget_entry.get("data")

            # THE REDACTION SENTINEL IS NEVER PERSISTED — leave the stored
            # component exactly as it is (algorithm plan §6.7, §10 item 7).
            #
            # `filter_widget_content_for_user` replaces a widget the caller
            # may not see with `{type: 'restricted', data: null}` and KEEPS
            # ITS KEY (tab_service.py:100), so the sentinel travels out in
            # `GridCanvasContent.widgets` and comes straight back on the next
            # save. Without this guard the loop below would treat it as an
            # ordinary edit and write it through: `existing.type` becomes
            # 'restricted', `title` and `description` become None, and
            # `_write_component_data` overwrites the real content with `{}`.
            # The widget the caller was not allowed to SEE is destroyed by the
            # act of saving the canvas around it.
            #
            # `continue` is the whole fix, and the two things it does NOT do
            # matter as much as the one it does:
            #
            #  - It does not remove `widget_id` from `incoming_ids`, which was
            #    computed from the raw payload above. That is load-bearing:
            #    the delete pass removes every existing component whose key is
            #    ABSENT, so filtering these entries out of the payload — the
            #    obvious client-side "fix" — would not preserve the widget, it
            #    would DELETE it. The key must survive even though the entry
            #    is ignored.
            #  - It does not create a row when no component matches, so a
            #    sentinel for an unknown key cannot insert a junk
            #    'restricted' component either.
            #
            # PRESERVE-AND-CONTINUE RATHER THAN REFUSING THE REQUEST, which
            # was the other reading of "reject `restricted` server-side". A
            # hard failure would make the canvas unsaveable for anyone who
            # holds edit on it and cannot see one widget on it — the very
            # combination §6.7 says fine-grained grants make ORDINARY — and a
            # merely stale client would trip it too. Ignoring one entry
            # degrades gracefully and matches how this function already
            # handles fields it must not clobber: an absent `access_control`
            # means "preserve", not "overwrite with null", and Airtable's
            # protected fields are carried over rather than rejected.
            #
            # This guard stands on its own and does not depend on any client
            # stripping sentinels first (§6.7: "the canvas save must hold on
            # its own"). Rare today only because redaction and edit rights
            # almost never coincide; fine-grained edit grants remove that
            # accident, which is why §10 orders this BEFORE they exist.
            if widget_type == RESTRICTED_WIDGET_TYPE:
                continue

            # Structural-metadata-only now — a widget's actual `data` never
            # lives in `props` (see ComponentV2's docstring); it's persisted
            # via `_write_component_data` below instead.
            if widget_type == MIRROR_WIDGET_TYPE:
                target_link = (
                    (widget_data or {}).get("targetLink")
                    if isinstance(widget_data, dict)
                    else None
                )
                if target_link and access is not None:
                    target_component = (
                        db.query(ComponentV2).filter(ComponentV2.link == target_link).first()
                    )
                    # A dangling link or one pointing at another mirror is left
                    # to the existing dangling-target/cycle-prevention handling
                    # elsewhere — nothing new to enforce here. A REAL target
                    # the acting editor cannot view is the paste-link AC
                    # bypass: the picker's browse mode only ever lists targets
                    # that pass through a server-gated listing endpoint, but a
                    # pasted link (or a hand-crafted request that skips the
                    # picker entirely) does not, so it must be checked here
                    # too — second layer, matching this codebase's existing
                    # client-hides/server-re-checks pattern for mirror-of-
                    # mirror cycle prevention.
                    if (
                        target_component is not None
                        and target_component.type != MIRROR_WIDGET_TYPE
                        and not access.is_granted(("component", target_component.id))
                    ):
                        raise NodeNotViewableError(("component", target_component.id))
                structural_props: dict[str, Any] = {"target_link": target_link}
            else:
                structural_props = {}
                if layout_entry.get("minW") is not None:
                    structural_props["min_w"] = layout_entry["minW"]
                if layout_entry.get("minH") is not None:
                    structural_props["min_h"] = layout_entry["minH"]

            access_control = widget_entry.get("access_control")
            title = widget_entry.get("title")
            description = widget_entry.get("description")

            existing = existing_components.get(widget_id)
            before_signature = (
                _component_persistence_signature(db, existing)
                if existing is not None
                else None
            )
            if existing is None:
                link = widget_entry.get("link")
                candidate = components_by_link.get(link) if link else None
                if (
                    candidate is not None
                    and candidate.gridstack_id != gridstack.id
                    and candidate.super_blocknote_id is None
                ):
                    before_signature = _component_persistence_signature(db, candidate)
                    candidate.gridstack_id = gridstack.id
                    for descendant_id in _cascade_gridstack_id_to_sbn_descendants(
                        db, candidate.id, gridstack.id
                    ):
                        search_updates[descendant_id] = "upsert"
                    existing = candidate

            if existing is not None:
                # Read the stored blob BEFORE mutating `existing.type` below:
                # _resolve_component_data branches on the component's type, so
                # a type change would otherwise make it unwrap the wrong shape.
                # RAW, not the sanitised view: the sanitised one has `pat`
                # removed, so preserving from it would delete the stored token
                # on every canvas save.
                # Only a row that was ALREADY an Airtable widget has protected
                # fields worth keeping. Any other type stores its blob exactly
                # as the client sent it, so on a type change INTO an Airtable
                # type that blob is untrusted: keeping its `pat` / `sourceUrl`
                # would let an editor plant a token (a clear one, stored
                # unencrypted, or an `enc:` value copied from another widget)
                # without the config PUT. `None` drops every protected field,
                # exactly as for a brand-new widget below.
                stored_data = (
                    _raw_component_data(db, existing)
                    if widget_type in AIRTABLE_LIKE_WIDGET_TYPES
                    and existing.type in AIRTABLE_LIKE_WIDGET_TYPES
                    else None
                )

                existing.type = widget_type
                existing.x = layout_entry.get("x", existing.x)
                existing.y = layout_entry.get("y", existing.y)
                existing.width = layout_entry.get("w", existing.width)
                existing.height = layout_entry.get("h", existing.height)
                # Three independent reasons to leave the stored AC alone.
                # An airtable widget's access_control is protected — see
                # AIRTABLE_PROTECTED_DATA_FIELDS. This save path's `edit(n)`
                # gate (project_ac_enforcement_gap.md item 2) is ONE check for
                # the whole canvas, not per-widget, so letting it
                # clear the AC would defeat the check on
                # GET /data/airtable/component/{link}/rows. Changing it goes
                # through the config endpoint instead — not because that
                # endpoint enforces a stronger authorization, but because
                # it's the only path allowed to write it.
                # The serializer intentionally omits an empty access object.
                # Absence therefore means "preserve", not "overwrite with
                # null". Treating it as null made every empty-access sibling
                # look modified on an otherwise one-widget content save.
                # Mirrors are a third special case: their serialized access
                # is derived from the target for read filtering, not the
                # mirror row's own persisted access.
                if (
                    widget_type not in AIRTABLE_LIKE_WIDGET_TYPES
                    and widget_type != MIRROR_WIDGET_TYPE
                    and "access_control" in widget_entry
                ):
                    existing.access_control = access_control
                existing.title = title
                existing.description = description

                # Merge, don't overwrite: a top-level widget that's the SBN
                # root (type == "super_block_note") may already have
                # locked/locked_by set in `props` via the SBN lock endpoints —
                # a plain resize/move save here must not silently wipe that.
                existing.props = {**(existing.props or {}), **structural_props}

                if widget_type != MIRROR_WIDGET_TYPE:
                    data_to_write = widget_data if isinstance(widget_data, dict) else {}
                    if widget_type in AIRTABLE_LIKE_WIDGET_TYPES:
                        data_to_write = _apply_airtable_protection(stored_data, data_to_write)
                    _write_component_data(db, existing, data_to_write)
                db.flush()
                if before_signature != _component_persistence_signature(db, existing):
                    search_updates[existing.id] = "upsert"
            else:
                new_component = ComponentV2(
                    link=_generate_id(),
                    type=widget_type,
                    title=title,
                    description=description,
                    props=structural_props,
                    # A brand-new airtable/airtable_metric widget gets no
                    # access_control here (protected — see
                    # AIRTABLE_PROTECTED_DATA_FIELDS); the frontend sets it via
                    # the authenticated config endpoint right after this save
                    # assigns the component its `link`.
                    access_control=(
                        None if widget_type in AIRTABLE_LIKE_WIDGET_TYPES else access_control
                    ),
                    x=layout_entry.get("x", 0),
                    y=layout_entry.get("y", 0),
                    width=layout_entry.get("w", 6),
                    height=layout_entry.get("h", 6),
                    gridstack_id=gridstack.id,
                    page_content_id=None,
                    current_grid_id=None,
                )
                db.add(new_component)
                db.flush()
                if widget_type != MIRROR_WIDGET_TYPE:
                    # The flush above (hoisted out of this branch so a mirror's
                    # id is populated for the receipt below too) already gave
                    # new_component its id.
                    data_to_write = widget_data if isinstance(widget_data, dict) else {}
                    if widget_type in AIRTABLE_LIKE_WIDGET_TYPES:
                        # Nothing stored yet, so this drops every protected
                        # field rather than trusting the request body — this
                        # save path's `edit(n)` gate is one check for the
                        # whole canvas, not per-widget authorization.
                        data_to_write = _apply_airtable_protection(None, data_to_write)
                    _write_component_data(db, new_component, data_to_write)
                search_updates[new_component.id] = "upsert"

        # Persist the Super GridStack tab-bar config. It rides in the canvas
        # `content` (content.sgs) but is stored on the gridstack's own
        # `settings` — this is the only runtime path that writes it (previously
        # the field was silently dropped here, so a custom tab-bar position
        # reverted to the 'top' default on every reload). Content is
        # authoritative: set it when present, drop it when the canvas is no
        # longer SGS-flagged. SGS rendering itself is driven by having child
        # gridstacks, not by this flag, so this only governs tab-bar position.
        if isinstance(content, dict):
            settings = dict(gridstack.settings or {})
            incoming_sgs = content.get("sgs")
            settings_changed = False
            if incoming_sgs is not None:
                if settings.get("sgs") != incoming_sgs:
                    settings["sgs"] = incoming_sgs
                    gridstack.settings = settings
                    settings_changed = True
            elif "sgs" in settings:
                del settings["sgs"]
                gridstack.settings = settings
                settings_changed = True

            # Keep this gridstack's own self-representation component (see
            # current_grid_id on ComponentV2) in sync: gridstack while
            # untouched/plain, super_gridstack while its tab-bar config is
            # set, reverting back to gridstack if that config is cleared.
            if settings_changed:
                gridstack_component = (
                    db.query(ComponentV2)
                    .filter(ComponentV2.current_grid_id == gridstack.id)
                    .first()
                )
                if gridstack_component is not None:
                    representation_before = _component_persistence_signature(
                        db, gridstack_component
                    )
                    new_sgs = settings.get("sgs")
                    gridstack_component.type = (
                        SUPER_GRIDSTACK_WIDGET_TYPE if new_sgs else GRIDSTACK_WIDGET_TYPE
                    )
                    gridstack_component.props = {"sgs": new_sgs} if new_sgs else None
                    db.flush()
                    if representation_before != _component_persistence_signature(
                        db, gridstack_component
                    ):
                        search_updates[gridstack_component.id] = "upsert"

        if _is_root(gridstack):
            tab = _get_root_tab(db, gridstack)
            if tab is not None:
                tab.updated_at = _utc_now()

        # Every upsert receipt corresponds to newly created or persisted
        # component content. Capture its authored external links in the same
        # transaction; this performs no URL visit or Qdrant operation.
        for component_id, action in search_updates.items():
            if action != "upsert":
                continue
            changed_component = (
                db.query(ComponentV2).filter(ComponentV2.id == component_id).first()
            )
            if changed_component is not None:
                sync_component_links(db, changed_component)

        db.commit()

        response = _format_page_content(db, gridstack)
        # Every GET path (get_tab_content_v2, get_tab_workspace_v2, ...)
        # stamps node_id/node_kind/edit onto each widget via
        # _apply_visibility_to_content — this write path echoed the raw,
        # unstamped content back instead, so a widget's Manage-access/enter-
        # edit-mode affordances (both gated on those fields) went dark for
        # every widget on the canvas until the next reload. `access` is
        # always real on the actual HTTP path (tabs_v2.py's
        # `Depends(get_viewer_access)`); the one internal `access=None`
        # caller (create_tab_v2 seeding a brand-new tab) stays a no-op,
        # matching every other `if access is not None` gate in this module.
        if access is not None:
            response["content"] = _apply_visibility_to_content(response["content"], access=access)
        response["search_updates"] = _search_update_receipts(search_updates)
        return response

    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------
# Create / update / delete
# ---------------------------------------------------------

def _gridstack_exists_under_parent(
    db: Session,
    name: str,
    parent_tab_id: int,
    parent_id: int,
) -> GridstackV2 | None:
    name = _validate_title(name)
    return (
        db.query(GridstackV2)
        .filter(
            GridstackV2.name == name,
            GridstackV2.parent_tab_id == parent_tab_id,
            GridstackV2.parent_id == parent_id,
        )
        .first()
    )


def _root_tab_with_conflicting_slug(
    db: Session, title: str, nav_tab_id: int | None, exclude_tab_id: int | None = None
) -> TabV2 | None:
    """The root tab in `nav_tab_id` whose title addresses the same URL as
    `title`, or None.

    Compares SLUGS, not raw titles. A root tab's URL segment is derived from
    its title at render time (slugifyTitle, DashboardV2Page.tsx) rather than
    stored, so the slug — not the title — is what actually has to be unique.
    An exact `TabV2.title == title` match is case- and punctuation-sensitive,
    so it let "home" sit beside "Home": both slugify to `home`, both claim
    `/<nav>/home`, and `resolveTabByPath` takes the first `.find()` hit —
    silently making the other unreachable by URL, with no error anywhere.

    Scoped per nav tab, and to roots only via parent_tab_id.is_(None) — a
    variant's title does not block a root's (fixing a latent bug where the
    previously unscoped query let a *variant* named "Home" block creating a
    root named "Home"). Variants are excluded on purpose: they are selected
    by a pill, never addressed by their own URL segment.

    Slugification is a Python-side transform (NFKD + combining-mark
    stripping) with no SQL equivalent, so this filters in the database on
    what it can and compares slugs in memory. The candidate set is one nav
    tab's root tabs — tens of rows, not thousands.
    """
    title = _validate_title(title)
    slug = _slugify_title(title)

    query = db.query(TabV2).filter(
        TabV2.nav_tab_id == nav_tab_id,
        TabV2.parent_tab_id.is_(None),
    )
    if exclude_tab_id is not None:
        query = query.filter(TabV2.id != exclude_tab_id)

    for candidate in query.all():
        if not slug:
            # An all-punctuation/emoji title slugifies to "" and has no
            # usable URL either way (pathSegmentsForTab bails on an empty
            # segment). Comparing on "" would make every such title collide
            # with every other, reporting "already exists" for two titles
            # that plainly differ — so fall back to the exact-title rule.
            if candidate.title == title:
                return candidate
            continue
        if _slugify_title(candidate.title or "") == slug:
            return candidate
    return None


def create_tab_v2(
    db: Session,
    title: str,
    parent_document_id: str | None = None,
    content: dict[str, Any] | list[Any] | None = None,
    order: int | None = None,
    access_control: dict[str, Any] | None = None,
    nav_tab_id: int | None = None,
    *,
    access: ViewerAccess | None = None,
    session: Any = None,
) -> dict[str, Any]:
    try:
        title = _validate_title(title)
        parent_document_id = _validate_document_id_value(parent_document_id, "parentDocumentId")
        order = _validate_order(order)

        parent_gridstack: GridstackV2 | None = None
        if parent_document_id is not None:
            parent_gridstack = get_gridstack_by_document_id(db, parent_document_id)
            if parent_gridstack is None:
                raise ValueError("Parent tab does not exist")

        # plan §6.3 "create a child of n" → n. Two shapes, because a ROOT
        # create's parent is a nav tab (no gridstack to resolve — the router
        # already worked out `nav_tab_id`, falling back to the Dashboard nav
        # tab per its own docstring) while a SUB-TAB create's parent is
        # whatever node owns `parent_gridstack`. `nav_tab_id is None` here
        # means the router found no Dashboard nav tab to fall back to either
        # — an anomaly, not an open door, so it resolves to `None` and fails
        # closed exactly like every other unresolvable node (§3.3).
        create_node = (
            resolve_gridstack_node(db, parent_gridstack)
            if parent_gridstack is not None
            else (("nav_tab", nav_tab_id) if nav_tab_id is not None else None)
        )
        require_edit(access, create_node)
        # A root tab's create_node is a nav_tab — lockable (its edit-mode
        # toggle acquires a real session, §8 phase 5); NOT the hub, so this
        # is never one of §9 item 1's hub-exempt sites.
        _require_live_session(db, session, create_node)

        now = _utc_now()

        created_gridstack_component: ComponentV2
        if parent_gridstack is None:
            conflict = _root_tab_with_conflicting_slug(db, title, nav_tab_id)
            if conflict is not None:
                raise ValueError(
                    f'A tab addressed as "{_slugify_title(title)}" already exists here '
                    f'("{conflict.title}"). Titles differing only in capitalisation or '
                    f"punctuation share one URL, so pick a more distinct name."
                )

            new_tab = TabV2(
                document_id=_generate_id(),
                title=title,
                order=order,
                # Whatever the caller asked for, or nothing. A root tab used
                # to inherit its nav tab's access_control; there is no
                # inheritance any more.
                access_control=access_control,
                locked=False,
                locked_by="",
                nav_tab_id=nav_tab_id,
                created_at=now,
                updated_at=now,
            )
            db.add(new_tab)
            db.flush()

            new_gridstack = GridstackV2(
                document_id=new_tab.document_id,
                name=title,
                settings={},
                position=order,
                parent_id=None,
                parent_tab_id=new_tab.id,
            )
            db.add(new_gridstack)
            db.flush()
            created_gridstack_component = _create_gridstack_component(db, new_gridstack)
        else:
            existing = _gridstack_exists_under_parent(
                db, title, parent_tab_id=parent_gridstack.parent_tab_id, parent_id=parent_gridstack.id
            )
            if existing is not None:
                raise ValueError("A tab with this title already exists under the same parent")

            new_gridstack = GridstackV2(
                document_id=_generate_id(),
                name=title,
                settings={},
                position=order,
                parent_id=parent_gridstack.id,
                parent_tab_id=parent_gridstack.parent_tab_id,
            )
            db.add(new_gridstack)
            db.flush()
            # A sub-tab's own access_control lives on its representation
            # component, not on any TabV2 row. Whatever the caller asked
            # for, or nothing — a sub-tab used to inherit the parent
            # gridstack's value; there is no inheritance any more.
            created_gridstack_component = _create_gridstack_component(
                db, new_gridstack, access_control
            )

        content_receipts: list[dict[str, Any]] = []
        if content:
            content_result = update_tab_content_v2(db, new_gridstack.document_id, content)
            if content_result is not None:
                content_receipts = list(content_result.get("search_updates") or [])

        db.commit()

        # Same as create_tab_variant_v2's echo.
        response = _format_tab_summary(
            db, new_gridstack, access=refreshed_viewer_access(db, access)
        )
        receipts: dict[int, str] = {
            created_gridstack_component.id: "upsert"
        }
        for item in content_receipts:
            receipts[int(item["component_id"])] = str(item["action"])
        response["search_updates"] = _search_update_receipts(receipts)
        return response

    except Exception:
        db.rollback()
        raise


def update_tab_by_document_id_v2(
    db: Session,
    document_id: str,
    title: str | None = None,
    order: int | None = None,
    access_control: dict[str, Any] | None = None,
    *,
    access: ViewerAccess | None = None,
    session: Any = None,
) -> dict[str, Any] | None:
    """NO `locked` / `locked_by` PARAMETERS — DELIBERATELY, NOT AN OVERSIGHT.

    This is the generic tab-metadata PUT, and until
    plan_access_control_algorithm_2026-08-27.md §6.6's locking session it
    quietly accepted `locked`/`locked_by` here too, writing them onto `tab`
    with NO ownership check at all — the "third door": anyone authenticated
    could set `{locked: true, locked_by: "anyone"}` on any root tab, or
    clear someone else's lock, without going near lock_tab_by_document_id_v2
    / unlock_tab_by_document_id_v2 below.

    Fixed by removing the fields from `UpdateTabRequest` (schemas/tab.py)
    entirely rather than ignoring them here — StrictRequestModel's
    `extra="forbid"` then 422s a client that still sends them, which is the
    loud failure this door needs. Removing the PARAMETERS here too, not just
    the call in tabs_v2.py that used to pass them, is the second half of
    that: a future session cannot silently wire this door back open by
    adding a keyword argument, the way the schema alone would still allow.

    If you are re-adding lock/unlock here — DON'T, without first re-reading
    this comment AND hazard 4's requirement that locking stay refused for a
    nested gridstack (the `else` branch below has never accepted locked/
    locked_by and must not start now).

    THREE OPERATIONS, ONE GATE EACH, project_ac_enforcement_gap.md item 2
    — this single PUT conflates §6.3's "rename" and "edit n's grants" rows
    (both `edit(n)`) with its "reorder" row (`edit(parent(n))`, since
    `order` is how a root tab's own sibling position is actually persisted
    — see `reorder_tabs_by_document_id_v2`'s own comment on why). Rather
    than gate each field separately and risk a half-applied write, this
    checks the STRICTEST requirement any field present in the call implies,
    once, before touching anything: `edit(parent(n))` if `order is not
    None`, else `edit(n)`. That is sound because `edit(parent(n)) ⟹ edit(n)`
    by construction (§6.1's fold: `edit(n) = seed_edit(n) ∨ edit(parent(n))`)
    — the stricter check, when it is the one required, always also clears
    the looser one, so title/access_control changes bundled into the same
    request as an `order` change need no separate check.

    §11.2's rename question — `n` or the stricter `parent(n)` — was asked of
    the owner rather than assumed (2026-09-04): **`edit(n)`**, matching
    §6.3's table literally. Unlike D4's edit-grant derivation question, a
    rename gate is pure policy with no stored-data consequence, so this is
    cheap to tighten later if that changes.
    """
    try:
        title = _validate_title(title)
        order = _validate_order(order)

        gridstack = get_gridstack_by_document_id(db, document_id)
        if gridstack is None:
            return None

        gate_node = (
            resolve_gridstack_parent_node(db, gridstack)
            if order is not None
            else resolve_gridstack_node(db, gridstack)
        )
        require_edit(access, gate_node)
        # plan_lock_propagation_2026-09-08.md §5.4: the `order is not None`
        # branch is this generic PUT's own reorder shape (§5.4's own text
        # names this exact split) — session-EXEMPT, refused only if THIS
        # node is held fresh by someone else, not gated on a token. The
        # `order is None` branch (rename / access-control edit) gets the
        # full mechanical `require_live_session` check like everywhere
        # else.
        if order is not None:
            if session is not None:
                from app.services import edit_lock_service

                edit_lock_service.refuse_if_any_held(
                    db, [edit_lock_service.resolve_lock_node(gridstack)], session.holder
                )
        else:
            _require_live_session(db, session, gate_node)

        if _is_root(gridstack):
            tab = _get_root_tab(db, gridstack)
            if tab is None:
                return None

            # Renaming into another root's slug orphans one of them from the
            # URL exactly as creating a duplicate would — and this path had
            # NO uniqueness check at all, so it walked straight around the
            # create-time one. Checked first, before the access-control
            # mutations below, so a rejection leaves nothing half-applied.
            #
            # Variants (parent_tab_id set) are exempt: they are selected by a
            # pill, never addressed by their own URL segment, and they keep
            # their own sibling-title rule in create_tab_variant_v2.
            if title is not None and tab.parent_tab_id is None:
                conflict = _root_tab_with_conflicting_slug(
                    db, title, tab.nav_tab_id, exclude_tab_id=tab.id
                )
                if conflict is not None:
                    raise ValueError(
                        f'A tab addressed as "{_slugify_title(title)}" already exists here '
                        f'("{conflict.title}"). Titles differing only in capitalisation or '
                        f"punctuation share one URL, so pick a more distinct name."
                    )

            if title is not None:
                tab.title = title
                gridstack.name = title
            if order is not None:
                tab.order = order
                gridstack.position = order
            if access_control is not None:
                tab.access_control = access_control
            tab.updated_at = _utc_now()
        else:
            if title is not None:
                gridstack.name = title
            if order is not None:
                gridstack.position = order
            if access_control is not None:
                # A sub-tab's AC lives on its representation component,
                # created on demand here for a pre-backfill gridstack that
                # never had one.
                component = _get_gridstack_component(db, gridstack.id)
                if component is None:
                    component = _create_gridstack_component(db, gridstack)
                component.access_control = access_control
            # Locking a nested gridstack through this path is refused by
            # CONSTRUCTION now (see the module-level docstring above): there
            # is no locked/locked_by parameter left to reach here at all.
            # Hazard 4 stays satisfied by the function no longer having the
            # capability, which is stronger than the runtime raise this
            # branch used to do.

        # The indexed component payload reads the owning root/variant title
        # and access control, but never the visual order. A nested gridstack's
        # own title/access settings are resolved live by component-link
        # navigation and are likewise absent from the Qdrant document.
        should_refresh_index = _is_root(gridstack) and any(
            value is not None for value in (title, access_control)
        )
        affected_component_ids = (
            _component_ids_for_gridstack_tree(
                db,
                gridstack,
            )
            if should_refresh_index
            else []
        )
        db.commit()
        response = get_tab_workspace_v2(db, document_id)
        if response is not None and affected_component_ids:
            response["search_updates"] = [
                {"component_id": component_id, "action": "upsert"}
                for component_id in affected_component_ids
            ]
        return response

    except Exception:
        db.rollback()
        raise


def _require_live_session(db: Session, session: Any, ac_node: tuple[str, int] | None) -> None:
    """plan_lock_propagation_2026-09-08.md §5.2's mechanical placement rule
    — called immediately after `require_edit(access, ac_node)` at every
    mirrored site, with the SAME `ac_node` already computed for that call
    (never re-resolved). `session=None` is "no check requested", the same
    convention `access=None` already has — every real router passes an
    actual `EditSession`. `session` is typed `Any` here, not
    `edit_lock_service.EditSession | None` — importing that module at top
    level in this file would be circular; see edit_lock_service.py's own
    comment on why the import direction runs the other way. Local import,
    same as `lock_tab_by_document_id_v2`/`unlock_tab_by_document_id_v2`
    below use for the same reason."""
    if session is None:
        return
    from app.services import edit_lock_service

    node = edit_lock_service.lock_node_of(db, ac_node)
    if node is not None:
        edit_lock_service.require_live_session(session, node, db)


def _require_edit_for_lock_action(
    db: Session,
    gridstack: GridstackV2,
    access: ViewerAccess | None,
    component_link: str | None,
) -> None:
    """The lock/unlock gate, shared by `lock_tab_by_document_id_v2` and
    `unlock_tab_by_document_id_v2`. session_handoff_2026-09-16 follow-up:
    `edit(resolve_gridstack_node(gridstack))` alone — the ONLY check before
    this — requires `edit` on the whole tab (or, for a sub-grid, its own
    representation component). Edit only folds DOWN the tree
    (`edit(n) = seed_edit(n) ∨ edit(parent(n))`), so a grant seeded on ONE
    widget living on/inside this canvas never satisfies that, even though
    `update_component_content` (the write this lock exists to protect) is
    perfectly happy to let that same caller write. That mismatch is exactly
    what made `ComponentContentEditModal`'s new lock-on-open 403 for a
    narrow, component-only grant holder.

    `component_link`, when given, is the EXACT component the caller named —
    same addressing `update_component_content` uses, deliberately NOT "any
    component under this gridstack the caller can edit" (that would let a
    grant on one unrelated widget justify locking the whole canvas, and
    there is no existing "any editable descendant" query to build it on
    safely — mirrors, SBN boundaries, and nested sub-grid boundaries would
    all need to be re-derived correctly). It must actually belong to THIS
    gridstack or it proves nothing — a component from a different canvas
    the caller can edit must never justify locking this one.

    Tried in this order: the existing whole-canvas check first (so the
    common case — a full editor or admin — never pays for an extra query),
    falling back to `edit(component)` only if that fails AND a link was
    given. Raises the ORIGINAL exception when the fallback doesn't pan out,
    since "you can't edit this canvas" is the truer reason over "you didn't
    name a component I could check"."""
    try:
        require_edit(access, resolve_gridstack_node(db, gridstack))
    except AccessDeniedError:
        if component_link:
            component = db.query(ComponentV2).filter(ComponentV2.link == component_link).first()
            if component is not None and component.gridstack_id == gridstack.id:
                require_edit(access, ("component", component.id))
                return
        raise


def lock_tab_by_document_id_v2(
    db: Session,
    document_id: str,
    locked_by: str,
    force: bool = False,
    *,
    access: ViewerAccess | None = None,
    component_link: str | None = None,
) -> dict[str, Any] | None:
    """THIN WRAPPER, plan_lock_propagation_2026-09-08.md §8 phase 2. The
    actual conflict logic now lives in `edit_lock_service.acquire` —
    tree-aware across the WHOLE ancestor/descendant chain, not just this
    tab's own nested sub-grids — see that module's own docstring on why
    locking moved out of here (it would otherwise need nav_tab awareness
    this file has no business having). This function's only remaining job
    is document_id -> LockNode translation and preserving the existing
    workspace-shaped response, so every caller of this function keeps
    working unchanged.

    Deleted from here: `_find_conflicting_nested_lock`,
    `_cascade_lock_to_nested_gridstacks` — replaced by
    `edit_lock_service.ancestors`/`descendants`, which also close the §1.1
    hole those two never covered (a root's VARIANTS and their own
    sub-grids): locking a root now genuinely blocks a variant's sub-grid
    too, not just the root's own.

    `force` (NEW, §4.2 decision 8): takes over the whole subtree rather
    than refusing when something in it is held fresh by someone else — see
    `edit_lock_service.acquire`'s own docstring for exactly what it does
    and does not override (an ancestor's lock is never one of the things
    it can take over).

    plan_ac_enforcement_closeout_2026-09-09.md §3: lock/unlock and
    force-unlock all collapse to a single `edit(n)` check — anyone holding
    `edit(parent(n))` already holds `edit(n)` by the downward fold
    (`edit(n) = seed_edit(n) ∨ edit(parent(n))`, algorithm §6.1), so there is
    no separate parent-node check to add for `force`, and `force`'s subtree
    takeover needs nothing extra either: `edit(n)` already propagates down to
    all of `subtree(n)` (algorithm §5.1's downward fold), which is exactly
    what a forced lock takes over. §3.3's trap: gate on the AC node
    (`resolve_gridstack_node`), never the LOCK node (`resolve_lock_node`) —
    a `("gridstack", id)` lock node is not a valid AC node kind and would
    evaluate to fail-closed INVISIBLE for everyone but a Hub Admin.

    `component_link` (NEW, session_handoff_2026-09-16 follow-up): an
    additional, OPTIONAL way to satisfy this same gate — see
    `_require_edit_for_lock_action`'s own docstring for the full reasoning.
    The LOCK NODE itself (`edit_lock_service.resolve_lock_node`, below) is
    unchanged either way — still the whole tab/gridstack — so this only
    widens WHO may acquire it, never what it covers once held."""
    from app.services import edit_lock_service  # local: see that module's own import comment

    gridstack = get_gridstack_by_document_id(db, document_id)
    if gridstack is None:
        return None

    _require_edit_for_lock_action(db, gridstack, access, component_link)
    require_force_allowed(access, resolve_gridstack_node(db, gridstack), force)

    grant = edit_lock_service.acquire(
        db, edit_lock_service.resolve_lock_node(gridstack), locked_by, force=force
    )
    workspace = get_tab_workspace_v2(db, document_id)
    # §4.1's "return the token" — added ONLY here, never by the plain
    # workspace GET (see TabWorkspaceResponse.lock_token's own comment on
    # why this must not leak to a caller who merely has view access).
    #
    # findings_dev_login_live_testing_2026-09-12.md addendum: `lock_expires_at`
    # belongs alongside it and was missing — `get_tab_workspace_v2(db,
    # document_id)` bare (no `lock_view`) never sets `lock_expires_at` at
    # all (additive, "only when a caller passes one" — see its own body),
    # so every root-tab lock response came back with `lock_expires_at: null`
    # regardless of a real, successful acquire. `acquireRootLock`
    # (DashboardV2Page.tsx) gates `setEditSession` on `lock_token &&
    # lock_expires_at` both being truthy, so that session was NEVER
    # actually registered — meaning `X-Edit-Tokens` was never sent on the
    # follow-up write, and every root-tab rename/delete 409'd
    # EDIT_SESSION_MISSING, lock conflict or not. `grant.expires_at` is
    # already computed by `acquire` above — this was always available,
    # just never assigned.
    if workspace is not None:
        workspace["lock_token"] = grant.token
        workspace["lock_expires_at"] = grant.expires_at
    return workspace


def renew_tab_lock_by_document_id_v2(
    db: Session,
    document_id: str,
    *,
    session: Any,
    access: ViewerAccess | None = None,
    component_link: str | None = None,
) -> dict[str, Any] | None:
    """THIN WRAPPER over `edit_lock_service.renew` — the save-preflight's
    validate door (2026-09-16 TTL fix; see `renew`'s own docstring for why
    this is NOT `lock_tab_by_document_id_v2`, which silently resurrects a
    stale self-held lock and therefore cannot serve as a preflight).

    Same `_require_edit_for_lock_action` gate (and the same optional
    `component_link` alternate path) as lock/unlock — a caller who could
    not have acquired this session cannot renew it either, and auth runs
    before the session check (§5.2's ordering) so an ungranted caller
    never learns the row's lock state. Same workspace-shaped response as
    `lock_tab_by_document_id_v2`, with `lock_token`/`lock_expires_at`
    populated for the same reason and under the same "only on this exact
    response" rule. `session` is typed `Any` for the same circular-import
    reason `_require_live_session` gives."""
    from app.services import edit_lock_service  # local: see that module's own import comment

    gridstack = get_gridstack_by_document_id(db, document_id)
    if gridstack is None:
        return None

    _require_edit_for_lock_action(db, gridstack, access, component_link)

    grant = edit_lock_service.renew(db, session, edit_lock_service.resolve_lock_node(gridstack))
    workspace = get_tab_workspace_v2(db, document_id)
    if workspace is not None:
        workspace["lock_token"] = grant.token
        workspace["lock_expires_at"] = grant.expires_at
    return workspace


def unlock_tab_by_document_id_v2(
    db: Session,
    document_id: str,
    unlocked_by: str | None = None,
    force: bool = False,
    *,
    access: ViewerAccess | None = None,
    component_link: str | None = None,
) -> dict[str, Any] | None:
    """THIN WRAPPER — see `lock_tab_by_document_id_v2`'s own comment on why
    the logic moved to `edit_lock_service.release`. `force` here is the
    EXISTING unlock force (skips ownership AND staleness), a different flag
    from `lock_tab_by_document_id_v2`'s new one above. Both flags are Hub
    Admin only (owner decision 2026-09-25) — `require_force_allowed`.

    plan_ac_enforcement_closeout_2026-09-09.md §3: same single `edit(n)`
    gate as lock, covering force-unlock too — see that function's docstring
    for why the `edit(parent(n))` disjunct is redundant here.

    `component_link` — same `_require_edit_for_lock_action` fallback as
    `lock_tab_by_document_id_v2`, and NOT optional in practice for that
    caller: without it, a component-only grant holder who successfully
    locked (by passing `link` there) could never release their own lock,
    leaving it held for its full TTL every single time."""
    from app.services import edit_lock_service  # local: see that module's own import comment

    gridstack = get_gridstack_by_document_id(db, document_id)
    if gridstack is None:
        return None

    _require_edit_for_lock_action(db, gridstack, access, component_link)
    require_force_allowed(access, resolve_gridstack_node(db, gridstack), force)

    edit_lock_service.release(
        db, edit_lock_service.resolve_lock_node(gridstack), unlocked_by or "", force=force
    )
    return get_tab_workspace_v2(db, document_id)


# ---------------------------------------------------------
# Component lock doors — plan_component_locking_and_sbn_2026-09-17.md §5.1
# ---------------------------------------------------------


def _lockable_component_by_link(
    db: Session, link: str, access: ViewerAccess | None
) -> ComponentV2 | None:
    """Shared resolve+gate for the three component lock doors below. `None`
    for an unknown link (404 at the router). `require_edit` on the
    component's OWN AC node — checked BEFORE the type refusals, for the
    same reason `update_component_content` orders them that way: a caller
    who cannot edit this component must not learn what kind of unlockable
    thing it is. Then two refusals (400) for rows that are never lock nodes:
    a sub-grid's representation row (lock the sub-tab through its own tab
    route — `lock_node_of` would silently redirect this to the gridstack,
    and a caller who addressed a component must not end up holding a
    canvas) and a restricted sentinel (a redaction artifact, not a widget;
    same guard `update_component_content` has)."""
    link = (link or "").strip()
    if not link:
        return None
    component = db.query(ComponentV2).filter(ComponentV2.link == link).first()
    if component is None:
        return None

    require_edit(access, ("component", component.id))

    if component.current_grid_id is not None or component.type in GRIDSTACK_REPRESENTATION_TYPES:
        raise ValueError(
            "This link points at a sub-tab representation, not a widget — "
            "lock the sub-tab through its own tab route"
        )
    if component.type == RESTRICTED_WIDGET_TYPE:
        raise ValueError("This component is a redaction sentinel and cannot be locked")
    return component


def _component_lock_response(component: ComponentV2, grant: Any = None) -> dict[str, Any]:
    """`ComponentLockResponse` — deliberately small (no content, no
    workspace): the modal already holds the widget's data; it only needs
    to learn its session. `lock_token`/`lock_expires_at` are populated ONLY
    when a `grant` is passed (lock/renew), never on unlock — the same
    narrow-population rule `TabWorkspaceResponse.lock_token`'s comment
    sets."""
    response: dict[str, Any] = {
        "link": component.link,
        "type": component.type,
        "title": component.title,
        "locked": bool(component.locked),
        "locked_by": component.locked_by or "",
        "lock_token": None,
        "lock_expires_at": None,
    }
    if grant is not None:
        response["lock_token"] = grant.token
        response["lock_expires_at"] = grant.expires_at
    return response


def lock_component_by_link(
    db: Session,
    link: str,
    locked_by: str,
    force: bool = False,
    *,
    access: ViewerAccess | None = None,
) -> dict[str, Any] | None:
    """THIN WRAPPER over `edit_lock_service.acquire` on `("component", id)`
    — the per-widget modal's own lock (plan §7.3; it used to lock the whole
    owning canvas via `lock_tab_by_document_id_v2` + `link`, which is what
    made two narrow editors on one canvas mutually exclusive and blocked
    every other widget, the SGS bar and any SBN on that canvas). `acquire`
    does the tree work: refused while the canvas/tab/nav tab above is held
    fresh by someone else, or (for an SBN root) while any sub-tab beneath is;
    a sibling widget's session never conflicts. `force` is §4.2 decision 8's
    subtree takeover, same as the tab door."""
    from app.services import edit_lock_service  # local: see that module's own import comment

    component = _lockable_component_by_link(db, link, access)
    if component is None:
        return None
    require_force_allowed(access, ("component", component.id), force)
    grant = edit_lock_service.acquire(db, ("component", component.id), locked_by, force=force)
    db.refresh(component)
    return _component_lock_response(component, grant)


def renew_component_lock_by_link(
    db: Session, link: str, *, session: Any, access: ViewerAccess | None = None
) -> dict[str, Any] | None:
    """THIN WRAPPER over `edit_lock_service.renew` — the modal's save
    preflight (see `renew_tab_lock_by_document_id_v2` for why a preflight
    must validate, never acquire). `session` typed `Any` for the same
    circular-import reason `_require_live_session` gives."""
    from app.services import edit_lock_service  # local: see that module's own import comment

    component = _lockable_component_by_link(db, link, access)
    if component is None:
        return None
    grant = edit_lock_service.renew(db, session, ("component", component.id))
    db.refresh(component)
    return _component_lock_response(component, grant)


def unlock_component_by_link(
    db: Session,
    link: str,
    unlocked_by: str | None = None,
    force: bool = False,
    *,
    access: ViewerAccess | None = None,
) -> dict[str, Any] | None:
    """THIN WRAPPER over `edit_lock_service.release` — same ownership rule
    and same admin-only `force` as `unlock_tab_by_document_id_v2`."""
    from app.services import edit_lock_service  # local: see that module's own import comment

    component = _lockable_component_by_link(db, link, access)
    if component is None:
        return None
    require_force_allowed(access, ("component", component.id), force)
    edit_lock_service.release(db, ("component", component.id), unlocked_by or "", force=force)
    db.refresh(component)
    return _component_lock_response(component)


def get_descendant_gridstack_ids(db: Session, gridstack_id: int) -> list[int]:
    descendants: list[int] = []
    visited: set[int] = set()

    def walk(current_id: int) -> None:
        if current_id in visited:
            return
        visited.add(current_id)
        children = db.query(GridstackV2).filter(GridstackV2.parent_id == current_id).all()
        for child in children:
            descendants.append(child.id)
            walk(child.id)

    walk(gridstack_id)
    return descendants


def _is_descendant_of(db: Session, possible_descendant_id: int, possible_ancestor_id: int) -> bool:
    return possible_descendant_id in get_descendant_gridstack_ids(db, possible_ancestor_id)


def move_tab_by_document_id_v2(
    db: Session,
    document_id: str,
    new_parent_document_id: str | None = None,
    order: int | None = None,
    *,
    access: ViewerAccess | None = None,
    session: Any = None,
) -> dict[str, Any] | None:
    try:
        new_parent_document_id = _validate_document_id_value(new_parent_document_id, "newParentDocumentId")
        order = _validate_order(order)

        gridstack = get_gridstack_by_document_id(db, document_id)
        if gridstack is None:
            return None

        if _is_root(gridstack):
            raise ValueError("Moving a root tab is not supported in this schema version")

        new_parent: GridstackV2 | None = None
        if new_parent_document_id is not None:
            new_parent = get_gridstack_by_document_id(db, new_parent_document_id)
            if new_parent is None:
                raise ValueError("New parent tab does not exist")
            if new_parent.id == gridstack.id:
                raise ValueError("A tab cannot be moved under itself")
            if _is_descendant_of(db, new_parent.id, gridstack.id):
                raise ValueError("A tab cannot be moved under one of its descendants")

            # plan §6.3 "move n → parent(n)" — but a move has TWO parents,
            # and the table (written with delete/reorder, which only ever
            # have one) does not say which. project_ac_enforcement_gap.md
            # item 2's judgement call: require edit on BOTH the OLD parent
            # (content is leaving it) and the NEW one (content is arriving
            # in it) — the same bar a file-system move would set for source
            # and destination directories. Checked after the structural
            # validations above (self/descendant), so a caller without edit
            # never learns those checks passed. `gridstack` is never itself
            # a root here (raised above), so `resolve_gridstack_parent_node`
            # always takes its sub-grid branch — this is the ONE call site
            # in this module where that is guaranteed rather than merely
            # possible.
            require_edit(access, resolve_gridstack_parent_node(db, gridstack))
            require_edit(access, resolve_gridstack_node(db, new_parent))
            # A move is NOT a reorder — it changes actual tree structure
            # (which canvas owns the sub-grid), not just sibling order — so
            # it gets the mechanical full session check on BOTH parents,
            # mirroring the two require_edit calls immediately above.
            _require_live_session(db, session, resolve_gridstack_parent_node(db, gridstack))
            _require_live_session(db, session, resolve_gridstack_node(db, new_parent))

            gridstack.parent_id = new_parent.id
            gridstack.parent_tab_id = new_parent.parent_tab_id
            for descendant_id in get_descendant_gridstack_ids(db, gridstack.id):
                descendant = db.query(GridstackV2).filter(GridstackV2.id == descendant_id).first()
                if descendant is not None:
                    descendant.parent_tab_id = new_parent.parent_tab_id

            db.flush()
        else:
            raise ValueError("Moving a sub-tab to root is not supported in this schema version")

        if order is not None:
            gridstack.position = order

        affected_component_ids = _component_ids_for_gridstack_tree(db, gridstack)
        db.commit()
        response = get_tab_workspace_v2(db, document_id)
        if response is not None:
            response["search_updates"] = [
                {"component_id": component_id, "action": "upsert"}
                for component_id in affected_component_ids
            ]
        return response

    except Exception:
        db.rollback()
        raise


def reorder_tabs_by_document_id_v2(
    db: Session,
    items: list[dict[str, Any]],
    *,
    access: ViewerAccess | None = None,
    holder: str | None = None,
) -> list[dict[str, Any]]:
    try:
        if not items:
            raise ValueError("Reorder items cannot be empty")

        document_ids = [_validate_document_id_value(item["documentId"], "documentId") for item in items]
        orders = [_validate_order(item["order"]) for item in items]

        if len(document_ids) != len(set(document_ids)):
            raise ValueError("Duplicate documentId values are not allowed")

        gridstacks = (
            db.query(GridstackV2)
            .filter(GridstackV2.document_id.in_(document_ids))
            .all()
        )
        by_document_id = {g.document_id: g for g in gridstacks}

        missing = [d for d in document_ids if d not in by_document_id]
        if missing:
            raise ValueError(f"Tabs not found: {', '.join(missing)}")

        parent_ids = {g.parent_id for g in gridstacks}
        if len(parent_ids) != 1:
            raise ValueError("All reordered tabs must belong to the same parent level")

        parent_id = next(iter(parent_ids))

        # Every root gridstack in this schema has parent_id None regardless
        # of which nav tab it belongs to, so the parent_id check above alone
        # would let a batch mix roots from two different nav tabs. Reject
        # that here too — dead from the frontend today (root order is
        # actually persisted per-tab via updateTabV2), but this endpoint is
        # reachable directly.
        if parent_id is None:
            owning_tab_ids = {g.parent_tab_id for g in gridstacks}
            owning_tabs = (
                db.query(TabV2).filter(TabV2.id.in_(owning_tab_ids)).all()
            )
            nav_tab_ids = {t.nav_tab_id for t in owning_tabs}
            if len(nav_tab_ids) != 1:
                raise ValueError("All reordered tabs must belong to the same nav tab")

        # plan §6.3 "reorder n → parent(n)", per item rather than assuming
        # one shared parent — project_ac_enforcement_gap.md item 2's own
        # finding while reading this function: `parent_id is None` covers
        # BOTH root tabs (whose true AC parent is their nav tab) AND
        # variants (whose gridstack is ALSO root-level — `parent_id=None` —
        # but whose true AC parent is the tab they vary), and the
        # `nav_tab_ids` check just above only constrains root tabs' shared
        # nav tab; it says nothing about a variant mixed into the same
        # batch. `resolve_gridstack_parent_node` already makes the root-vs-
        # variant distinction correctly per gridstack, so resolving it per
        # item and gating on the resulting SET (rather than hand-deriving
        # one shared node) is correct for both this endpoint's two real
        # shapes (root-level, sub-grid-level) and the batch this validation
        # does not actually rule out. For the common case — every item at
        # the same level under the same true parent — the set collapses to
        # one node and this is one check, not several.
        for parent_node in {resolve_gridstack_parent_node(db, g) for g in gridstacks}:
            require_edit(access, parent_node)

        # plan_lock_propagation_2026-09-08.md §5.4, decision 9 — the other
        # dedicated reorder endpoint named explicitly there: session-EXEMPT,
        # refused only if one of THESE gridstacks (the reordered set) is
        # held fresh by someone else.
        if holder:
            from app.services import edit_lock_service

            edit_lock_service.refuse_if_any_held(
                db, [edit_lock_service.resolve_lock_node(g) for g in gridstacks], holder
            )

        for document_id, order in zip(document_ids, orders):
            gridstack = by_document_id[document_id]
            gridstack.position = order
            if _is_root(gridstack):
                tab = _get_root_tab(db, gridstack)
                if tab is not None:
                    tab.order = order

        db.commit()

        if parent_id is None:
            response = get_root_tabs_v2(db)
        else:
            parent = db.query(GridstackV2).filter(GridstackV2.id == parent_id).first()
            if parent is None:
                return []
            response = get_tab_children_v2(db, parent.document_id) or []

        # Reorder changes only the UI position. None of the fields fetched by
        # component ingestion changes, so response-model defaults intentionally
        # leave search_updates empty.
        return response

    except Exception:
        db.rollback()
        raise


def _keep_content_destination(
    db: Session, gridstack: GridstackV2
) -> tuple[GridstackV2, TabV2 | None]:
    """Eligibility for a keep-content delete, decided on the server only.

    Returns the gridstack the content moves to, plus the variant's own TabV2
    row when `gridstack` is a variant (None for a sub-grid). Raises
    ValueError (a 400 through `value_error_to_http_exception`; the messages
    avoid its "not found" / "already exists" words on purpose) when `gridstack`
    is not the last tab on its axis, or is a root tab."""
    if gridstack.parent_id is not None:
        sibling = (
            db.query(GridstackV2.id)
            .filter(GridstackV2.parent_id == gridstack.parent_id, GridstackV2.id != gridstack.id)
            .first()
        )
        if sibling is not None:
            raise ValueError("Content can only be kept when deleting the last sub-tab")
        if _has_children(db, gridstack.id):
            raise ValueError("Content can only be kept for a sub-tab that has no sub-tabs of its own")
        parent = db.query(GridstackV2).filter(GridstackV2.id == gridstack.parent_id).first()
        if parent is None:
            raise ValueError("The parent tab of this sub-tab is missing")
        # A root canvas is not rendered once the root has variants (a variant
        # is shown in its place), so content moved there would be stranded.
        if _is_root(parent):
            parent_tab = _get_root_tab(db, parent)
            if parent_tab is not None and _has_variants(db, parent_tab.id):
                raise ValueError("Content cannot be kept here because the parent tab has tab variants")
        return parent, None

    variant_tab = _get_root_tab(db, gridstack)
    if variant_tab is None or variant_tab.parent_tab_id is None:
        raise ValueError("Content can only be kept when deleting a sub-tab or a tab variant")
    other_variant = (
        db.query(TabV2.id)
        .filter(TabV2.parent_tab_id == variant_tab.parent_tab_id, TabV2.id != variant_tab.id)
        .first()
    )
    if other_variant is not None:
        raise ValueError("Content can only be kept when deleting the last tab variant")
    # Owner decision (plan_last_tab_keep_content_2026-12-18.md, 1): a variant
    # with sub-grids gets no keep option, so nothing structural ever moves.
    if _has_children(db, gridstack.id):
        raise ValueError("Content can only be kept for a tab variant that has no sub-tabs")
    root_gridstack = (
        db.query(GridstackV2)
        .filter(
            GridstackV2.parent_tab_id == variant_tab.parent_tab_id,
            GridstackV2.parent_id.is_(None),
        )
        .first()
    )
    if root_gridstack is None:
        raise ValueError("The parent tab of this tab variant is missing")
    return root_gridstack, variant_tab


def _delete_tab_keeping_content(
    db: Session, gridstack: GridstackV2, *, access: ViewerAccess | None
) -> dict[str, Any]:
    """The keep-content half of `delete_tab_subtree_by_document_id_v2`: the
    inverse of `_migrate_root_content_to_variant` for top-level widgets only.
    Moves every widget on `gridstack` to its parent canvas, then deletes only
    the emptied tab (representation row, gridstack row, and a variant's
    TabV2 row). Runs inside the caller's try/rollback; commits once, here."""
    destination, variant_tab = _keep_content_destination(db, gridstack)

    top_level_filter = (
        ComponentV2.super_blocknote_id.is_(None),
        ComponentV2.type.notin_(GRIDSTACK_REPRESENTATION_TYPES),
    )
    # Normally the parent is empty (its content went into the first sub-tab
    # or variant when that was created). If it is not, the moved widgets go
    # below what is there, so nothing overlaps.
    y_offset = 0.0
    for existing in (
        db.query(ComponentV2)
        .filter(ComponentV2.gridstack_id == destination.id, *top_level_filter)
        .all()
    ):
        y_offset = max(y_offset, float(existing.y or 0) + float(existing.height or 0))

    moved_ids: list[int] = []
    for component in (
        db.query(ComponentV2)
        .filter(ComponentV2.gridstack_id == gridstack.id, *top_level_filter)
        .order_by(ComponentV2.id.asc())
        .all()
    ):
        component.gridstack_id = destination.id
        if y_offset and component.y is not None:
            component.y = component.y + y_offset
        moved_ids.append(component.id)
        moved_ids.extend(_cascade_gridstack_id_to_sbn_descendants(db, component.id, destination.id))
    db.flush()

    # Only the tab's own representation row(s) may be left. Anything else
    # still on this gridstack (or pointing at it as its representation) means
    # the data is not in the shape this move expects: refuse, never delete it.
    leftovers = (
        db.query(ComponentV2)
        .filter(ComponentV2.gridstack_id == gridstack.id)
        .order_by(ComponentV2.id.desc())
        .all()
    )
    foreign_representation = (
        db.query(ComponentV2.id)
        .filter(ComponentV2.current_grid_id == gridstack.id, ComponentV2.gridstack_id != gridstack.id)
        .first()
    )
    if foreign_representation is not None or any(
        c.type not in GRIDSTACK_REPRESENTATION_TYPES for c in leftovers
    ):
        raise ValueError("This tab's content could not be moved safely, so nothing was deleted")

    # The tasks/flows guards stop widgets being destroyed; in keep mode only
    # the representation rows are destroyed, so only they are checked.
    deleted_component_ids = [c.id for c in leftovers]
    assert_no_linked_tasks(db, deleted_component_ids)
    assert_no_linked_flows(db, deleted_component_ids)

    deleted_tabs = [{"id": gridstack.id, "documentId": gridstack.document_id, "title": gridstack.name}]
    for component in leftovers:
        mark_component_links_deleted(db, component.id)
        if component.page_content_id is not None:
            page_content = (
                db.query(PageContentV2)
                .filter(PageContentV2.id == component.page_content_id)
                .first()
            )
            if page_content is not None:
                db.delete(page_content)
        db.delete(component)
        db.flush()

    db.delete(gridstack)
    db.flush()
    if variant_tab is not None:
        db.delete(variant_tab)
        db.flush()

    # Same touch a content save makes (update_tab_content_v2): only a root
    # canvas has a TabV2 row with an updated_at.
    if _is_root(destination):
        destination_tab = _get_root_tab(db, destination)
        if destination_tab is not None:
            destination_tab.updated_at = _utc_now()

    # The moved widgets now follow the parent's access, not the deleted tab's
    # grants: queue their linked external resources for an ACL refresh, the
    # same as a grant change does.
    mark_components_acl_refresh(db, moved_ids)

    db.commit()

    # Built exactly like GET /v2/tabs/{id}/content, with the caller's access
    # recomputed: the request's snapshot predates the move, so it would still
    # place the moved widgets under the deleted tab.
    parent_content = get_tab_content_v2(
        db, destination.document_id, access=refreshed_viewer_access(db, access)
    )
    if parent_content is not None:
        # The GET route's response model (PageContentWorkspaceResponse) adds
        # this empty default; match its wire shape exactly. The real receipts
        # for this delete are the top-level `search_updates` below.
        parent_content["search_updates"] = []

    return {
        "message": "Tab deleted and its content moved to the parent tab",
        "deleted_count": len(deleted_tabs),
        "deleted_tabs": deleted_tabs,
        "search_updates": [
            *({"component_id": cid, "action": "delete"} for cid in deleted_component_ids),
            *({"component_id": cid, "action": "upsert"} for cid in moved_ids),
        ],
        "moved_to": destination.document_id,
        "parent_content": parent_content,
    }


def delete_tab_subtree_by_document_id_v2(
    db: Session,
    document_id: str,
    *,
    access: ViewerAccess | None = None,
    session: Any = None,
    keep_content: bool = False,
) -> dict[str, Any] | None:
    try:
        gridstack = get_gridstack_by_document_id(db, document_id)
        if gridstack is None:
            return None

        # plan §6.3 "delete n → parent(n)". Checked ONCE, at the boundary
        # being crossed, not per descendant: §5.5's D3 already makes a grant
        # unconditional for everything beneath it, and the same reasoning
        # runs the other way for delete — being entrusted with `parent(n)`
        # is being entrusted with `n`'s entire subtree, cascade included.
        # Variants (below) are the one exception, because a variant is not
        # IN this gridstack's subtree — it hangs off `TabV2.parent_tab_id`,
        # a separate axis (§3.1) — so cascading into one crosses a SECOND
        # boundary the first check does not cover, and the recursive call
        # re-checks accordingly.
        require_edit(access, resolve_gridstack_parent_node(db, gridstack))
        # The session is checked on parent(n): for a variant or sub-grid
        # that is a tab, for a root it is the nav tab.
        _require_live_session(db, session, resolve_gridstack_parent_node(db, gridstack))
        # plan_node_session_gaps_2026-09-28.md §4 item 3: nav-tab locks are
        # structure-only, so a nav-tab session no longer excludes someone
        # editing inside the root being deleted. Refuse (NODE_LOCKED, naming
        # them) while anyone else holds `n` or anything inside it. For a
        # variant or sub-grid the parent's session already excludes others,
        # so this can only fire for roots; it runs everywhere to keep the
        # function uniform. Covers the variants too (they are in a root's
        # lock descendants), which is why the recursive call below skips it.
        if session is not None:
            from app.services import edit_lock_service

            edit_lock_service.refuse_if_subtree_held(
                db, edit_lock_service.resolve_lock_node(gridstack), session.holder
            )

        # plan_last_tab_keep_content_2026-12-18.md: only after every gate
        # above, so a caller without edit learns nothing about the structure.
        if keep_content:
            return _delete_tab_keeping_content(db, gridstack, access=access)

        # Checked up front over the whole subtree, variants included: the
        # variant deletions below commit on their own.
        tree_component_ids = _component_ids_for_gridstack_tree(db, gridstack, include_variants=True)
        assert_no_linked_tasks(db, tree_component_ids)
        assert_no_linked_flows(db, tree_component_ids)

        deleted_tabs: list[dict[str, Any]] = []
        deleted_component_ids: list[int] = []

        # A root tab may own tab variants (TabV2.parent_tab_id) — a wholly
        # separate nesting axis from GridstackV2.parent_id below. Each
        # variant is its own full independent subtree (own root gridstack,
        # own descendants/components), so deleting it needs this exact same
        # recursive process, and must happen before this function's own
        # gridstack-subtree walk deletes the owning TabV2 row further down
        # (a variant's parent_tab_id would otherwise dangle once its parent
        # row is gone). Variants can never themselves have variants (depth
        # is strictly one level), so this never recurses more than once.
        if _is_root(gridstack):
            owning_tab = _get_root_tab(db, gridstack)
            if owning_tab is not None:
                variant_tabs = (
                    db.query(TabV2).filter(TabV2.parent_tab_id == owning_tab.id).all()
                )
                for variant_tab in variant_tabs:
                    if not variant_tab.document_id:
                        continue
                    # `access=access`, not the default: a variant's own
                    # parent(n) is the ROOT TAB being deleted (its true AC
                    # parent per §3.1), not the nav tab checked above. The
                    # fold makes this pass automatically whenever the outer
                    # check did — `edit(nav_tab)` implies `edit(root_tab)`
                    # implies this variant's own gate — so this is defense
                    # in depth, not a new bar to clear.
                    #
                    # `session=None` ("no check requested"), NOT `session`:
                    # the variant's session target is the root tab, and
                    # since nav-tab locks became structure-only
                    # (plan_node_session_gaps §4) the caller's nav-tab token
                    # no longer covers it — re-checking would turn this
                    # defense-in-depth hop into a NEW bar (a root session)
                    # for roots with variants only. The outer session check
                    # on the nav tab plus the outer `refuse_if_subtree_held`
                    # (whose root descendants include every variant) already
                    # decided this whole delete.
                    variant_result = delete_tab_subtree_by_document_id_v2(
                        db, variant_tab.document_id, access=access, session=None
                    )
                    if variant_result:
                        deleted_tabs.extend(variant_result.get("deleted_tabs", []))
                        deleted_component_ids.extend(
                            int(item["component_id"])
                            for item in variant_result.get("search_updates", [])
                        )

        # get_descendant_gridstack_ids returns a pre-order walk (each node
        # appears before its own descendants) — reversing it alone already
        # guarantees every descendant is deleted before its ancestors within
        # that set. The originally-requested node must always be deleted
        # LAST regardless, since (unlike v1's tabs_parent_lnk, which has no
        # real FK) GridstackV2.parent_id is a genuine FK constraint.
        descendant_ids = get_descendant_gridstack_ids(db, gridstack.id)
        gridstack_ids_to_delete = list(reversed(descendant_ids)) + [gridstack.id]

        for gid in gridstack_ids_to_delete:
            node = db.query(GridstackV2).filter(GridstackV2.id == gid).first()
            if node is None:
                continue

            deleted_tabs.append({"id": node.id, "documentId": node.document_id, "title": node.name})

            # Descending by id, not query order: a Super Block Note's own
            # nested sub-tab components (super_blocknote_id set) always have
            # a strictly higher id than their SBN parent (the parent must
            # already exist, and be flushed to get its id, before a child
            # row referencing it can be created) — so id-descending order
            # always deletes children before the parent they reference,
            # exactly like the gridstack-level fix below for parent_id.
            components = (
                db.query(ComponentV2)
                .filter(ComponentV2.gridstack_id == gid)
                .order_by(ComponentV2.id.desc())
                .all()
            )
            for component in components:
                deleted_component_ids.append(component.id)
                mark_component_links_deleted(db, component.id)
                if component.page_content_id is not None:
                    page_content = (
                        db.query(PageContentV2)
                        .filter(PageContentV2.id == component.page_content_id)
                        .first()
                    )
                    if page_content is not None:
                        db.delete(page_content)
                db.delete(component)
                # Same self-referential-FK-without-relationship reasoning as
                # the gridstack flush below — force each delete to actually
                # execute now, in this loop's intended child-before-parent
                # order, rather than letting SQLAlchemy batch them into one
                # arbitrary-order executemany.
                db.flush()

            is_root_node = node.parent_id is None
            db.delete(node)
            # Flush immediately: without a declared ORM `relationship()` on
            # the self-referential parent_id FK, SQLAlchemy has no way to
            # know it must order same-table deletes child-before-parent —
            # it may batch multiple gridstacks deletes into one executemany
            # in arbitrary order at commit time. Flushing per-node forces
            # each delete to actually execute in the loop's intended order.
            db.flush()

            if is_root_node:
                tab = db.query(TabV2).filter(TabV2.id == node.parent_tab_id).first()
                if tab is not None:
                    db.delete(tab)

        db.commit()

        return {
            "message": "Tab subtree deleted successfully",
            "deleted_count": len(deleted_tabs),
            "deleted_tabs": deleted_tabs,
            "search_updates": [
                {"component_id": component_id, "action": "delete"}
                for component_id in deleted_component_ids
            ],
        }

    except Exception:
        db.rollback()
        raise
