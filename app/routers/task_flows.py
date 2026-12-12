"""Task Flow component router — flows instantiated from a flow blueprint in a
`task_flow` component, and their tasks.

* `GET    /v2/task-flows/components/{component_id}/flows` — list flows with their tasks.
* `POST   /v2/task-flows/flows` — instantiate a blueprint (caller becomes the owner).
* `PATCH  /v2/task-flows/flows/{flow_id}` — update assignees, mode, hold.
* `DELETE /v2/task-flows/flows/{flow_id}` — delete a flow and its tasks.
* `DELETE /v2/task-flows/components/{component_id}/flows` — delete a set of a component's flows.
* `GET    /v2/task-flows/flows/{flow_id}/tasks` — a flow's tasks.
* `PATCH  /v2/task-flows/tasks/{task_id}` — update a flow task's assignees or status.

All accept the View As parameters (`view_as`, `view_as_from`, `anonymous`),
like the Task Manager: component access, edit rights and Admin on All Scopes
follow the selected pairs; writes are refused under `anonymous` and recorded
as the real caller's.
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Path
from sqlalchemy.orm import Session

from app.db_v2.database import get_db_v2
from app.dependencies import (
    CurrentHubUser,
    ViewAsAccess,
    get_current_hub_user,
    get_view_as_access,
    get_view_as_anonymous,
    get_view_as_selection,
    is_hub_admin,
)
from app.schemas.task_flows import (
    CreateFlowRequest,
    DeleteFlowResponse,
    DeleteFlowsRequest,
    DeleteFlowsResponse,
    FlowsMutationResponse,
    FlowTaskMutationResponse,
    ListFlowsResponse,
    ListFlowTasksResponse,
    UpdateFlowRequest,
    UpdateFlowTaskRequest,
)
from app.services import task_flow_service, view_as_service
from app.services.access_visibility_service import granted_single_node
from app.services.rbac_graph_service import RbacClosures
from app.services.resource_grant_service import GrantMatch

router = APIRouter(prefix="/v2/task-flows", tags=["Task Flows"])

ANONYMOUS_READ_ONLY_CODE = "VIEW_AS_ANONYMOUS_READ_ONLY"

_VIEW_AS_400 = "View As: a malformed `view_as` pair, an unknown key, or too many pairs"
_VIEW_AS_403 = (
    "View As refused (the caller may not adopt one or more of the given pairs), or "
    f"`{ANONYMOUS_READ_ONLY_CODE}`: flows can't be changed with `anonymous=true`"
)
_MANAGERS = "the flow owner, an editor of the Task Flow component, or an Admin on All Scopes"


def _refuse_anonymous(anonymous: bool = Depends(get_view_as_anonymous)) -> None:
    if anonymous:
        raise HTTPException(
            status_code=403,
            detail={
                "code": ANONYMOUS_READ_ONLY_CODE,
                "message": "Flows can't be created, edited or deleted in anonymous View As mode.",
            },
        )


def _flow_permissions(
    db: Session,
    current: CurrentHubUser,
    selection: view_as_service.ViewAsSelection | None = None,
) -> tuple[bool, task_flow_service.ComponentEditCheck]:
    """``(is Admin on All Scopes, component_id -> has edit on it)`` for the
    caller, or for the selected View As pairs."""
    closures = RbacClosures(db)
    if selection is None:
        admin = is_hub_admin(db, current, closures=closures)
    else:
        admin = view_as_service.any_pair_is_hub_admin(db, selection.targets, closures=closures)
    view_as_grants: list[list[GrantMatch]] = []
    cache: dict[int, bool] = {}

    def _grants() -> list[GrantMatch] | None:
        if selection is None:
            return None
        if not view_as_grants:
            view_as_grants.append(
                view_as_service.view_as_grants(db, selection.targets, user_id=current.hub_user_id, closures=closures)
            )
        return view_as_grants[0]

    def can_edit_component(component_id: int) -> bool:
        if component_id not in cache:
            cache[component_id] = granted_single_node(
                db,
                current.hub_user_id,
                ("component", component_id),
                is_admin=admin,
                closures=closures,
                edit_only=True,
                grants=_grants(),
            )
        return cache[component_id]

    return admin, can_edit_component


def _view_as_echo(selection: view_as_service.ViewAsSelection | None) -> dict:
    return {
        "view_as": selection is not None,
        "view_as_from": selection.view_as_from if selection is not None else None,
    }


def _to_http(error: task_flow_service.TaskFlowError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail={"code": error.code, "message": error.message})


@router.get(
    "/components/{component_id}/flows",
    response_model=ListFlowsResponse,
    summary="List the flows of a Task Flow component",
    description="""
The caller needs at least view on the component.

* Admin on All Scopes, or edit on the component → every flow.
* Otherwise → the flows the caller owns or is assigned to.

**View As** (`view_as` pairs, `anonymous`): view and edit on the component
follow the selected pairs, plus content shared directly with the caller
unless `anonymous`. Edit through them shows every flow, even with `anonymous`.
Without `anonymous`, the caller's own and assigned flows are still listed;
with it, they aren't.

Each flow comes with all its tasks.
""",
    responses={
        400: {"description": f"The component is not a Task Flow component, or {_VIEW_AS_400}"},
        403: {"description": f"The component is visible but its content isn't shared with you, or {_VIEW_AS_403}"},
        404: {"description": "Component not found or not visible to you"},
    },
)
def list_flows(
    component_id: int = Path(..., description="The Task Flow component's id."),
    current: CurrentHubUser = Depends(get_current_hub_user),
    anonymous: bool = Depends(get_view_as_anonymous),
    view_as_access: ViewAsAccess = Depends(get_view_as_access),
    db: Session = Depends(get_db_v2),
) -> ListFlowsResponse:
    try:
        result = task_flow_service.list_flows(
            db, component_id, caller_id=current.hub_user_id, access=view_as_access.access, anonymous=anonymous
        )
    except task_flow_service.TaskFlowError as e:
        raise _to_http(e)
    return ListFlowsResponse(view_as=view_as_access.view_as, view_as_from=view_as_access.view_as_from, **result)


@router.post(
    "/flows",
    response_model=FlowsMutationResponse,
    status_code=201,
    summary="Instantiate a flow blueprint in a Task Flow component",
    description="""
The caller becomes the owner of the flow(s) and their tasks, and needs view
on the component. One task is created per blueprint task; `tasks` configures
them by `blueprint_task_id` (each at most once, same blueprint).

* Assignees: a task item's assignees join the flow's; a flow assignee found
  in no task item is added to every task. Each must have view on the
  component and no uncompleted flow of this blueprint (in any component).
* `mode`: `1-person` (exactly one assignee overall), `group` (one flow),
  `1-per-person` (one flow per assignee, every task assigned to them).
* The flow's status is computed from its tasks (`Pending` without any); it
  can't be set. A task can only start beyond `Pending` once all its direct
  and indirect prerequisites start Completed/Skipped. Tasks start enabled
  when they are.
* `is_on_hold`: puts the flow and all its tasks on hold.
""",
    dependencies=[Depends(_refuse_anonymous)],
    responses={
        400: {"description": f"Not a Task Flow component, or {_VIEW_AS_400}"},
        403: {"description": f"No view access to the component, or {_VIEW_AS_403}"},
        404: {"description": "Component / blueprint / assignee not found"},
        409: {"description": "`ALREADY_ASSIGNED`"},
        422: {"description": "Invalid body, assignee count for the mode, a task of another blueprint, "
                             "`ASSIGNEE_NO_ACCESS`, `PREREQUISITES_INCOMPLETE`"},
    },
)
def create_flows(
    body: CreateFlowRequest = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    view_as_access: ViewAsAccess = Depends(get_view_as_access),
    db: Session = Depends(get_db_v2),
) -> FlowsMutationResponse:
    try:
        flows = task_flow_service.create_flows(
            db,
            caller_id=current.hub_user_id,
            access=view_as_access.access,
            component_id=body.component_id,
            flow_blueprint_id=body.flow_blueprint_id,
            mode=body.mode,
            is_on_hold=body.is_on_hold,
            assignee_ids=body.assignees,
            task_items=[item.model_dump() for item in body.tasks],
        )
    except task_flow_service.TaskFlowError as e:
        raise _to_http(e)
    return FlowsMutationResponse(flows=flows, view_as=view_as_access.view_as, view_as_from=view_as_access.view_as_from)


@router.patch(
    "/flows/{flow_id}",
    response_model=FlowsMutationResponse,
    summary="Update a flow",
    description=f"""
Only {_MANAGERS}. Partial update; the flow's status can't be set, it
follows its tasks:

* `mode`: any change, but a flow becomes `1-person` only with a single
  assignee (`INVALID_MODE_TRANSITION`). Task statuses are kept. `group` ->
  `1-per-person`: the flow stays with its earliest assignee (after the
  `assignees` change, if any), every task is assigned to them, and each
  other assignee gets a new 1-per-person flow (all tasks Pending).
* `assignees` (replaces the list): added users are added to every task,
  removed users are removed from the flow and its tasks. `1-person`: the
  single assignee is swapped on its tasks. `1-per-person`: the flow keeps its
  assignee; each new user gets a new 1-per-person flow (all tasks Pending).
* `is_on_hold`: holds / releases the flow and all its tasks. While held,
  its tasks' statuses can't change (`TASK_ON_HOLD` on the task endpoint).

`flows` lists the updated flow first, then any new 1-per-person flows.
""",
    dependencies=[Depends(_refuse_anonymous)],
    responses={
        400: {"description": f"No updatable field was provided, or {_VIEW_AS_400}"},
        403: {"description": f"Not allowed, or {_VIEW_AS_403}"},
        404: {"description": "Flow / assignee not found"},
        409: {"description": "`ALREADY_ASSIGNED`"},
        422: {"description": "`INVALID_MODE_TRANSITION`, `INVALID_ASSIGNEES`, `ASSIGNEE_NO_ACCESS`"},
    },
)
def update_flow(
    flow_id: int = Path(...),
    body: UpdateFlowRequest = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    selection: view_as_service.ViewAsSelection | None = Depends(get_view_as_selection),
    db: Session = Depends(get_db_v2),
) -> FlowsMutationResponse:
    changes = {field: getattr(body, field) for field in body.model_fields_set}
    is_admin, can_edit_component = _flow_permissions(db, current, selection)
    try:
        flows = task_flow_service.update_flow(
            db,
            flow_id,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            can_edit_component=can_edit_component,
            changes=changes,
        )
    except task_flow_service.TaskFlowError as e:
        raise _to_http(e)
    return FlowsMutationResponse(flows=flows, **_view_as_echo(selection))


@router.delete(
    "/flows/{flow_id}",
    response_model=DeleteFlowResponse,
    summary="Delete a flow and its tasks",
    description=f"Only {_MANAGERS}. The flow blueprint and its tasks are kept.",
    dependencies=[Depends(_refuse_anonymous)],
    responses={403: {"description": f"Not allowed, or {_VIEW_AS_403}"}, 404: {"description": "Flow not found"}},
)
def delete_flow(
    flow_id: int = Path(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    selection: view_as_service.ViewAsSelection | None = Depends(get_view_as_selection),
    db: Session = Depends(get_db_v2),
) -> DeleteFlowResponse:
    is_admin, can_edit_component = _flow_permissions(db, current, selection)
    try:
        task_flow_service.delete_flow(
            db, flow_id, caller_id=current.hub_user_id, is_admin=is_admin, can_edit_component=can_edit_component
        )
    except task_flow_service.TaskFlowError as e:
        raise _to_http(e)
    return DeleteFlowResponse(deleted_id=flow_id, **_view_as_echo(selection))


@router.delete(
    "/components/{component_id}/flows",
    response_model=DeleteFlowsResponse,
    summary="Delete a set of a component's flows and their tasks",
    description="""
Deletes every listed flow with its tasks, or none of them. The flow
blueprints and their tasks are kept.

Allowed for an editor of the component or an Admin on All Scopes; otherwise
only when the caller owns every listed flow.

**View As**: edit and Admin on All Scopes follow the selected pairs, plus
content shared directly with the caller. Refused under `anonymous`.
""",
    dependencies=[Depends(_refuse_anonymous)],
    responses={
        400: {"description": f"The component is not a Task Flow component, or {_VIEW_AS_400}"},
        403: {"description": f"Not allowed, or {_VIEW_AS_403}"},
        404: {"description": "Component not visible, or `FLOW_NOT_FOUND`: a flow isn't in this component"},
    },
)
def delete_component_flows(
    component_id: int = Path(..., description="The Task Flow component's id."),
    body: DeleteFlowsRequest = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    view_as_access: ViewAsAccess = Depends(get_view_as_access),
    db: Session = Depends(get_db_v2),
) -> DeleteFlowsResponse:
    try:
        deleted = task_flow_service.delete_component_flows(
            db,
            component_id,
            body.flow_ids,
            caller_id=current.hub_user_id,
            access=view_as_access.access,
        )
    except task_flow_service.TaskFlowError as e:
        raise _to_http(e)
    return DeleteFlowsResponse(
        component_id=component_id,
        deleted_ids=deleted,
        view_as=view_as_access.view_as,
        view_as_from=view_as_access.view_as_from,
    )


@router.get(
    "/flows/{flow_id}/tasks",
    response_model=ListFlowTasksResponse,
    summary="List a flow's tasks",
    description="""
Same visibility as the component's flow list (View As included): an editor
of the component or an Admin on All Scopes, otherwise the flow's owner or one
of its assignees (not under `anonymous`).
""",
    responses={
        403: {"description": f"Not allowed, or {_VIEW_AS_403}"},
        404: {"description": "Flow not found, or its component isn't visible to you"},
    },
)
def list_flow_tasks(
    flow_id: int = Path(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    anonymous: bool = Depends(get_view_as_anonymous),
    view_as_access: ViewAsAccess = Depends(get_view_as_access),
    db: Session = Depends(get_db_v2),
) -> ListFlowTasksResponse:
    try:
        result = task_flow_service.list_flow_tasks(
            db, flow_id, caller_id=current.hub_user_id, access=view_as_access.access, anonymous=anonymous
        )
    except task_flow_service.TaskFlowError as e:
        raise _to_http(e)
    return ListFlowTasksResponse(view_as=view_as_access.view_as, view_as_from=view_as_access.view_as_from, **result)


@router.patch(
    "/tasks/{task_id}",
    response_model=FlowTaskMutationResponse,
    summary="Update a flow task",
    description=f"""
Partial update:

* `assignees` (replaces the list): {_MANAGERS}. In a `1-person` or
  `1-per-person` flow, only the flow's assignee (or nobody). In a `group` flow,
  new users also join the flow. Each must have view on the component.
* `status`: the same people, or an assignee when `editable_by_assignee` is
  true. `Skipped` follows the same rule. The status can't change while the
  task is disabled (`is_enabled` false) or on hold. Afterwards `is_enabled`
  is recomputed across the flow: reopening a done task disables every task
  depending on it, and the flow's status follows.
""",
    dependencies=[Depends(_refuse_anonymous)],
    responses={
        400: {"description": f"No updatable field was provided, or {_VIEW_AS_400}"},
        403: {"description": f"Not allowed (`FORBIDDEN`), or {_VIEW_AS_403}"},
        404: {"description": "Task / assignee not found"},
        409: {"description": "`TASK_ON_HOLD`, `TASK_DISABLED`, `ALREADY_ASSIGNED`"},
        422: {"description": "`INVALID_ASSIGNEES`, `ASSIGNEE_NO_ACCESS`"},
    },
)
def update_flow_task(
    task_id: int = Path(...),
    body: UpdateFlowTaskRequest = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    selection: view_as_service.ViewAsSelection | None = Depends(get_view_as_selection),
    db: Session = Depends(get_db_v2),
) -> FlowTaskMutationResponse:
    changes = {field: getattr(body, field) for field in body.model_fields_set}
    is_admin, can_edit_component = _flow_permissions(db, current, selection)
    try:
        result = task_flow_service.update_flow_task(
            db,
            task_id,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            can_edit_component=can_edit_component,
            changes=changes,
        )
    except task_flow_service.TaskFlowError as e:
        raise _to_http(e)
    return FlowTaskMutationResponse(**result, **_view_as_echo(selection))
