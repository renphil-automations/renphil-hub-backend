"""Flow blueprints router — reusable flow templates and their tasks.

* `GET    /v2/flow-blueprints` — list every blueprint.
* `POST   /v2/flow-blueprints` — create a blueprint with its tasks.
* `PATCH  /v2/flow-blueprints/{blueprint_id}` — update a blueprint.
* `DELETE /v2/flow-blueprints/{blueprint_id}` — delete it with its flows.
* `GET    /v2/flow-blueprints/{blueprint_id}/tasks` — its tasks and prerequisites.
* `GET    /v2/flow-blueprints/{blueprint_id}/flow-count` — how many flows run it.
* `POST   /v2/flow-blueprints/tasks` — add a task to a blueprint.
* `PATCH  /v2/flow-blueprints/tasks/{task_id}` — update a blueprint task.
* `DELETE /v2/flow-blueprints/tasks/{task_id}` — delete a blueprint task.
* `POST   /v2/flow-blueprints/{blueprint_id}/categories` — assign categories.
* `DELETE /v2/flow-blueprints/{blueprint_id}/categories/{category_id}` — revoke one,
  from the blueprint and its tasks.
* `POST   /v2/flow-blueprints/tasks/{task_id}/categories` — assign categories
  the blueprint already holds.
* `DELETE /v2/flow-blueprints/tasks/{task_id}/categories/{category_id}` — revoke one.

The caller is always the JWT's user. A blueprint and its tasks are updated
and deleted by the blueprint's owner or an Admin on All Scopes.

View As (`view_as`, `anonymous`) on the writes: Admin on All Scopes follows
the selected pairs; ownership stays the real caller's. Every write, creation
included, is refused under `anonymous`. Reads are open to everyone.

Every edit (PATCH, task POST / DELETE, category POST / DELETE) requires the
`apply_to_existing_flows` query parameter. `true`, or a blueprint without
flows: the blueprint is edited and the change reaches its flows. `false` on
a blueprint with flows: the change is saved as a new version of it (next
`version` of its family) and its flows keep the version they run;
`created_version` says so. Deleting a blueprint deletes that version only.

Titles are unique (case-insensitive) across blueprints and versions; a new
version is titled `<title> (v<version>)`. Any edit that would create a
version whose title is taken returns 409 `BLUEPRINT_TITLE_EXISTS`.
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query
from sqlalchemy.orm import Session

from app.db_v2.database import get_db_v2
from app.dependencies import (
    CurrentHubUser,
    get_current_hub_user,
    get_view_as_anonymous,
    get_view_as_selection,
    is_hub_admin,
)
from app.schemas.task_flows import (
    AssignCategoriesRequest,
    BlueprintCategoriesResponse,
    BlueprintFlowCountResponse,
    BlueprintTaskCategoriesResponse,
    BlueprintTaskMutationResponse,
    CreateBlueprintTaskRequest,
    CreateFlowBlueprintRequest,
    CreateFlowBlueprintResponse,
    DeleteBlueprintTaskResponse,
    DeleteResponse,
    ListBlueprintTasksResponse,
    ListFlowBlueprintsResponse,
    UpdateBlueprintTaskRequest,
    UpdateFlowBlueprintRequest,
    UpdateFlowBlueprintResponse,
)
from app.services import flow_blueprint_service, view_as_service
from app.services.rbac_graph_service import RbacClosures
from app.services.task_flow_service import TaskFlowError

router = APIRouter(prefix="/v2/flow-blueprints", tags=["Flow Blueprints"])

_CYCLE_422 = "Invalid body, a prerequisite cycle (`PREREQUISITE_CYCLE`), or a task of another blueprint"

ANONYMOUS_READ_ONLY_CODE = "VIEW_AS_ANONYMOUS_READ_ONLY"
_VIEW_AS_403 = (
    "View As refused (the caller may not adopt one or more of the given pairs), or "
    f"`{ANONYMOUS_READ_ONLY_CODE}`: blueprints can't be changed with `anonymous=true`"
)


def _writer_is_admin(
    selection: view_as_service.ViewAsSelection | None = Depends(get_view_as_selection),
    anonymous: bool = Depends(get_view_as_anonymous),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> bool:
    """For the writes: refused under ``anonymous``; otherwise whether the
    caller, or the selected View As pairs, are Admin on All Scopes."""
    if anonymous:
        raise HTTPException(
            status_code=403,
            detail={
                "code": ANONYMOUS_READ_ONLY_CODE,
                "message": "Flow blueprints can't be created, edited or deleted in anonymous View As mode.",
            },
        )
    if selection is None:
        return is_hub_admin(db, current)
    return view_as_service.any_pair_is_hub_admin(db, selection.targets, closures=RbacClosures(db))


def _apply_to_existing_flows() -> bool:
    return Query(
        ...,
        description="Apply the change to the flows of this blueprint version too. When false and the "
        "blueprint has flows, the change is saved as a new version and the flows are left as they are.",
    )


def _to_http(error: TaskFlowError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail={"code": error.code, "message": error.message})


@router.get("", response_model=ListFlowBlueprintsResponse, summary="List flow blueprints")
def list_blueprints(
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> ListFlowBlueprintsResponse:
    return ListFlowBlueprintsResponse(blueprints=flow_blueprint_service.list_blueprints(db))


@router.post(
    "",
    dependencies=[Depends(_writer_is_admin)],
    response_model=CreateFlowBlueprintResponse,
    status_code=201,
    summary="Create a flow blueprint with its tasks",
    description="""
The caller becomes the owner of the blueprint and of its tasks. Tasks are
linked by their request-local `key`: `prerequisite_keys` lists the keys of
the tasks that must be done first. Refused if the links form a cycle. A
task's `category_ids` must be among the blueprint's. Each returned task
carries its `key`.
""",
    responses={
        403: {"description": _VIEW_AS_403},
        404: {"description": "`CATEGORY_NOT_FOUND`"},
        409: {"description": "`BLUEPRINT_TITLE_EXISTS`: another blueprint or version has this title (case-insensitive)"},
        422: {"description": _CYCLE_422 + ", duplicate or unknown keys, `CATEGORY_NOT_ON_BLUEPRINT`"},
    },
)
def create_blueprint(
    body: CreateFlowBlueprintRequest = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> CreateFlowBlueprintResponse:
    try:
        result = flow_blueprint_service.create_blueprint(
            db,
            caller_id=current.hub_user_id,
            title=body.title,
            description=body.description,
            category_ids=body.category_ids,
            settings={
                **body.notification_settings.flow_owners.model_dump(),
                **body.notification_settings.assignees.model_dump(),
            },
            tasks=[item.model_dump() for item in body.tasks],
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return CreateFlowBlueprintResponse(**result)


@router.patch(
    "/{blueprint_id}",
    response_model=UpdateFlowBlueprintResponse,
    summary="Update a flow blueprint",
    description="The blueprint's owner or an Admin on All Scopes. Partial update of `title`, `description`, "
    "`category_ids` (replaces the categories; removed ones are also removed from its tasks); its flows' last "
    "update follows. `notification_settings` changes only the settings present and notifies no one.",
    responses={
        400: {"description": "No updatable field was provided"},
        403: {"description": "Not the blueprint owner or an Admin on All Scopes, or " + _VIEW_AS_403},
        404: {"description": "Blueprint not found, or `CATEGORY_NOT_FOUND`"},
        409: {"description": "`BLUEPRINT_TITLE_EXISTS`: another blueprint or version has this title (case-insensitive)"},
    },
)
def update_blueprint(
    blueprint_id: int = Path(...),
    body: UpdateFlowBlueprintRequest = Body(...),
    apply_to_existing_flows: bool = _apply_to_existing_flows(),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> UpdateFlowBlueprintResponse:
    changes = {field: getattr(body, field) for field in body.model_fields_set if field != "notification_settings"}
    if body.notification_settings is not None:
        changes.update(body.notification_settings.flat())
    try:
        result = flow_blueprint_service.update_blueprint(
            db,
            blueprint_id,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            changes=changes,
            apply_to_existing_flows=apply_to_existing_flows,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return UpdateFlowBlueprintResponse(**result)


@router.delete(
    "/{blueprint_id}",
    response_model=DeleteResponse,
    summary="Delete a flow blueprint",
    description="The blueprint's owner or an Admin on All Scopes. Deletes this version only: its blueprint "
    "tasks, every flow instantiated from it and their tasks.",
    responses={
        403: {"description": "Not the blueprint owner or an Admin on All Scopes, or " + _VIEW_AS_403},
        404: {"description": "Blueprint not found"},
    },
)
def delete_blueprint(
    blueprint_id: int = Path(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> DeleteResponse:
    try:
        flow_blueprint_service.delete_blueprint(
            db, blueprint_id, caller_id=current.hub_user_id, is_admin=is_admin
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return DeleteResponse(deleted_id=blueprint_id)


@router.get(
    "/{blueprint_id}/tasks",
    response_model=ListBlueprintTasksResponse,
    summary="List a flow blueprint's tasks",
    responses={404: {"description": "Blueprint not found"}},
)
def list_blueprint_tasks(
    blueprint_id: int = Path(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> ListBlueprintTasksResponse:
    try:
        result = flow_blueprint_service.list_blueprint_tasks(db, blueprint_id)
    except TaskFlowError as e:
        raise _to_http(e)
    return ListBlueprintTasksResponse(**result)


@router.get(
    "/{blueprint_id}/flow-count",
    response_model=BlueprintFlowCountResponse,
    summary="Count a flow blueprint's flows",
    description="How many flows were created from this blueprint version, in every component. Before an edit: "
    "when it's 0, the edit can't create a version, so there's no need to ask about `apply_to_existing_flows`.",
    responses={404: {"description": "Blueprint not found"}},
)
def count_blueprint_flows(
    blueprint_id: int = Path(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> BlueprintFlowCountResponse:
    try:
        result = flow_blueprint_service.count_flows(db, blueprint_id)
    except TaskFlowError as e:
        raise _to_http(e)
    return BlueprintFlowCountResponse(**result)


@router.post(
    "/tasks",
    response_model=BlueprintTaskMutationResponse,
    status_code=201,
    summary="Add a task to a flow blueprint",
    description="""
Blueprint owner or Admin on All Scopes; the caller owns the new task. It comes after
`prerequisite_task_ids` and before `dependent_task_ids` (same blueprint).
When both are given, the direct links from those dependents to those
prerequisites are removed: the path through the new task keeps them.
Refused if it would create a cycle. Its `category_ids` must be among the
blueprint's. A Pending instance of the task is added
to every flow of the blueprint, assigned to the flow's assignees; the tasks
depending on it are disabled.
""",
    responses={403: {"description": "Not the blueprint owner or an Admin on All Scopes, or " + _VIEW_AS_403},
               404: {"description": "Blueprint not found, or `CATEGORY_NOT_FOUND`"},
               422: {"description": _CYCLE_422 + ", or `CATEGORY_NOT_ON_BLUEPRINT`"}},
)
def create_blueprint_task(
    body: CreateBlueprintTaskRequest = Body(...),
    apply_to_existing_flows: bool = _apply_to_existing_flows(),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> BlueprintTaskMutationResponse:
    fields = body.model_dump(
        exclude={"flow_blueprint_id", "prerequisite_task_ids", "dependent_task_ids", "category_ids"}
    )
    try:
        result = flow_blueprint_service.create_blueprint_task(
            db,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            flow_blueprint_id=body.flow_blueprint_id,
            fields=fields,
            prerequisite_task_ids=body.prerequisite_task_ids,
            dependent_task_ids=body.dependent_task_ids,
            category_ids=body.category_ids,
            apply_to_existing_flows=apply_to_existing_flows,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return BlueprintTaskMutationResponse(**result)


@router.patch(
    "/tasks/{task_id}",
    response_model=BlueprintTaskMutationResponse,
    summary="Update a blueprint task",
    description="""
The blueprint's owner or an Admin on All Scopes. Partial update; the id lists
replace the task's categories (among the blueprint's), prerequisites and
dependents. A removed link is just
removed; for an added one, direct links it makes transitive are removed.
Refused if it would create a cycle. Field and link changes are applied to
every instance of the task, and `is_enabled` is recomputed in every flow.
""",
    responses={400: {"description": "No updatable field was provided"},
               403: {"description": "Not the blueprint owner or an Admin on All Scopes, or " + _VIEW_AS_403},
               404: {"description": "Blueprint task not found, or `CATEGORY_NOT_FOUND`"},
               422: {"description": _CYCLE_422 + ", or `CATEGORY_NOT_ON_BLUEPRINT`"}},
)
def update_blueprint_task(
    task_id: int = Path(...),
    body: UpdateBlueprintTaskRequest = Body(...),
    apply_to_existing_flows: bool = _apply_to_existing_flows(),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> BlueprintTaskMutationResponse:
    changes = {field: getattr(body, field) for field in body.model_fields_set}
    try:
        result = flow_blueprint_service.update_blueprint_task(
            db,
            task_id,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            changes=changes,
            apply_to_existing_flows=apply_to_existing_flows,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return BlueprintTaskMutationResponse(**result)


@router.delete(
    "/tasks/{task_id}",
    response_model=DeleteBlueprintTaskResponse,
    summary="Delete a blueprint task",
    description="""
The blueprint's owner or an Admin on All Scopes. Its prerequisites become
direct prerequisites of its dependents (no duplicates), and its instances
are deleted from every flow the same way; tasks whose remaining
prerequisites are all Completed or Skipped are enabled.
""",
    responses={403: {"description": "Not the blueprint owner or an Admin on All Scopes, or " + _VIEW_AS_403},
               404: {"description": "Blueprint task not found"}},
)
def delete_blueprint_task(
    task_id: int = Path(...),
    apply_to_existing_flows: bool = _apply_to_existing_flows(),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> DeleteBlueprintTaskResponse:
    try:
        result = flow_blueprint_service.delete_blueprint_task(
            db,
            task_id,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            apply_to_existing_flows=apply_to_existing_flows,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return DeleteBlueprintTaskResponse(**result)


# ---------------------------------------------------------
# Categories
# ---------------------------------------------------------

_MANAGER_403 = {403: {"description": "Not the blueprint owner or an Admin on All Scopes, or " + _VIEW_AS_403}}


@router.post(
    "/{blueprint_id}/categories",
    response_model=BlueprintCategoriesResponse,
    summary="Assign categories to a flow blueprint",
    description="The blueprint's owner or an Admin on All Scopes. Already assigned categories are ignored. "
    "Returns the blueprint's categories.",
    responses={**_MANAGER_403, 404: {"description": "Blueprint not found, or `CATEGORY_NOT_FOUND`"}},
)
def assign_blueprint_categories(
    blueprint_id: int = Path(...),
    body: AssignCategoriesRequest = Body(...),
    apply_to_existing_flows: bool = _apply_to_existing_flows(),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> BlueprintCategoriesResponse:
    try:
        result = flow_blueprint_service.assign_blueprint_categories(
            db,
            blueprint_id,
            body.category_ids,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            apply_to_existing_flows=apply_to_existing_flows,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return BlueprintCategoriesResponse(**result)


@router.delete(
    "/{blueprint_id}/categories/{category_id}",
    response_model=BlueprintCategoriesResponse,
    summary="Revoke a category from a flow blueprint",
    description="The blueprint's owner or an Admin on All Scopes. Also revoked from the blueprint's tasks. "
    "Returns the blueprint's remaining categories.",
    responses={**_MANAGER_403, 404: {"description": "Blueprint not found, or `CATEGORY_NOT_ASSIGNED`"}},
)
def revoke_blueprint_category(
    blueprint_id: int = Path(...),
    category_id: int = Path(...),
    apply_to_existing_flows: bool = _apply_to_existing_flows(),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> BlueprintCategoriesResponse:
    try:
        result = flow_blueprint_service.revoke_blueprint_category(
            db,
            blueprint_id,
            category_id,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            apply_to_existing_flows=apply_to_existing_flows,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return BlueprintCategoriesResponse(**result)


@router.post(
    "/tasks/{task_id}/categories",
    response_model=BlueprintTaskCategoriesResponse,
    summary="Assign categories to a blueprint task",
    description="The blueprint's owner or an Admin on All Scopes. Each category must already be assigned to "
    "the task's blueprint; already assigned ones are ignored. Returns the task's categories.",
    responses={
        **_MANAGER_403,
        404: {"description": "Blueprint task not found, or `CATEGORY_NOT_FOUND`"},
        422: {"description": "`CATEGORY_NOT_ON_BLUEPRINT`: a category isn't assigned to the task's blueprint"},
    },
)
def assign_task_categories(
    task_id: int = Path(...),
    body: AssignCategoriesRequest = Body(...),
    apply_to_existing_flows: bool = _apply_to_existing_flows(),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> BlueprintTaskCategoriesResponse:
    try:
        result = flow_blueprint_service.assign_task_categories(
            db,
            task_id,
            body.category_ids,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            apply_to_existing_flows=apply_to_existing_flows,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return BlueprintTaskCategoriesResponse(**result)


@router.delete(
    "/tasks/{task_id}/categories/{category_id}",
    response_model=BlueprintTaskCategoriesResponse,
    summary="Revoke a category from a blueprint task",
    description="The blueprint's owner or an Admin on All Scopes. Returns the task's remaining categories.",
    responses={**_MANAGER_403, 404: {"description": "Blueprint task not found, or `CATEGORY_NOT_ASSIGNED`"}},
)
def revoke_task_category(
    task_id: int = Path(...),
    category_id: int = Path(...),
    apply_to_existing_flows: bool = _apply_to_existing_flows(),
    current: CurrentHubUser = Depends(get_current_hub_user),
    is_admin: bool = Depends(_writer_is_admin),
    db: Session = Depends(get_db_v2),
) -> BlueprintTaskCategoriesResponse:
    try:
        result = flow_blueprint_service.revoke_task_category(
            db,
            task_id,
            category_id,
            caller_id=current.hub_user_id,
            is_admin=is_admin,
            apply_to_existing_flows=apply_to_existing_flows,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return BlueprintTaskCategoriesResponse(**result)
