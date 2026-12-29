"""
Phase 3 v2 tabs router — endpoint-for-endpoint mirror of app/routers/tabs.py,
bound to the normalized tabs/gridstacks/components/page_content schema
(app.db_v2) instead of the original schema. Reuses the same Pydantic
response/request schemas and the same router helpers (validate_document_id,
value_error_to_http_exception) since both are schema-agnostic.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db_v2.database import get_db_v2
from app.db_v2.models.component import ComponentV2
from app.dependencies import (
    CurrentHubUser,
    ViewAsAccess,
    get_current_hub_user,
    get_current_user,
    get_edit_session,
    get_lock_view,
    get_view_as_access,
    get_viewer_access,
    is_hub_admin,
)
from app.models.auth import UserInfo
from app.routers.tabs import validate_document_id, value_error_to_http_exception
from app.schemas.page_content import PageContentAPIResponse
from app.schemas.tab import (
    ComponentAccessUsersResponse,
    ComponentLockAPIResponse,
    CreateTabRequest,
    CreateTabVariantRequest,
    LockTabRequest,
    MoveTabRequest,
    MoveTabToNavTabRequest,
    RenewLockRequest,
    ReorderTabsRequest,
    ReorderTabVariantsRequest,
    TabSummaryListAPIResponse,
    TabSummaryResponse,
    TabWorkspaceAPIResponse,
    UnlockTabRequest,
    UpdateComponentContentRequest,
    UpdateTabContentRequest,
    UpdateTabRequest,
)
from app.schemas.view_as import TabSummaryListViewAsAPIResponse, TabWorkspaceViewAsAPIResponse
from app.services import component_access_service, edit_lock_service
from app.services.access_visibility_service import (
    AccessDeniedError,
    ForceLockNotAllowedError,
    NodeNotViewableError,
    ViewerAccess,
    granted_single_node,
)
from app.services.rbac_graph_service import RbacClosures
from app.services.gridstack_service import (
    create_tab_v2,
    create_tab_variant_v2,
    delete_tab_subtree_by_document_id_v2,
    get_component_by_link_for_access_check_v2,
    get_component_by_link_v2,
    get_root_tabs_v2,
    get_tab_children_v2,
    get_tab_content_v2,
    get_tab_variants_v2,
    get_tab_workspace_v2,
    lock_component_by_link,
    lock_tab_by_document_id_v2,
    move_tab_by_document_id_v2,
    renew_component_lock_by_link,
    renew_tab_lock_by_document_id_v2,
    reorder_tab_variants_v2,
    reorder_tabs_by_document_id_v2,
    resolve_component_location_v2,
    unlock_component_by_link,
    unlock_tab_by_document_id_v2,
    update_component_content,
    update_tab_by_document_id_v2,
    update_tab_content_v2,
)
from app.services.nav_tab_service import (
    get_dashboard_nav_tab,
    get_nav_tab_by_document_id,
    move_tab_to_nav_tab_v2,
)

router = APIRouter(prefix="/v2/tabs", tags=["Tabs V2"], dependencies=[Depends(get_current_user)])


COMMON_BAD_REQUEST_RESPONSE = {400: {"description": "Bad request"}}
COMMON_NOT_FOUND_RESPONSE = {404: {"description": "Requested tab or resource was not found"}}
COMMON_CONFLICT_RESPONSE = {409: {"description": "Conflict"}}
COMMON_FORBIDDEN_RESPONSE = {403: {"description": "You do not have edit access to this item"}}
COMMON_FORBIDDEN_VIEW_AS_RESPONSE = {
    403: {"description": "View As refused: the caller may not adopt one or more of the given pairs"}
}


def access_denied_to_http_exception(error: AccessDeniedError) -> HTTPException:
    """plan_access_control_algorithm_2026-08-27.md §6.3's write gate
    (project_ac_enforcement_gap.md item 2) maps to two different codes
    depending on which half of `access_visibility_service.require_edit`
    failed:

    - `NodeNotViewableError` → 404, the SAME "Tab not found" every route
      below already returns for a document_id that plain does not exist —
      carried from the read side's §9 fail-closed convention
      (session_handoff_2026-09-04-tab-visibility-wiring.md): a node this
      caller cannot even see must not be distinguishable from one that
      isn't there.
    - `NodeNotEditableError` → 403, not 404. Unlike the view case, a caller
      who can already VIEW the node knows it exists — their own UI got them
      to this document_id — so hiding that behind a 404 protects nothing
      and only confuses a legitimate "you can look but not touch" refusal.

    This is a DIFFERENT convention from `resource_grants.py`'s
    `_conflict`, which maps every `edit(n)` failure on the GRANTS surface to
    409 uniformly, deliberately not distinguishing view-only from invisible
    (that router's own docstring: "who can reach this" is itself sensitive
    on an ADMINISTRATIVE surface). Ordinary content mutation is not that
    surface — a rename or a canvas save is refused for an ordinary,
    RESTful reason, not to keep an admin fact secret — so the split above,
    not a blanket 409, is this task's judgement call.
    """
    if isinstance(error, NodeNotViewableError):
        return HTTPException(status_code=404, detail="Tab not found")
    if isinstance(error, ForceLockNotAllowedError):
        return HTTPException(
            status_code=403, detail="Only admins can take over another person's editing session"
        )
    return HTTPException(
        status_code=403, detail="You do not have edit access to this item"
    )


@router.put("/root", include_in_schema=False)
@router.post("/root", include_in_schema=False)
@router.delete("/root", include_in_schema=False)
@router.patch("/root", include_in_schema=False)
def root_method_not_allowed():
    raise HTTPException(
        status_code=405,
        detail="Method not allowed for /v2/tabs/root",
        headers={"Allow": "GET"},
    )


@router.delete("/reorder", include_in_schema=False)
@router.post("/reorder", include_in_schema=False)
@router.get("/reorder", include_in_schema=False)
@router.patch("/reorder", include_in_schema=False)
def reorder_method_not_allowed():
    raise HTTPException(
        status_code=405,
        detail="Method not allowed for /v2/tabs/reorder",
        headers={"Allow": "PUT"},
    )


@router.get("/root", response_model=TabSummaryListAPIResponse, summary="Get root tabs (v2)")
def get_roots(
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    lock_view: edit_lock_service.LockView = Depends(get_lock_view),
):
    return {"data": get_root_tabs_v2(db, access=access, lock_view=lock_view)}


@router.get(
    "/components/by-link/{link}",
    summary="Resolve a component by its stable link (v2)",
    description="Backs the mirror target picker's 'paste a link' flow — "
    "resolves a component's current type/title/data directly by its stable "
    "`link`, without needing to browse to the tab that contains it. Fails "
    "closed (404, same §9 convention as the sibling `.../location` "
    "endpoint) when the caller cannot view the target component, so a "
    "pasted link cannot be used to read or mirror content outside the "
    "caller's own access — unlike the browse flow, a pasted link never "
    "passes through a server-gated listing endpoint on its way here.",
    responses={**COMMON_NOT_FOUND_RESPONSE},
)
def get_component_by_link(
    link: str,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
):
    component = get_component_by_link_for_access_check_v2(db, link)
    if component is None or not access.is_granted(("component", component.id)):
        raise HTTPException(status_code=404, detail="Component not found, or cannot be mirrored")
    result = get_component_by_link_v2(db, link)
    if result is None:
        raise HTTPException(status_code=404, detail="Component not found, or cannot be mirrored")
    return {"data": result}


@router.get(
    "/components/by-link/{link}/location",
    summary="Resolve a component's navigable location by its stable link (v2)",
    description="Backs the mirror widget's 'jump to original' affordance and "
    "the external component deep-link feature — resolves the root tab, the "
    "ordered chain of ancestor sub-tab `document_id`s, and (if the "
    "component is a Super Block Note descendant) the ordered chain of "
    "ancestor SBN component `link`s, so the frontend can navigate there "
    "and highlight the component. Fails closed (404, not 403 — plan §9) if "
    "the caller cannot view the target component, so the response does not "
    "confirm the component exists — this endpoint is reachable via links "
    "shared outside the app (email, chat), not just from within an "
    "already-authorized canvas.",
    responses={**COMMON_NOT_FOUND_RESPONSE},
)
def get_component_location(
    link: str,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
):
    component = get_component_by_link_for_access_check_v2(db, link)
    if component is None:
        raise HTTPException(status_code=404, detail="Component not found, or cannot be located")
    # plan_access_control_algorithm_2026-08-27.md §9: a caller who cannot
    # VIEW this component gets the same 404 as "does not exist" — not the
    # 403 this endpoint used to return, which would have confirmed the
    # component is real. Replaces the old per-widget access_control check
    # (`_user_can_view_widget` against the component's own AC) with the new
    # fold; `access.is_granted` already carries the Hub Admin bypass.
    if not access.is_granted(("component", component.id)):
        raise HTTPException(status_code=404, detail="Component not found, or cannot be located")
    result = resolve_component_location_v2(db, link)
    if result is None:
        raise HTTPException(status_code=404, detail="Component not found, or cannot be located")
    return {"data": result}


@router.get(
    "/components/{component_id}/users",
    response_model=ComponentAccessUsersResponse,
    summary="List the users who can access a component",
    description="""
Every user (from `users`) with at least view on the component — through their
role/scope assignments or a grant shared with their email, written on the
component itself or on any ancestor — plus Hub Admins. `access_level` is
`edit` or `view` (edit implies view, so each user appears once). Soft-deleted
users are excluded. Sorted by name.

The caller must themselves be able to view the component; otherwise — or for
an unknown id — it's a 404.
""",
    responses={**COMMON_NOT_FOUND_RESPONSE},
)
def list_component_access_users(
    component_id: int,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
) -> ComponentAccessUsersResponse:
    component = db.query(ComponentV2).filter(ComponentV2.id == component_id).first()
    # One closure snapshot for the caller's gate and the reverse fold; the
    # single-node fast path avoids get_viewer_access's whole-tree build.
    closures = RbacClosures(db)
    if component is None or not (
        is_hub_admin(db, current, closures=closures)
        or granted_single_node(
            db, current.hub_user_id, ("component", component.id), is_admin=False, closures=closures
        )
    ):
        raise HTTPException(status_code=404, detail="Component not found")
    users = component_access_service.list_users_with_component_access(db, component, closures=closures)
    return ComponentAccessUsersResponse(success=True, component_id=component.id, users=users)


@router.put(
    "/components/by-link/{link}/content",
    summary="Update one component's content (v2)",
    description="""
Writes ONE component's own content, addressed by its stable `link`. Partial —
only the fields present in the request body are applied.

**This is the write path for an editor whose region begins at a component**
(plan_access_control_algorithm_2026-08-27.md §6.7). `PUT /{document_id}/content`
is a whole-gridstack diff that DELETES any component absent from the payload,
so using it for a single-widget edit requires sending every sibling — which
both rewrites widgets the caller may hold no grant on and deletes them by
omission. This endpoint touches one row and never deletes anything.

`data: null` is rejected (422); send `{}` to empty a widget, or omit the field
to leave it unchanged. `type`, `access_control` and the layout fields are not
accepted — see the request schema for why each one is absent.

Authorization is `edit(n)` on the component itself
(project_ac_enforcement_gap.md item 2), then a live edit session covering
it (`X-Edit-Tokens`) — the component's own lock from the sibling `/lock`
door, or any ancestor's (its SBN root, its canvas, its tab, its nav tab).
Refused with a 409 `EDIT_SESSION_*` code otherwise.
""",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
    },
)
def update_component_content_endpoint(
    link: str,
    request: UpdateComponentContentRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    # `model_fields_set` distinguishes "absent" from "explicitly null" — the
    # difference between preserving a title and clearing it. Same mechanism
    # the Airtable config endpoint uses for its own partial update.
    provided = request.model_fields_set
    updates: dict[str, object] = {}
    if "title" in provided:
        updates["title"] = request.title
    if "description" in provided:
        updates["description"] = request.description
    if "data" in provided:
        updates["data"] = request.data

    try:
        updated = update_component_content(db, link, access=access, session=session, **updates)
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)

    if updated is None:
        raise HTTPException(status_code=404, detail="Component not found")

    return {"data": updated}


@router.put(
    "/components/by-link/{link}/lock",
    response_model=ComponentLockAPIResponse,
    summary="Lock one component (v2)",
    description="""
The per-widget edit modal's own lock (plan_component_locking_and_sbn_2026-09-17.md
§5.1). Acquires an edit session on THIS component's own row — not its canvas
— so two editors on different widgets of one canvas no longer exclude each
other. Refused (409 `NODE_LOCKED`, naming the holder) while the widget's
canvas, tab or nav tab is held fresh by someone else, or — for a Super Block
Note root — while any of its sub-tabs is. `force` takes the subtree over.

Requires `edit(n)` on the component. A sub-grid's representation row and a
`restricted` sentinel are refused (400) — neither is a lock node.
`lock_token`/`lock_expires_at` are returned here and on `/lock/renew` only.
""",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
    },
)
def lock_component(
    link: str,
    request: LockTabRequest,
    db: Session = Depends(get_db_v2),
    user: UserInfo = Depends(get_current_user),
    access: ViewerAccess = Depends(get_viewer_access),
):
    try:
        # Identity-sourced holder, same as every other lock door (plan §6.6
        # Fix 1). `request.link` is ignored here — the component IS the
        # path parameter; the field exists on the shared schema only for the
        # tab door's component-only fallback (retired in phase E).
        locked_by = (user.email or "").strip().lower()
        locked = lock_component_by_link(
            db, link, locked_by=locked_by, force=request.force, access=access
        )
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)
    if locked is None:
        raise HTTPException(status_code=404, detail="Component not found")
    return {"data": locked}


@router.put(
    "/components/by-link/{link}/lock/renew",
    response_model=ComponentLockAPIResponse,
    summary="Renew an existing edit session on a component (v2)",
    description="""
The per-widget modal's save-preflight VALIDATE door — same contract as
`PUT /{document_id}/lock/renew`: succeeds (bumping expiry) only if THIS
component's own row is a fresh session held by the caller under one of the
presented `X-Edit-Tokens`; never acquires, reclaims or forces.
""",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
    },
)
def renew_component_lock(
    link: str,
    request: RenewLockRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    try:
        renewed = renew_component_lock_by_link(db, link, session=session, access=access)
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)
    if renewed is None:
        raise HTTPException(status_code=404, detail="Component not found")
    return {"data": renewed}


@router.put(
    "/components/by-link/{link}/unlock",
    response_model=ComponentLockAPIResponse,
    summary="Unlock one component (v2)",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
    },
)
def unlock_component(
    link: str,
    request: UnlockTabRequest,
    db: Session = Depends(get_db_v2),
    user: UserInfo = Depends(get_current_user),
    access: ViewerAccess = Depends(get_viewer_access),
):
    try:
        unlocked_by = (user.email or "").strip().lower()
        unlocked = unlock_component_by_link(
            db, link, unlocked_by=unlocked_by, force=request.force, access=access
        )
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)
    if unlocked is None:
        raise HTTPException(status_code=404, detail="Component not found")
    return {"data": unlocked}


@router.get(
    "/{document_id}/workspace",
    response_model=TabWorkspaceViewAsAPIResponse,
    summary="Get tab workspace (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE, **COMMON_FORBIDDEN_VIEW_AS_RESPONSE},
)
def get_workspace(
    document_id: str,
    db: Session = Depends(get_db_v2),
    view_as_access: ViewAsAccess = Depends(get_view_as_access),
    lock_view: edit_lock_service.LockView = Depends(get_lock_view),
):
    validate_document_id(document_id)

    # plan §8.1-8.4, §9: get_tab_workspace_v2 now does both jobs that used to
    # live here — 404s a HIDDEN tab the same way it 404s a MISSING one
    # (fail-closed, indistinguishable from outside), and filters
    # page_content via the new fold instead of the old
    # filter_widget_content_for_user(user.email, user.roles) call this
    # replaced.
    workspace = get_tab_workspace_v2(db, document_id, access=view_as_access.access, lock_view=lock_view)
    if workspace is None:
        raise HTTPException(status_code=404, detail="Tab not found")

    return {"data": workspace, "view_as": view_as_access.view_as, "view_as_from": view_as_access.view_as_from}


@router.get(
    "/{document_id}/children",
    response_model=TabSummaryListViewAsAPIResponse,
    summary="Get direct child tabs (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE, **COMMON_FORBIDDEN_VIEW_AS_RESPONSE},
)
def get_children(
    document_id: str,
    db: Session = Depends(get_db_v2),
    view_as_access: ViewAsAccess = Depends(get_view_as_access),
    lock_view: edit_lock_service.LockView = Depends(get_lock_view),
):
    validate_document_id(document_id)

    children = get_tab_children_v2(db, document_id, access=view_as_access.access, lock_view=lock_view)
    if children is None:
        raise HTTPException(status_code=404, detail="Parent tab not found")

    return {"data": children, "view_as": view_as_access.view_as, "view_as_from": view_as_access.view_as_from}


@router.get(
    "/{document_id}/variants",
    response_model=TabSummaryListViewAsAPIResponse,
    summary="Get tab variants (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE, **COMMON_FORBIDDEN_VIEW_AS_RESPONSE},
)
def get_variants(
    document_id: str,
    db: Session = Depends(get_db_v2),
    view_as_access: ViewAsAccess = Depends(get_view_as_access),
    lock_view: edit_lock_service.LockView = Depends(get_lock_view),
):
    """A tab variant (TabV2.parent_tab_id) is a distinct, one-level nesting
    axis from /{document_id}/children above (which is gridstack-level
    nesting) — see gridstack_service.py's TabV2 docstring."""
    validate_document_id(document_id)

    variants = get_tab_variants_v2(db, document_id, access=view_as_access.access, lock_view=lock_view)
    if variants is None:
        raise HTTPException(status_code=404, detail="Parent tab not found")

    return {"data": variants, "view_as": view_as_access.view_as, "view_as_from": view_as_access.view_as_from}


@router.post(
    "/{document_id}/variants",
    response_model=TabSummaryResponse,
    summary="Create a tab variant (v2)",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
    },
)
def create_variant(
    document_id: str,
    request: CreateTabVariantRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    validate_document_id(document_id)

    try:
        access_control = (
            request.access_control.model_dump()
            if hasattr(request.access_control, "model_dump")
            else request.access_control
        )
        return create_tab_variant_v2(
            db=db,
            parent_document_id=document_id,
            title=request.title,
            access_control=access_control,
            order=request.order,
            access=access,
            session=session,
        )
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.put(
    "/{document_id}/variants/reorder",
    response_model=TabSummaryListAPIResponse,
    summary="Reorder tab variants (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE, **COMMON_FORBIDDEN_RESPONSE},
)
def reorder_variants(
    document_id: str,
    request: ReorderTabVariantsRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    user: UserInfo = Depends(get_current_user),
):
    validate_document_id(document_id)

    try:
        # plan_lock_propagation_2026-09-08.md §5.4 — session-EXEMPT
        # (`holder` only, no token): see reorder_tab_variants_v2's own
        # comment.
        reordered = reorder_tab_variants_v2(
            db=db,
            parent_document_id=document_id,
            ordered_document_ids=request.orderedDocumentIds,
            access=access,
            holder=(user.email or "").strip().lower(),
        )
        if reordered is None:
            raise HTTPException(status_code=404, detail="Parent tab not found")
        return {"data": reordered}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.get(
    "/{document_id}/content",
    response_model=PageContentAPIResponse,
    summary="Get tab page content (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE},
)
def get_content(
    document_id: str,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
):
    validate_document_id(document_id)

    content = get_tab_content_v2(db, document_id, access=access)
    if content is None:
        raise HTTPException(status_code=404, detail="Tab or page content not found")

    return {"data": content}


@router.put(
    "/{document_id}/content",
    response_model=PageContentAPIResponse,
    summary="Update tab page content (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE, **COMMON_FORBIDDEN_RESPONSE},
)
def update_content(
    document_id: str,
    request: UpdateTabContentRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    validate_document_id(document_id)

    try:
        updated_content = update_tab_content_v2(
            db=db, document_id=document_id, content=request.content, access=access, session=session
        )
        if updated_content is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        return {"data": updated_content}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.post(
    "/",
    response_model=TabSummaryResponse,
    summary="Create a new tab (v2)",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
    },
)
def create_new_tab(
    request: CreateTabRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    try:
        access_control = (
            request.access_control.model_dump()
            if hasattr(request.access_control, "model_dump")
            else request.access_control
        )

        # navTabDocumentId only means anything for a ROOT create
        # (parentDocumentId absent) — a sub-tab gridstack has no nav_tab_id
        # of its own. When absent for a root create, fall back to the
        # Dashboard nav tab so any existing caller keeps working unchanged.
        nav_tab_id: int | None = None
        if request.parentDocumentId is None:
            if request.navTabDocumentId is not None:
                nav_tab = get_nav_tab_by_document_id(db, request.navTabDocumentId)
                if nav_tab is None:
                    raise ValueError("Nav tab does not exist")
                nav_tab_id = nav_tab.id
            else:
                dashboard = get_dashboard_nav_tab(db)
                nav_tab_id = dashboard.id if dashboard is not None else None

        return create_tab_v2(
            db=db,
            title=request.title,
            parent_document_id=request.parentDocumentId,
            content=request.content,
            order=request.order,
            access_control=access_control,
            nav_tab_id=nav_tab_id,
            access=access,
            session=session,
        )
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.put(
    "/reorder",
    response_model=TabSummaryListAPIResponse,
    summary="Reorder sibling tabs (v2)",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
    },
)
def reorder_tabs(
    request: ReorderTabsRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    user: UserInfo = Depends(get_current_user),
):
    try:
        # plan_lock_propagation_2026-09-08.md §5.4 — session-EXEMPT.
        reordered = reorder_tabs_by_document_id_v2(
            db=db,
            items=[item.model_dump() for item in request.items],
            access=access,
            holder=(user.email or "").strip().lower(),
        )
        return {"data": reordered}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.put(
    "/{document_id}/lock",
    response_model=TabWorkspaceAPIResponse,
    summary="Lock tab (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE, **COMMON_CONFLICT_RESPONSE},
)
def lock_tab(
    document_id: str,
    request: LockTabRequest,
    db: Session = Depends(get_db_v2),
    user: UserInfo = Depends(get_current_user),
    access: ViewerAccess = Depends(get_viewer_access),
):
    validate_document_id(document_id)

    try:
        # plan §6.6 Fix 1: the holder is the AUTHENTICATED identity, never a
        # request-body field — `LockTabRequest` no longer has one to read.
        # Same normalization dependencies.get_current_hub_user applies.
        locked_by = (user.email or "").strip().lower()
        # plan_ac_enforcement_closeout_2026-09-09.md §3: gates lock (and,
        # via `force`, force-unlock's takeover) on `edit(n)`. `request.link`
        # (session_handoff_2026-09-16 follow-up) lets a component-only grant
        # holder satisfy this via `edit(component)` instead — see
        # `_require_edit_for_lock_action`'s own docstring.
        locked_workspace = lock_tab_by_document_id_v2(
            db=db,
            document_id=document_id,
            locked_by=locked_by,
            force=request.force,
            access=access,
            component_link=request.link,
        )
        if locked_workspace is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        return {"data": locked_workspace}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.put(
    "/{document_id}/lock/renew",
    response_model=TabWorkspaceAPIResponse,
    summary="Renew an existing edit session on a tab (v2)",
    description="""
The save preflight's VALIDATE door (2026-09-16 TTL fix). Presents the
caller's held tokens (`X-Edit-Tokens`) and succeeds — bumping the session's
expiry — only if THIS tab/sub-grid's own lock row is a fresh session held by
the caller under one of those tokens. Never acquires, reclaims, or forces:
a stale, rotated, or absent session is refused with `EDIT_SESSION_EXPIRED`
/ `EDIT_SESSION_TAKEN_OVER` / `EDIT_SESSION_MISSING` (409), leaving the row
untouched. Unlike `PUT /{id}/lock`, which by design lets a holder silently
reclaim their own stale lock, this cannot be used to keep an expired
session alive — see `edit_lock_service.renew`.
""",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
    },
)
def renew_tab_lock(
    document_id: str,
    request: RenewLockRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    validate_document_id(document_id)

    try:
        renewed_workspace = renew_tab_lock_by_document_id_v2(
            db=db,
            document_id=document_id,
            session=session,
            access=access,
            component_link=request.link,
        )
        if renewed_workspace is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        return {"data": renewed_workspace}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.put(
    "/{document_id}/unlock",
    response_model=TabWorkspaceAPIResponse,
    summary="Unlock tab (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE, **COMMON_CONFLICT_RESPONSE},
)
def unlock_tab(
    document_id: str,
    request: UnlockTabRequest,
    db: Session = Depends(get_db_v2),
    user: UserInfo = Depends(get_current_user),
    access: ViewerAccess = Depends(get_viewer_access),
):
    validate_document_id(document_id)

    try:
        # plan §6.6 Fix 1: identity-sourced, same as lock_tab above. This
        # also closes the omission bypass by construction — see
        # UnlockTabRequest's docstring — there is no longer a body field an
        # unlock could omit to skip the ownership check.
        unlocked_by = (user.email or "").strip().lower()
        # plan_ac_enforcement_closeout_2026-09-09.md §3: force-unlock
        # collapses to the same `edit(n)` check as lock — see
        # lock_tab_by_document_id_v2's docstring for why. `request.link`
        # mirrors lock_tab's own new field — required for a component-only
        # grant holder to release the lock their own acquire just took.
        unlocked_workspace = unlock_tab_by_document_id_v2(
            db=db,
            document_id=document_id,
            unlocked_by=unlocked_by,
            force=request.force,
            access=access,
            component_link=request.link,
        )
        if unlocked_workspace is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        return {"data": unlocked_workspace}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.put(
    "/{document_id}",
    response_model=TabWorkspaceAPIResponse,
    summary="Update tab metadata (v2)",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
    },
)
def update_tab_metadata(
    document_id: str,
    request: UpdateTabRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    validate_document_id(document_id)

    try:
        access_control = (
            request.access_control.model_dump()
            if hasattr(request.access_control, "model_dump")
            else request.access_control
        )

        # plan §6.6 Fix 1, the "third door": UpdateTabRequest no longer
        # carries locked/locked_by at all (see its docstring) — nothing to
        # pass through here, and update_tab_by_document_id_v2 no longer
        # accepts those parameters either.
        #
        # §11.2 (owner decision, 2026-09-04): rename is edit(n); reorder
        # (the `order` field) is edit(parent(n)) per §6.3's table — the
        # service function itself picks the right one per field present,
        # see its own docstring.
        updated_workspace = update_tab_by_document_id_v2(
            db=db,
            document_id=document_id,
            title=request.title,
            order=request.order,
            access_control=access_control,
            access=access,
            session=session,
        )
        if updated_workspace is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        return {"data": updated_workspace}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.put(
    "/{document_id}/move",
    response_model=TabWorkspaceAPIResponse,
    summary="Move tab (v2)",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
    },
)
def move_tab(
    document_id: str,
    request: MoveTabRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    validate_document_id(document_id)

    try:
        moved_workspace = move_tab_by_document_id_v2(
            db=db,
            document_id=document_id,
            new_parent_document_id=request.newParentDocumentId,
            order=request.order,
            access=access,
            session=session,
        )
        if moved_workspace is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        return {"data": moved_workspace}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.put(
    "/{document_id}/nav-tab",
    response_model=TabWorkspaceAPIResponse,
    summary="Move a root tab to a different nav tab",
    responses={
        **COMMON_BAD_REQUEST_RESPONSE,
        **COMMON_NOT_FOUND_RESPONSE,
        **COMMON_CONFLICT_RESPONSE,
        **COMMON_FORBIDDEN_RESPONSE,
    },
    # Moving a root tab between nav tabs is a nav-tab-level operation
    # (project_ac_enforcement_gap.md's §6.8 nav-tab/hub split, 2026-09-04):
    # it used to carry the same `require_hub_admin` gate every other
    # /v2/nav-tabs mutation did, replaced here with `nav_tab_service.
    # move_tab_to_nav_tab_v2`'s own edit(OLD nav tab) AND edit(NEW nav tab)
    # check — the same two-parent judgement call `move_tab` above makes at
    # the gridstack level, one node kind up.
)
def move_tab_to_nav_tab(
    document_id: str,
    request: MoveTabToNavTabRequest,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
):
    validate_document_id(document_id)

    try:
        moved_workspace = move_tab_to_nav_tab_v2(
            db=db,
            tab_document_id=document_id,
            nav_tab_document_id=request.navTabDocumentId,
            access=access,
            session=session,
        )
        if moved_workspace is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        return {"data": moved_workspace}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)


@router.delete(
    "/{document_id}",
    summary="Delete tab subtree (v2)",
    responses={**COMMON_BAD_REQUEST_RESPONSE, **COMMON_NOT_FOUND_RESPONSE, **COMMON_FORBIDDEN_RESPONSE},
)
def delete_tab(
    document_id: str,
    db: Session = Depends(get_db_v2),
    access: ViewerAccess = Depends(get_viewer_access),
    session: edit_lock_service.EditSession = Depends(get_edit_session),
    keep_content: bool = False,
):
    validate_document_id(document_id)

    try:
        # `keep_content=true` (last sub-tab or last variant only, checked in
        # the service): the widgets move to the parent canvas and only the
        # tab is deleted. The response then also carries `moved_to` and
        # `parent_content`. See plan_last_tab_keep_content_2026-12-18.md.
        delete_result = delete_tab_subtree_by_document_id_v2(
            db=db, document_id=document_id, access=access, session=session, keep_content=keep_content
        )
        if delete_result is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        return {"data": delete_result}
    except AccessDeniedError as e:
        raise access_denied_to_http_exception(e)
    except ValueError as e:
        raise value_error_to_http_exception(e)
