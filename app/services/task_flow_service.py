"""Task Flow component — flow instances (``task_flows``) linked to a
``task_flow`` component by ``component_id``, and their tasks (``tasks`` rows
with ``flow_id`` / ``blueprint_task_id`` set).

A flow is instantiated from a flow blueprint: one task per blueprint task,
with the blueprint's prerequisite edges copied into ``task_prerequisites``.

Access:

* Read a component's flows (and a flow's tasks): view on the component.
  Admins on All Scopes and editors of the component see every flow; others
  the flows they own or are assigned to. Under View As, access follows the
  selected pairs plus the caller's direct shares; with ``anonymous`` the
  caller's own and assigned flows aren't included.
* Manage a flow (update, delete, change its tasks' assignees): the flow
  owner, an editor of the component, or an Admin on All Scopes.
* Change a task's status (``Skipped`` included): the same, or one of its
  assignees while its ``editable_by_assignee`` is true.

Enablement: a task is enabled (``is_enabled``) once every direct or indirect
prerequisite is ``Completed`` or ``Skipped``; a disabled task's status
can't change. It's recomputed across the flow on every status or structure
change, so reopening a done task disables everything depending on it.

Statuses: a flow's status is never set directly; it follows its tasks' — the
strongest status present wins (``STATUS_POWER``), so a flow is ``Skipped``
only when every task is — and is recomputed on every task change. A flow
without tasks starts ``Pending`` and keeps its status when it loses its last
task. A flow on hold puts all its tasks on hold; their status can't change
while held.

Modes: ``1-person`` (exactly one assignee), ``group`` (one flow for every
assignee), ``1-per-person`` (one ``1-person``-like flow per assignee). Any mode
change is allowed, except that a flow becomes ``1-person`` only with a
single assignee. group -> 1-per-person keeps the flow, its tasks and their
statuses with its earliest kept assignee (every task assigned to them) and
creates a ``Pending`` 1-per-person flow for each other assignee.

A user can't be assigned a second flow of the same blueprint, any of its
versions included, in any component, while a flow of it already assigned
to them isn't Completed or Skipped.

Notifications: ``task_flow_notification_service``.

Service functions raise ``TaskFlowError`` (carrying the HTTP status).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import false, or_
from sqlalchemy.orm import Session

from app.db_v2.models.component import ComponentV2
from app.db_v2.models.task import TaskAssigneeV2, TaskPrerequisiteV2, TaskV2
from app.db_v2.models.task_flow import (
    BlueprintTaskPrerequisiteV2,
    BlueprintTaskV2,
    FlowAssigneeV2,
    FlowBlueprintV2,
    TaskFlowV2,
)
from app.db_v2.models.user import UserV2
from app.services.access_visibility_service import NodeVerdict, ViewerAccess, users_granted_on_node
from app.services.task_flow_knowledge_sync import mark_flow_deleted, mark_flows
from app.services.task_flow_graph import (
    Edge,
    bridge_edges_on_removal,
    enabled_nodes,
    find_cycle,
    prerequisites_of,
)
from app.services.task_flow_notification_service import FlowNotifier
from app.services.task_manager_service import TASK_MODE_GROUP, TASK_MODE_INDIVIDUAL

TASK_FLOW_WIDGET_TYPE = "task_flow"

STATUS_PENDING = "Pending"
STATUS_IN_PROGRESS = "In Progress"
STATUS_COMPLETED = "Completed"
STATUS_BLOCKED = "Blocked"
STATUS_SKIPPED = "Skipped"
FLOW_STATUSES = (STATUS_PENDING, STATUS_IN_PROGRESS, STATUS_COMPLETED, STATUS_BLOCKED, STATUS_SKIPPED)
TASK_STATUSES = FLOW_STATUSES
# Descending power: the strongest status among a flow's tasks is the flow's.
STATUS_POWER = (STATUS_BLOCKED, STATUS_IN_PROGRESS, STATUS_PENDING, STATUS_COMPLETED, STATUS_SKIPPED)
DONE_STATUSES = (STATUS_COMPLETED, STATUS_SKIPPED)

MODE_ONE_PERSON = "1-person"
MODE_GROUP = "group"
MODE_ONE_PER_PERSON = "1-per-person"
FLOW_MODES = (MODE_ONE_PERSON, MODE_GROUP, MODE_ONE_PER_PERSON)

# Blueprint task fields copied onto (and kept in sync with) task instances.
INSTANCE_FIELDS = (
    "title",
    "description",
    "editable_by_assignee",
    "editable_via_webhook",
)

# ``component_id -> caller has edit on it``; supplied by the router.
ComponentEditCheck = Callable[[int], bool]


class TaskFlowError(Exception):
    def __init__(self, status_code: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code


class TaskFlowHasFlowsError(ValueError):
    """A Task Flow component that still has flows was about to be deleted.
    A ``ValueError`` so the v2 routers' ``value_error_to_http_exception``
    routes it (409 with ``detail.code``)."""

    code = "TASK_FLOW_HAS_FLOWS"

    def __init__(self, component_ids: list[int]) -> None:
        self.component_ids = component_ids
        super().__init__(
            "Cannot delete a Task Flow component that still has flows. "
            f"Delete its flows first (component ids: {', '.join(map(str, component_ids))})."
        )


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def dedupe(values: Iterable[int]) -> list[int]:
    return list(dict.fromkeys(values))


def _task_mode(assignee_count: int) -> str:
    return TASK_MODE_GROUP if assignee_count > 1 else TASK_MODE_INDIVIDUAL


# ---------------------------------------------------------
# Validation
# ---------------------------------------------------------


def _validate_choice(value: Any, allowed: tuple[str, ...], field: str, code: str) -> str:
    if value not in allowed:
        raise TaskFlowError(422, f"Invalid {field} {value!r}. Supported values: {', '.join(allowed)}", code)
    return value


def validate_task_status(status: Any) -> str:
    return _validate_choice(status, TASK_STATUSES, "status", "INVALID_STATUS")


def validate_mode(mode: Any) -> str:
    return _validate_choice(mode, FLOW_MODES, "mode", "INVALID_FLOW_MODE")


def derive_flow_status(task_statuses: Iterable[str]) -> str | None:
    """The flow status its tasks imply (``None`` with no tasks)."""
    present = set(task_statuses)
    for status in STATUS_POWER:
        if status in present:
            return status
    return None


def _validate_assignee_count(mode: str, assignee_ids: list[int]) -> None:
    if not assignee_ids:
        raise TaskFlowError(422, "A flow needs at least one assignee", "ASSIGNEES_REQUIRED")
    if mode == MODE_ONE_PERSON and len(assignee_ids) > 1:
        raise TaskFlowError(
            422,
            "A 1-person flow has exactly one assignee: the flow and every task must share it",
            "INVALID_ASSIGNEES",
        )


def _require_users_exist(db: Session, user_ids: list[int]) -> None:
    if not user_ids:
        return
    found = {
        row[0] for row in db.query(UserV2.id).filter(UserV2.id.in_(user_ids), UserV2.not_deleted()).all()
    }
    missing = [uid for uid in user_ids if uid not in found]
    if missing:
        raise TaskFlowError(404, f"No user found with id(s): {', '.join(map(str, missing))}", "ASSIGNEE_NOT_FOUND")


def _require_assignee_view(db: Session, component_id: int, user_ids: list[int]) -> None:
    """Every assignee needs at least view on the flow's component."""
    if not user_ids:
        return
    granted = users_granted_on_node(db, ("component", component_id))
    missing = [uid for uid in user_ids if uid not in granted]
    if missing:
        raise TaskFlowError(
            422,
            f"User(s) {', '.join(map(str, missing))} can't view this Task Flow component",
            "ASSIGNEE_NO_ACCESS",
        )


def _require_not_already_assigned(
    db: Session, blueprint_id: int, user_ids: list[int], exclude_flow_ids: Iterable[int] = ()
) -> None:
    """Refuse a user who already has a flow of this blueprint, or of any
    other version of it, in any component, that is neither Completed nor
    Skipped."""
    if not user_ids:
        return
    blueprint = db.get(FlowBlueprintV2, blueprint_id)
    root_id = (blueprint.root_blueprint_id if blueprint is not None else None) or blueprint_id
    versions = db.query(FlowBlueprintV2.id).filter(
        or_(FlowBlueprintV2.root_blueprint_id == root_id, FlowBlueprintV2.id == root_id)
    )
    query = (
        db.query(FlowAssigneeV2.assignee_id)
        .join(TaskFlowV2, TaskFlowV2.id == FlowAssigneeV2.flow_id)
        .filter(
            TaskFlowV2.flow_blueprint_id.in_(versions.scalar_subquery()),
            TaskFlowV2.status.notin_(DONE_STATUSES),
            FlowAssigneeV2.assignee_id.in_(user_ids),
        )
    )
    excluded = list(exclude_flow_ids)
    if excluded:
        query = query.filter(TaskFlowV2.id.notin_(excluded))
    taken = dedupe(row[0] for row in query.all())
    if taken:
        raise TaskFlowError(
            409,
            f"User(s) {', '.join(map(str, taken))} already have an unfinished flow of this blueprint "
            "(any version)",
            "ALREADY_ASSIGNED",
        )


def _validate_new_assignees(
    db: Session, flow_like: TaskFlowV2, user_ids: list[int], *, exclude_flow_ids: Iterable[int] = ()
) -> None:
    _require_users_exist(db, user_ids)
    _require_assignee_view(db, flow_like.component_id, user_ids)
    _require_not_already_assigned(db, flow_like.flow_blueprint_id, user_ids, exclude_flow_ids)


# ---------------------------------------------------------
# Loading
# ---------------------------------------------------------


def _component_node(component_id: int) -> tuple[str, int]:
    return ("component", component_id)


def _get_task_flow_component(db: Session, component_id: int) -> ComponentV2:
    component = db.query(ComponentV2).filter(ComponentV2.id == component_id).first()
    if component is None:
        raise TaskFlowError(404, "Task Flow component not found", "COMPONENT_NOT_FOUND")
    if component.type != TASK_FLOW_WIDGET_TYPE:
        raise TaskFlowError(400, f"Component {component_id} is not a Task Flow component", "NOT_A_TASK_FLOW")
    return component


def _require_component_view(db: Session, access: ViewerAccess, component_id: int) -> NodeVerdict:
    """View on the component, granted directly or inherited: 404 when it's
    invisible, 403 when only revealed, 400 for another component type."""
    node = _component_node(component_id)
    verdict = access.verdict(node)
    if not verdict.view:
        raise TaskFlowError(404, "Task Flow component not found", "COMPONENT_NOT_FOUND")
    if not access.is_granted(node):
        raise TaskFlowError(403, "You do not have view access to this Task Flow component", "FORBIDDEN")
    _get_task_flow_component(db, component_id)
    return verdict


def get_blueprint(db: Session, blueprint_id: int) -> FlowBlueprintV2:
    blueprint = db.get(FlowBlueprintV2, blueprint_id)
    if blueprint is None:
        raise TaskFlowError(404, "Flow blueprint not found", "FLOW_BLUEPRINT_NOT_FOUND")
    return blueprint


def _get_flow(db: Session, flow_id: int) -> TaskFlowV2:
    flow = db.get(TaskFlowV2, flow_id)
    if flow is None:
        raise TaskFlowError(404, "Flow not found", "FLOW_NOT_FOUND")
    return flow


def blueprint_tasks_of(db: Session, blueprint_id: int) -> list[BlueprintTaskV2]:
    return (
        db.query(BlueprintTaskV2)
        .filter(BlueprintTaskV2.flow_blueprint_id == blueprint_id)
        .order_by(BlueprintTaskV2.id)
        .all()
    )


def blueprint_edges(db: Session, blueprint_task_ids: Iterable[int]) -> list[Edge]:
    ids = list(blueprint_task_ids)
    if not ids:
        return []
    rows = (
        db.query(BlueprintTaskPrerequisiteV2.task_id, BlueprintTaskPrerequisiteV2.prerequisite_task_id)
        .filter(BlueprintTaskPrerequisiteV2.task_id.in_(ids))
        .order_by(BlueprintTaskPrerequisiteV2.id)
        .all()
    )
    return dedupe((t, p) for t, p in rows)


def flow_assignees(db: Session, flow_ids: Iterable[int]) -> dict[int, list[int]]:
    ids = set(flow_ids)
    result: dict[int, list[int]] = {fid: [] for fid in ids}
    if not ids:
        return result
    rows = (
        db.query(FlowAssigneeV2.flow_id, FlowAssigneeV2.assignee_id)
        .filter(FlowAssigneeV2.flow_id.in_(ids))
        .order_by(FlowAssigneeV2.id)
        .all()
    )
    for flow_id, assignee_id in rows:
        if assignee_id not in result[flow_id]:
            result[flow_id].append(assignee_id)
    return result


def flow_tasks(db: Session, flow_ids: Iterable[int]) -> dict[int, list[TaskV2]]:
    ids = set(flow_ids)
    result: dict[int, list[TaskV2]] = {fid: [] for fid in ids}
    if not ids:
        return result
    for task in db.query(TaskV2).filter(TaskV2.flow_id.in_(ids)).order_by(TaskV2.id).all():
        result[task.flow_id].append(task)
    return result


def task_assignees(db: Session, task_ids: Iterable[int]) -> dict[int, list[int]]:
    ids = set(task_ids)
    result: dict[int, list[int]] = {tid: [] for tid in ids}
    if not ids:
        return result
    rows = (
        db.query(TaskAssigneeV2.task_id, TaskAssigneeV2.assignee_id)
        .filter(TaskAssigneeV2.task_id.in_(ids))
        .order_by(TaskAssigneeV2.id)
        .all()
    )
    for task_id, assignee_id in rows:
        if assignee_id not in result[task_id]:
            result[task_id].append(assignee_id)
    return result


def task_edges(db: Session, task_ids: Iterable[int]) -> list[Edge]:
    ids = list(task_ids)
    if not ids:
        return []
    rows = (
        db.query(TaskPrerequisiteV2.task_id, TaskPrerequisiteV2.prerequisite_task_id)
        .filter(TaskPrerequisiteV2.task_id.in_(ids))
        .order_by(TaskPrerequisiteV2.id)
        .all()
    )
    return dedupe((t, p) for t, p in rows)


def flows_of_blueprint(db: Session, blueprint_id: int) -> list[TaskFlowV2]:
    return db.query(TaskFlowV2).filter(TaskFlowV2.flow_blueprint_id == blueprint_id).order_by(TaskFlowV2.id).all()


def users_by_id(db: Session, user_ids: Iterable[int | None]) -> dict[int, dict[str, Any]]:
    ids = {uid for uid in user_ids if uid is not None}
    if not ids:
        return {}
    return {
        user.id: {"id": user.id, "name": user.name, "email": user.email}
        for user in db.query(UserV2).filter(UserV2.id.in_(ids)).all()
    }


def user_summary(users: dict[int, dict[str, Any]], user_id: int | None) -> dict[str, Any] | None:
    if user_id is None:
        return None
    return users.get(user_id, {"id": user_id, "name": None, "email": None})


# ---------------------------------------------------------
# Writing
# ---------------------------------------------------------


def _set_task_assignees(db: Session, task: TaskV2, current: list[int], wanted: list[int]) -> bool:
    removed = [uid for uid in current if uid not in wanted]
    added = [uid for uid in wanted if uid not in current]
    if removed:
        db.query(TaskAssigneeV2).filter(
            TaskAssigneeV2.task_id == task.id, TaskAssigneeV2.assignee_id.in_(removed)
        ).delete(synchronize_session=False)
    for uid in added:
        db.add(TaskAssigneeV2(task_id=task.id, assignee_id=uid))
    task.mode = _task_mode(len(wanted))
    return bool(removed or added)


def _set_flow_assignees(db: Session, flow_id: int, current: list[int], wanted: list[int]) -> bool:
    removed = [uid for uid in current if uid not in wanted]
    added = [uid for uid in wanted if uid not in current]
    if removed:
        db.query(FlowAssigneeV2).filter(
            FlowAssigneeV2.flow_id == flow_id, FlowAssigneeV2.assignee_id.in_(removed)
        ).delete(synchronize_session=False)
    for uid in added:
        db.add(FlowAssigneeV2(flow_id=flow_id, assignee_id=uid))
    return bool(removed or added)


def _add_task_edges(db: Session, edges: Iterable[Edge]) -> None:
    for task_id, prerequisite_id in edges:
        db.add(TaskPrerequisiteV2(task_id=task_id, prerequisite_task_id=prerequisite_id))


def _remove_task_edges(db: Session, edges: Iterable[Edge]) -> None:
    for task_id, prerequisite_id in edges:
        db.query(TaskPrerequisiteV2).filter(
            TaskPrerequisiteV2.task_id == task_id, TaskPrerequisiteV2.prerequisite_task_id == prerequisite_id
        ).delete(synchronize_session=False)


def _require_acyclic(edges: Iterable[Edge], what: str) -> None:
    cycle = find_cycle(edges)
    if cycle:
        raise TaskFlowError(
            422,
            f"This change would create a prerequisite cycle between {what}: {' -> '.join(map(str, cycle))}",
            "PREREQUISITE_CYCLE",
        )


def _instantiate_task(
    db: Session,
    flow: TaskFlowV2,
    blueprint_task: BlueprintTaskV2,
    *,
    status: str,
    assignee_ids: list[int],
    caller_id: int,
    now: datetime,
) -> TaskV2:
    task = TaskV2(
        title=blueprint_task.title,
        description=blueprint_task.description,
        owner_id=flow.owner_id,
        status=status,
        component_id=flow.component_id,
        created_at=now,
        last_updated_at=now,
        status_last_updated_at=now,
        last_updated_by=caller_id,
        status_last_updated_by=caller_id,
        editable_by_assignee=blueprint_task.editable_by_assignee,
        editable_via_webhook=blueprint_task.editable_via_webhook,
        mode=_task_mode(len(assignee_ids)),
        flow_id=flow.id,
        blueprint_task_id=blueprint_task.id,
        is_on_hold=flow.is_on_hold,
    )
    db.add(task)
    db.flush()
    _set_task_assignees(db, task, [], assignee_ids)
    return task


def _instantiate_flow(
    db: Session,
    *,
    blueprint_tasks: list[BlueprintTaskV2],
    edges: list[Edge],
    component_id: int,
    blueprint_id: int,
    owner_id: int,
    caller_id: int,
    mode: str,
    status: str,
    is_on_hold: bool,
    flow_assignee_ids: list[int],
    task_statuses: dict[int, str],
    task_assignee_ids: dict[int, list[int]],
    now: datetime,
) -> TaskFlowV2:
    """Insert one flow with one task per blueprint task and the mapped edges."""
    flow = TaskFlowV2(
        status=status,
        flow_blueprint_id=blueprint_id,
        owner_id=owner_id,
        created_at=now,
        last_updated_at=now,
        last_updated_by=caller_id,
        component_id=component_id,
        is_on_hold=is_on_hold,
        status_last_updated_at=now,
        status_last_updated_by=caller_id,
        mode=mode,
    )
    db.add(flow)
    db.flush()
    _set_flow_assignees(db, flow.id, [], flow_assignee_ids)
    task_by_blueprint: dict[int, int] = {}
    for blueprint_task in blueprint_tasks:
        task = _instantiate_task(
            db,
            flow,
            blueprint_task,
            status=task_statuses.get(blueprint_task.id, STATUS_PENDING),
            assignee_ids=task_assignee_ids.get(blueprint_task.id, []),
            caller_id=caller_id,
            now=now,
        )
        task_by_blueprint[blueprint_task.id] = task.id
    _add_task_edges(
        db,
        [
            (task_by_blueprint[t], task_by_blueprint[p])
            for t, p in edges
            if t in task_by_blueprint and p in task_by_blueprint
        ],
    )
    refresh_enabled(db, [flow.id])
    return flow


def _delete_task_rows(db: Session, task_ids: list[int]) -> None:
    if not task_ids:
        return
    db.query(TaskPrerequisiteV2).filter(
        or_(TaskPrerequisiteV2.task_id.in_(task_ids), TaskPrerequisiteV2.prerequisite_task_id.in_(task_ids))
    ).delete(synchronize_session=False)
    db.query(TaskAssigneeV2).filter(TaskAssigneeV2.task_id.in_(task_ids)).delete(synchronize_session=False)
    db.query(TaskV2).filter(TaskV2.id.in_(task_ids)).delete(synchronize_session=False)


def delete_flow_rows(db: Session, flow_ids: list[int], extra_task_ids: Iterable[int] = ()) -> None:
    """Delete flows with their tasks, edges and assignee links (no commit)."""
    task_ids = dedupe(
        [row[0] for row in db.query(TaskV2.id).filter(TaskV2.flow_id.in_(flow_ids)).all()] if flow_ids else []
    )
    task_ids = dedupe([*task_ids, *extra_task_ids])
    _delete_task_rows(db, task_ids)
    if flow_ids:
        db.query(FlowAssigneeV2).filter(FlowAssigneeV2.flow_id.in_(flow_ids)).delete(synchronize_session=False)
        db.query(TaskFlowV2).filter(TaskFlowV2.id.in_(flow_ids)).delete(synchronize_session=False)


def refresh_enabled(db: Session, flow_ids: Iterable[int]) -> None:
    """Recompute ``is_enabled`` on every task of the flows."""
    db.flush()
    for tasks in flow_tasks(db, flow_ids).values():
        ids = [t.id for t in tasks]
        enabled = enabled_nodes(ids, task_edges(db, ids), [t.id for t in tasks if t.status in DONE_STATUSES])
        for task in tasks:
            task.is_enabled = task.id in enabled


def recompute_flow_status(db: Session, flow: TaskFlowV2, *, caller_id: int, now: datetime) -> bool:
    """Align the flow's status with its tasks'; True if it changed."""
    db.flush()
    statuses = [row[0] for row in db.query(TaskV2.status).filter(TaskV2.flow_id == flow.id).all()]
    derived = derive_flow_status(statuses)
    if derived is None or derived == flow.status:
        return False
    flow.status = derived
    flow.status_last_updated_at = now
    flow.status_last_updated_by = caller_id
    return True


def _touch(row: Any, caller_id: int, now: datetime) -> None:
    row.last_updated_at = now
    row.last_updated_by = caller_id


# ---------------------------------------------------------
# Blueprint propagation (called by flow_blueprint_service, no commit)
# ---------------------------------------------------------


def _instance_map(db: Session, flow_ids: list[int]) -> dict[int, dict[int, int]]:
    """``flow_id -> {blueprint_task_id: task_id}``."""
    result: dict[int, dict[int, int]] = {fid: {} for fid in flow_ids}
    if not flow_ids:
        return result
    rows = db.query(TaskV2.flow_id, TaskV2.blueprint_task_id, TaskV2.id).filter(TaskV2.flow_id.in_(flow_ids)).all()
    for flow_id, blueprint_task_id, task_id in rows:
        if blueprint_task_id is not None:
            result[flow_id][blueprint_task_id] = task_id
    return result


def _apply_flow_edges(
    db: Session, flow_task_ids: list[int], add: set[Edge], remove: set[Edge]
) -> None:
    current = set(task_edges(db, flow_task_ids))
    add = add - current
    remove = remove & current
    _require_acyclic((current - remove) | add, "this flow's tasks")
    _remove_task_edges(db, remove)
    _add_task_edges(db, add)


def touch_flows_of_blueprint(db: Session, blueprint_id: int, *, caller_id: int, now: datetime) -> None:
    flows = flows_of_blueprint(db, blueprint_id)
    for flow in flows:
        _touch(flow, caller_id, now)
    mark_flows(db, [f.id for f in flows], "blueprint_change_applied")


def propagate_task_fields(
    db: Session, blueprint_task_id: int, values: dict[str, Any], *, caller_id: int, now: datetime
) -> None:
    values = {k: v for k, v in values.items() if k in INSTANCE_FIELDS}
    if not values:
        return
    flow_ids: set[int] = set()
    for task in db.query(TaskV2).filter(TaskV2.blueprint_task_id == blueprint_task_id).all():
        for field, value in values.items():
            setattr(task, field, value)
        _touch(task, caller_id, now)
        if task.flow_id is not None:
            flow_ids.add(task.flow_id)
    for flow in db.query(TaskFlowV2).filter(TaskFlowV2.id.in_(flow_ids)).all() if flow_ids else []:
        _touch(flow, caller_id, now)
    mark_flows(db, sorted(flow_ids), "blueprint_change_applied")


def propagate_edge_changes(
    db: Session, blueprint_id: int, add: set[Edge], remove: set[Edge], *, caller_id: int, now: datetime
) -> None:
    """Mirror blueprint edge changes onto every flow of the blueprint."""
    if not add and not remove:
        return
    flows = flows_of_blueprint(db, blueprint_id)
    instances = _instance_map(db, [f.id for f in flows])
    for flow in flows:
        mapping = instances[flow.id]

        def mapped(edges: set[Edge]) -> set[Edge]:
            return {(mapping[t], mapping[p]) for t, p in edges if t in mapping and p in mapping}

        _apply_flow_edges(db, list(mapping.values()), mapped(add), mapped(remove))
        _touch(flow, caller_id, now)
    refresh_enabled(db, [f.id for f in flows])
    mark_flows(db, [f.id for f in flows], "blueprint_change_applied")


def propagate_new_blueprint_task(
    db: Session,
    blueprint_task: BlueprintTaskV2,
    add: set[Edge],
    remove: set[Edge],
    *,
    caller_id: int,
    now: datetime,
    notifier: FlowNotifier | None = None,
) -> None:
    """Instantiate a new blueprint task (Pending, assigned to the flow's
    assignees) in every flow of its blueprint, with its edges mirrored. Its
    dependents are disabled; their statuses stay as they are."""
    flows = flows_of_blueprint(db, blueprint_task.flow_blueprint_id)
    assignees = flow_assignees(db, [f.id for f in flows])
    for flow in flows:
        task = _instantiate_task(
            db,
            flow,
            blueprint_task,
            status=STATUS_PENDING,
            assignee_ids=assignees[flow.id],
            caller_id=caller_id,
            now=now,
        )
        if notifier is not None:
            # The flow owner hears of it through the blueprint notification.
            notifier.tasks_created(flow, [task], notify_owner=False)
    db.flush()
    propagate_edge_changes(db, blueprint_task.flow_blueprint_id, add, remove, caller_id=caller_id, now=now)
    refresh_enabled(db, [f.id for f in flows])
    for flow in flows:
        _touch(flow, caller_id, now)
        recompute_flow_status(db, flow, caller_id=caller_id, now=now)
    mark_flows(db, [f.id for f in flows], "blueprint_change_applied")


def propagate_blueprint_task_removal(
    db: Session, blueprint_task_id: int, *, caller_id: int, now: datetime, notifier: FlowNotifier | None = None
) -> None:
    """Delete a blueprint task's instances, bridging their prerequisites to
    their dependents so no dependency is lost (pairs already linked through
    another path are skipped), then re-enable the tasks whose remaining
    prerequisites are all done."""
    for task in db.query(TaskV2).filter(TaskV2.blueprint_task_id == blueprint_task_id).all():
        flow = db.get(TaskFlowV2, task.flow_id) if task.flow_id is not None else None
        if flow is not None and notifier is not None:
            notifier.tasks_deleted(flow, [task])
        if flow is not None:
            sibling_ids = [row[0] for row in db.query(TaskV2.id).filter(TaskV2.flow_id == flow.id).all()]
            edges = set(task_edges(db, sibling_ids))
            bridged = bridge_edges_on_removal(edges, task.id)
            _require_acyclic(
                {(t, p) for t, p in edges if task.id not in (t, p)} | bridged, f"the tasks of flow {flow.id}"
            )
            _add_task_edges(db, bridged)
            db.flush()
        _delete_task_rows(db, [task.id])
        if flow is not None:
            refresh_enabled(db, [flow.id])
            _touch(flow, caller_id, now)
            recompute_flow_status(db, flow, caller_id=caller_id, now=now)
            mark_flows(db, [flow.id], "blueprint_change_applied")


# ---------------------------------------------------------
# Serialization
# ---------------------------------------------------------


def _can_manage_flow(flow: TaskFlowV2, caller_id: int | None, is_admin: bool, can_edit_component: ComponentEditCheck) -> bool:
    if is_admin or (caller_id is not None and flow.owner_id == caller_id):
        return True
    return can_edit_component(flow.component_id)


def serialize_flows(
    db: Session,
    flows: list[TaskFlowV2],
    caller_id: int | None,
    *,
    can_manage: Callable[[TaskFlowV2], bool],
) -> list[dict[str, Any]]:
    # Imported here: flow_category_service builds on this module.
    from app.services.flow_category_service import blueprint_categories, task_categories

    flow_ids = [f.id for f in flows]
    assignees = flow_assignees(db, flow_ids)
    tasks = flow_tasks(db, flow_ids)
    all_task_ids = [t.id for ts in tasks.values() for t in ts]
    t_assignees = task_assignees(db, all_task_ids)
    edges = task_edges(db, all_task_ids)
    blueprint_ids = {f.flow_blueprint_id for f in flows}
    # A flow and its tasks show their blueprint's and blueprint tasks' categories.
    flow_cats = blueprint_categories(db, blueprint_ids)
    task_cats = task_categories(db, {t.blueprint_task_id for ts in tasks.values() for t in ts if t.blueprint_task_id})
    blueprint_rows = (
        {
            row.id: row
            for row in db.query(FlowBlueprintV2.id, FlowBlueprintV2.title, FlowBlueprintV2.version)
            .filter(FlowBlueprintV2.id.in_(blueprint_ids))
            .all()
        }
        if blueprint_ids
        else {}
    )
    users = users_by_id(
        db,
        [
            *(uid for f in flows for uid in (f.owner_id, f.last_updated_by, f.status_last_updated_by)),
            *(uid for ids in assignees.values() for uid in ids),
            *(uid for ts in tasks.values() for t in ts for uid in (t.owner_id, t.last_updated_by, t.status_last_updated_by)),
            *(uid for ids in t_assignees.values() for uid in ids),
        ],
    )
    result = []
    for flow in flows:
        manage = can_manage(flow)
        serialized_tasks = []
        for task in tasks[flow.id]:
            prerequisite_ids = prerequisites_of(edges, task.id)
            is_assignee = caller_id in t_assignees[task.id]
            # Permission only: `is_enabled` / `is_on_hold` are returned separately.
            can_edit_status = manage or (is_assignee and bool(task.editable_by_assignee))
            serialized_tasks.append(
                {
                    "id": task.id,
                    "flow_id": task.flow_id,
                    "blueprint_task_id": task.blueprint_task_id,
                    "title": task.title,
                    "description": task.description,
                    "categories": task_cats.get(task.blueprint_task_id, []),
                    "status": task.status,
                    "is_on_hold": task.is_on_hold,
                    "owner": user_summary(users, task.owner_id),
                    "assignees": [user_summary(users, uid) for uid in t_assignees[task.id]],
                    "prerequisite_task_ids": prerequisite_ids,
                    "is_enabled": bool(task.is_enabled),
                    "created_at": task.created_at,
                    "last_updated_at": task.last_updated_at,
                    "last_updated_by": user_summary(users, task.last_updated_by),
                    "status_last_updated_at": task.status_last_updated_at,
                    "status_last_updated_by": user_summary(users, task.status_last_updated_by),
                    "editable_by_assignee": task.editable_by_assignee,
                    "editable_via_webhook": task.editable_via_webhook,
                    "is_assignee": is_assignee,
                    "can_edit_status": can_edit_status,
                    "can_skip": can_edit_status,
                }
            )
        result.append(
            {
                "id": flow.id,
                "flow_blueprint_id": flow.flow_blueprint_id,
                "flow_blueprint_title": getattr(blueprint_rows.get(flow.flow_blueprint_id), "title", None),
                "flow_blueprint_version": getattr(blueprint_rows.get(flow.flow_blueprint_id), "version", None),
                "categories": flow_cats.get(flow.flow_blueprint_id, []),
                "component_id": flow.component_id,
                "status": flow.status,
                "mode": flow.mode,
                "is_on_hold": flow.is_on_hold,
                "owner": user_summary(users, flow.owner_id),
                "assignees": [user_summary(users, uid) for uid in assignees[flow.id]],
                "created_at": flow.created_at,
                "last_updated_at": flow.last_updated_at,
                "last_updated_by": user_summary(users, flow.last_updated_by),
                "status_last_updated_at": flow.status_last_updated_at,
                "status_last_updated_by": user_summary(users, flow.status_last_updated_by),
                "is_owner": caller_id is not None and flow.owner_id == caller_id,
                "is_assignee": caller_id in assignees[flow.id],
                "can_manage": manage,
                "tasks": serialized_tasks,
            }
        )
    return result


def _serialize_managed(
    db: Session, flows: list[TaskFlowV2], caller_id: int, is_admin: bool, can_edit_component: ComponentEditCheck
) -> list[dict[str, Any]]:
    for flow in flows:
        db.refresh(flow)
    return serialize_flows(
        db,
        flows,
        caller_id,
        can_manage=lambda f: _can_manage_flow(f, caller_id, is_admin, can_edit_component),
    )


# ---------------------------------------------------------
# Read
# ---------------------------------------------------------


def _visible_flows_query(
    db: Session, component_id: int, *, caller_id: int, access: ViewerAccess, anonymous: bool
) -> tuple[Any, bool, int | None]:
    """``(query, can view every flow, subject)``. Access follows ``access``
    (the selected View As pairs, plus direct shares unless anonymous): edit
    on the component (Admins on All Scopes included) shows every flow.
    Otherwise only the flows the caller owns or is assigned to, none under
    anonymous View As."""
    verdict = _require_component_view(db, access, component_id)
    is_editor = bool(verdict.edit)
    subject_id = None if anonymous else caller_id
    query = db.query(TaskFlowV2).filter(TaskFlowV2.component_id == component_id)
    if not is_editor:
        if subject_id is None:
            query = query.filter(false())
        else:
            assigned = db.query(FlowAssigneeV2.flow_id).filter(FlowAssigneeV2.assignee_id == subject_id)
            query = query.filter(or_(TaskFlowV2.owner_id == subject_id, TaskFlowV2.id.in_(assigned)))
    return query, is_editor, subject_id


def _serialize_visible(
    db: Session, flows: list[TaskFlowV2], is_editor: bool, subject_id: int | None
) -> list[dict[str, Any]]:
    """``subject_id`` is None under anonymous View As: nothing is editable then."""
    return serialize_flows(
        db,
        flows,
        subject_id,
        can_manage=lambda f: subject_id is not None and (is_editor or f.owner_id == subject_id),
    )


def list_flows(
    db: Session, component_id: int, *, caller_id: int, access: ViewerAccess, anonymous: bool = False
) -> dict[str, Any]:
    """Flows of one Task Flow component, each with all its tasks."""
    query, is_editor, subject_id = _visible_flows_query(
        db, component_id, caller_id=caller_id, access=access, anonymous=anonymous
    )
    flows = query.order_by(TaskFlowV2.created_at.desc(), TaskFlowV2.id.desc()).all()
    return {
        "component_id": component_id,
        "can_view_all_flows": is_editor,
        "flows": _serialize_visible(db, flows, is_editor, subject_id),
    }


def list_flow_tasks(
    db: Session, flow_id: int, *, caller_id: int, access: ViewerAccess, anonymous: bool = False
) -> dict[str, Any]:
    """A flow's tasks, under the same visibility as ``list_flows``."""
    flow = _get_flow(db, flow_id)
    query, is_editor, subject_id = _visible_flows_query(
        db, flow.component_id, caller_id=caller_id, access=access, anonymous=anonymous
    )
    if query.filter(TaskFlowV2.id == flow.id).first() is None:
        raise TaskFlowError(
            403,
            "Only the flow owner, its assignees, an editor of this Task Flow or an Admin on All Scopes "
            "can see its tasks",
            "FORBIDDEN",
        )
    serialized = _serialize_visible(db, [flow], is_editor, subject_id)[0]
    return {"flow_id": flow.id, "flow_status": flow.status, "tasks": serialized["tasks"]}

# ---------------------------------------------------------
# Create
# ---------------------------------------------------------


def create_flows(
    db: Session,
    *,
    caller_id: int,
    access: ViewerAccess,
    component_id: int,
    flow_blueprint_id: int,
    mode: str | None,
    is_on_hold: bool,
    assignee_ids: list[int],
    task_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Instantiate a blueprint in a Task Flow component (caller = owner).

    * Task items name the blueprint task they configure (one per blueprint
      task at most; omitted ones get status Pending and no task-level
      assignees). Each item's assignees join the flow's; a flow assignee
      found in no task item is added to every task.
    * The flow's status follows its tasks (``Pending`` without any).
    * ``1-per-person`` creates one flow per assignee, every task assigned to them.
    """
    _require_component_view(db, access, component_id)
    blueprint = get_blueprint(db, flow_blueprint_id)
    mode = validate_mode(mode or MODE_ONE_PERSON)

    blueprint_tasks = blueprint_tasks_of(db, blueprint.id)
    by_id = {t.id: t for t in blueprint_tasks}
    statuses: dict[int, str] = {}
    item_assignees: dict[int, list[int]] = {}
    for item in task_items:
        blueprint_task_id = item["blueprint_task_id"]
        if blueprint_task_id not in by_id:
            raise TaskFlowError(
                422,
                f"Blueprint task {blueprint_task_id} doesn't belong to flow blueprint {blueprint.id}",
                "BLUEPRINT_TASK_MISMATCH",
            )
        if blueprint_task_id in statuses:
            raise TaskFlowError(422, f"Blueprint task {blueprint_task_id} is listed twice", "DUPLICATE_TASK_ITEM")
        statuses[blueprint_task_id] = validate_task_status(item.get("status") or STATUS_PENDING)
        item_assignees[blueprint_task_id] = dedupe(item.get("assignee_ids") or [])
    for blueprint_task in blueprint_tasks:
        statuses.setdefault(blueprint_task.id, STATUS_PENDING)
        item_assignees.setdefault(blueprint_task.id, [])

    flow_level = dedupe(assignee_ids or [])
    task_level = dedupe(uid for ids in item_assignees.values() for uid in ids)
    all_assignees = dedupe([*flow_level, *task_level])
    _validate_assignee_count(mode, all_assignees)
    _require_users_exist(db, all_assignees)
    _require_assignee_view(db, component_id, all_assignees)
    _require_not_already_assigned(db, blueprint.id, all_assignees)
    floating = [uid for uid in flow_level if uid not in task_level]
    for blueprint_task_id in item_assignees:
        item_assignees[blueprint_task_id] = dedupe([*item_assignees[blueprint_task_id], *floating])

    edges = blueprint_edges(db, by_id)
    _require_acyclic(edges, "this blueprint's tasks")
    enabled = enabled_nodes(by_id, edges, [bid for bid, s in statuses.items() if s in DONE_STATUSES])
    not_ready = [bid for bid, s in statuses.items() if s != STATUS_PENDING and bid not in enabled]
    if not_ready:
        raise TaskFlowError(
            422,
            f"Blueprint task(s) {', '.join(map(str, not_ready))} can only be Pending until all their "
            "prerequisites are Completed or Skipped",
            "PREREQUISITES_INCOMPLETE",
        )
    derived = derive_flow_status(statuses.values()) or STATUS_PENDING

    if mode == MODE_ONE_PER_PERSON:
        groups = [([uid], {bid: [uid] for bid in by_id}) for uid in all_assignees]
    else:
        groups = [(all_assignees, item_assignees)]

    now = utc_now()
    flows: list[TaskFlowV2] = []
    try:
        for group_flow_assignees, group_task_assignees in groups:
            flows.append(
                _instantiate_flow(
                    db,
                    blueprint_tasks=blueprint_tasks,
                    edges=edges,
                    component_id=component_id,
                    blueprint_id=blueprint.id,
                    owner_id=caller_id,
                    caller_id=caller_id,
                    mode=mode,
                    status=derived,
                    is_on_hold=bool(is_on_hold),
                    flow_assignee_ids=group_flow_assignees,
                    task_statuses=statuses,
                    task_assignee_ids=group_task_assignees,
                    now=now,
                )
            )
        notifier = FlowNotifier(db, caller_id)
        tasks_by_flow = flow_tasks(db, [f.id for f in flows])
        for flow in flows:
            notifier.tasks_created(flow, tasks_by_flow[flow.id])
        mark_flows(db, [f.id for f in flows], "created")
        db.commit()
    except Exception:
        db.rollback()
        raise
    is_admin = bool(access.full_access)
    return _serialize_managed(db, flows, caller_id, is_admin, lambda _cid: True)


# ---------------------------------------------------------
# Update / delete a flow
# ---------------------------------------------------------


def update_flow(
    db: Session,
    flow_id: int,
    *,
    caller_id: int,
    is_admin: bool,
    can_edit_component: ComponentEditCheck,
    changes: dict[str, Any],
) -> list[dict[str, Any]]:
    """Update ``mode``, ``assignees`` (replaces the list) or ``is_on_hold``;
    the status only follows the tasks. Returns the flow, then any 1-per-person flows created for new
    assignees."""
    flow = _get_flow(db, flow_id)
    if not _can_manage_flow(flow, caller_id, is_admin, can_edit_component):
        raise TaskFlowError(
            403,
            "Only the flow owner, an editor of this Task Flow or an Admin on All Scopes can update this flow",
            "FORBIDDEN",
        )
    changes = {k: v for k, v in changes.items() if k in ("mode", "assignees", "is_on_hold")}
    if not changes:
        raise TaskFlowError(400, "No updatable fields were provided", "NO_CHANGES")

    new_mode = flow.mode
    if "mode" in changes:
        new_mode = validate_mode(changes["mode"])

    current_assignees = flow_assignees(db, [flow.id])[flow.id]
    if new_mode == MODE_ONE_PERSON and flow.mode != MODE_ONE_PERSON and len(current_assignees) != 1:
        raise TaskFlowError(
            422,
            f"A {flow.mode} flow can only become 1-person while it has a single assignee",
            "INVALID_MODE_TRANSITION",
        )
    wanted = current_assignees
    if "assignees" in changes:
        if changes["assignees"] is None:
            raise TaskFlowError(422, "assignees cannot be null", "INVALID_VALUE")
        wanted = dedupe(changes["assignees"])
    replica_users: list[int] = []
    if new_mode == MODE_ONE_PER_PERSON:
        # The flow stays with its earliest kept assignee; everyone else gets a
        # new 1-per-person flow.
        kept = [uid for uid in current_assignees if uid in wanted]
        if current_assignees and not kept:
            raise TaskFlowError(
                422,
                "A 1-per-person flow keeps its own assignee; delete the flow to unassign them",
                "INVALID_ASSIGNEES",
            )
        replica_users = [*kept[1:], *(uid for uid in wanted if uid not in current_assignees)]
        wanted = kept[:1]
    # group -> 1-per-person: every task goes to the flow's remaining assignee.
    reassign_all = flow.mode == MODE_GROUP and new_mode == MODE_ONE_PER_PERSON
    _validate_assignee_count(new_mode, wanted)
    added = [uid for uid in wanted if uid not in current_assignees]
    removed = [uid for uid in current_assignees if uid not in wanted]
    _validate_new_assignees(db, flow, dedupe([*added, *replica_users]), exclude_flow_ids=[flow.id])

    new_hold = flow.is_on_hold
    if "is_on_hold" in changes:
        if changes["is_on_hold"] is None:
            raise TaskFlowError(422, "is_on_hold cannot be null", "INVALID_VALUE")
        new_hold = bool(changes["is_on_hold"])

    tasks = flow_tasks(db, [flow.id])[flow.id]
    now = utc_now()
    new_flows: list[TaskFlowV2] = []
    notifier = FlowNotifier(db, caller_id)
    try:
        changed = False
        # The first change made names the knowledge-update event.
        triggers: list[str] = []
        if new_mode != flow.mode:
            flow.mode = new_mode
            notifier.mode_changed(flow)
            changed = True
            triggers.append("mode_changed")
        if added or removed or reassign_all:
            assignees_by_task = task_assignees(db, [t.id for t in tasks])
            for task in tasks:
                current = assignees_by_task[task.id]
                if reassign_all:
                    task_wanted = list(wanted)
                elif new_mode == MODE_ONE_PERSON:
                    # Swap the single assignee wherever the old one was.
                    task_wanted = [added[0] if uid in removed else uid for uid in current]
                else:
                    task_wanted = [*(uid for uid in current if uid not in removed), *added]
                task_wanted = dedupe(task_wanted)
                if _set_task_assignees(db, task, current, task_wanted):
                    _touch(task, caller_id, now)
                    notifier.task_assignees_changed(
                        task,
                        flow,
                        [uid for uid in task_wanted if uid not in current],
                        [uid for uid in current if uid not in task_wanted],
                    )
            _set_flow_assignees(db, flow.id, current_assignees, wanted)
            changed = True
            triggers.append("assignees_changed")
        if new_hold != flow.is_on_hold:
            flow.is_on_hold = new_hold
            for task in tasks:
                task.is_on_hold = new_hold
                _touch(task, caller_id, now)
            notifier.flow_hold_changed(flow, tasks)
            changed = True
            triggers.append("hold_changed")
        if changed:
            _touch(flow, caller_id, now)
        if recompute_flow_status(db, flow, caller_id=caller_id, now=now) or changed:
            mark_flows(db, [flow.id], (triggers or ["task_status_changed"])[0])

        if replica_users:
            blueprint_tasks = blueprint_tasks_of(db, flow.flow_blueprint_id)
            edges = blueprint_edges(db, [t.id for t in blueprint_tasks])
            for uid in replica_users:
                new_flows.append(
                    _instantiate_flow(
                        db,
                        blueprint_tasks=blueprint_tasks,
                        edges=edges,
                        component_id=flow.component_id,
                        blueprint_id=flow.flow_blueprint_id,
                        owner_id=flow.owner_id,
                        caller_id=caller_id,
                        mode=MODE_ONE_PER_PERSON,
                        status=STATUS_PENDING,
                        is_on_hold=new_hold,
                        flow_assignee_ids=[uid],
                        task_statuses={},
                        task_assignee_ids={t.id: [uid] for t in blueprint_tasks},
                        now=now,
                    )
                )
            tasks_by_flow = flow_tasks(db, [f.id for f in new_flows])
            for new_flow in new_flows:
                notifier.tasks_created(new_flow, tasks_by_flow[new_flow.id])
            mark_flows(db, [f.id for f in new_flows], "created")
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _serialize_managed(db, [flow, *new_flows], caller_id, is_admin, can_edit_component)


def _notify_flows_deleted(db: Session, flows: list[TaskFlowV2], caller_id: int) -> None:
    notifier = FlowNotifier(db, caller_id)
    tasks_by_flow = flow_tasks(db, [f.id for f in flows])
    for flow in flows:
        notifier.flow_deleted(flow, tasks_by_flow[flow.id])
        mark_flow_deleted(db, flow)


def delete_flow(
    db: Session, flow_id: int, *, caller_id: int, is_admin: bool, can_edit_component: ComponentEditCheck
) -> int:
    """Delete a flow and its tasks; its blueprint is untouched."""
    flow = _get_flow(db, flow_id)
    if not _can_manage_flow(flow, caller_id, is_admin, can_edit_component):
        raise TaskFlowError(
            403,
            "Only the flow owner, an editor of this Task Flow or an Admin on All Scopes can delete this flow",
            "FORBIDDEN",
        )
    try:
        _notify_flows_deleted(db, [flow], caller_id)
        delete_flow_rows(db, [flow.id])
        db.commit()
    except Exception:
        db.rollback()
        raise
    return flow_id


def delete_component_flows(
    db: Session, component_id: int, flow_ids: list[int], *, caller_id: int, access: ViewerAccess
) -> list[int]:
    """Delete a set of a component's flows with their tasks, all or none;
    blueprints are untouched. Allowed with edit on the component (Admins on
    All Scopes included), following ``access``; otherwise only when the
    caller owns every flow."""
    verdict = _require_component_view(db, access, component_id)
    unique_ids = dedupe(flow_ids)
    flows = db.query(TaskFlowV2).filter(TaskFlowV2.id.in_(unique_ids)).all() if unique_ids else []
    found = {f.id for f in flows if f.component_id == component_id}
    missing = [fid for fid in unique_ids if fid not in found]
    if missing:
        raise TaskFlowError(
            404, f"Flow(s) {', '.join(map(str, missing))} not found in this Task Flow component", "FLOW_NOT_FOUND"
        )
    if not verdict.edit:
        not_owned = [f.id for f in flows if f.owner_id != caller_id]
        if not_owned:
            raise TaskFlowError(
                403,
                "Only an editor of this Task Flow, an Admin on All Scopes or the owner of every flow can delete "
                f"them (not owned: {', '.join(map(str, not_owned))})",
                "FORBIDDEN",
            )
    try:
        _notify_flows_deleted(db, flows, caller_id)
        delete_flow_rows(db, unique_ids)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return unique_ids


# ---------------------------------------------------------
# Update a flow task
# ---------------------------------------------------------


def update_flow_task(
    db: Session,
    task_id: int,
    *,
    caller_id: int,
    is_admin: bool,
    can_edit_component: ComponentEditCheck,
    changes: dict[str, Any],
) -> dict[str, Any]:
    """Change a flow task's ``assignees`` (replaces the list) or ``status``;
    the flow's status follows. Returns the task and its flow."""
    task = db.get(TaskV2, task_id)
    if task is None or task.flow_id is None:
        raise TaskFlowError(404, "Flow task not found", "TASK_NOT_FOUND")
    flow = _get_flow(db, task.flow_id)
    if not changes:
        raise TaskFlowError(400, "No updatable fields were provided", "NO_CHANGES")

    manage = _can_manage_flow(flow, caller_id, is_admin, can_edit_component)
    current_assignees = task_assignees(db, [task.id])[task.id]

    new_status = task.status
    if "status" in changes:
        new_status = validate_task_status(changes["status"])
        if new_status != task.status:
            if not manage and not (caller_id in current_assignees and task.editable_by_assignee):
                raise TaskFlowError(
                    403,
                    "Only the flow owner, an editor of this Task Flow, an Admin on All Scopes or an assignee "
                    "(when allowed) can change this task's status",
                    "FORBIDDEN",
                )
            if task.is_on_hold or flow.is_on_hold:
                raise TaskFlowError(409, "This task is on hold", "TASK_ON_HOLD")
            if not task.is_enabled:
                raise TaskFlowError(
                    409,
                    "This task is disabled until all its prerequisites are Completed or Skipped",
                    "TASK_DISABLED",
                )

    wanted = current_assignees
    new_flow_assignees: list[int] = []
    current_flow_assignees = flow_assignees(db, [flow.id])[flow.id]
    if "assignees" in changes:
        if not manage:
            raise TaskFlowError(
                403,
                "Only the flow owner, an editor of this Task Flow or an Admin on All Scopes can change "
                "this task's assignees",
                "FORBIDDEN",
            )
        wanted = dedupe(changes["assignees"] or [])
        if flow.mode != MODE_GROUP and (
            len(wanted) > 1 or any(uid not in current_flow_assignees for uid in wanted)
        ):
            raise TaskFlowError(
                422,
                f"A task of a {flow.mode} flow can only be assigned to the flow's assignee",
                "INVALID_ASSIGNEES",
            )
        added = [uid for uid in wanted if uid not in current_assignees]
        _require_users_exist(db, added)
        _require_assignee_view(db, flow.component_id, added)
        new_flow_assignees = [uid for uid in wanted if uid not in current_flow_assignees]
        _require_not_already_assigned(db, flow.flow_blueprint_id, new_flow_assignees, exclude_flow_ids=[flow.id])

    now = utc_now()
    notifier = FlowNotifier(db, caller_id)
    try:
        notifier.snapshot_enabled([flow.id])
        triggers: list[str] = []
        if _set_task_assignees(db, task, current_assignees, wanted):
            _touch(task, caller_id, now)
            notifier.task_assignees_changed(
                task,
                flow,
                [uid for uid in wanted if uid not in current_assignees],
                [uid for uid in current_assignees if uid not in wanted],
            )
            triggers.append("task_assignees_changed")
        if new_flow_assignees:
            _set_flow_assignees(
                db, flow.id, current_flow_assignees, [*current_flow_assignees, *new_flow_assignees]
            )
            _touch(flow, caller_id, now)
            triggers.append("task_assignees_changed")
        if new_status != task.status:
            previous_status = task.status
            task.status = new_status
            task.status_last_updated_at = now
            task.status_last_updated_by = caller_id
            refresh_enabled(db, [flow.id])
            notifier.task_status_changed(task, flow, wanted, previous_status)
            notifier.enablement_changed()
            # A status change names the event even when assignees changed too.
            triggers.insert(0, "task_status_changed")
        if recompute_flow_status(db, flow, caller_id=caller_id, now=now) or triggers:
            mark_flows(db, [flow.id], (triggers or ["task_status_changed"])[0])
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(task)
    serialized = _serialize_managed(db, [flow], caller_id, is_admin, can_edit_component)[0]
    return {"task": next(t for t in serialized["tasks"] if t["id"] == task.id), "flow": serialized}


# ---------------------------------------------------------
# Component-deletion guard
# ---------------------------------------------------------


def assert_no_linked_flows(db: Session, component_ids: Iterable[int]) -> None:
    """Raise ``TaskFlowHasFlowsError`` if any of ``component_ids`` still has flows."""
    ids = {cid for cid in component_ids if cid is not None}
    if not ids:
        return
    rows = db.query(TaskFlowV2.component_id).filter(TaskFlowV2.component_id.in_(ids)).distinct().all()
    if rows:
        raise TaskFlowHasFlowsError(sorted(row[0] for row in rows))
