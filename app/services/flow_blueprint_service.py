"""Flow blueprints (``flow_blueprints``) and their blueprint tasks
(``blueprint_tasks``, edges in ``blueprint_task_prerequisites``).

Blueprints aren't tied to a component: every signed-in user can list them
and create new ones. Only a blueprint's owner may update or delete it. Its
tasks may be added, updated or deleted by the blueprint's owner or an Admin
on All Scopes.

Changes reach the flows instantiated from the blueprint
(``task_flow_service`` propagation helpers): field edits are copied onto the
task instances, new blueprint tasks are instantiated in every flow, deleted
ones remove their instances, and edge changes are mirrored. Deleting a
blueprint deletes its flows.

Categories: a blueprint and its tasks get any number of categories
(``flow_category_service``); a task only holds its blueprint's categories,
and revoking one from the blueprint revokes it from its tasks.

Prerequisite edges never form a cycle. Inserting a task between existing
prerequisites and dependents replaces their direct edges with the path
through it; deleting a task links its prerequisites directly to its
dependents.

Notifications: ``task_flow_notification_service``.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.db_v2.models.category import FlowCategoryV2, TaskCategoryV2
from app.db_v2.models.task import TaskV2
from app.db_v2.models.task_flow import BlueprintTaskPrerequisiteV2, BlueprintTaskV2, FlowBlueprintV2
from app.services.flow_category_service import (
    blueprint_categories,
    categories_changed,
    delete_blueprint_links,
    delete_task_links,
    require_categories,
    task_categories,
)
from app.services.task_flow_graph import (
    Edge,
    bridge_edges_on_removal,
    dependents_of,
    edges_made_transitive,
    find_cycle,
    prerequisites_of,
)
from app.services.task_flow_service import (
    TaskFlowError,
    blueprint_edges,
    blueprint_tasks_of,
    dedupe,
    delete_flow_rows,
    flow_tasks,
    flows_of_blueprint,
    get_blueprint,
    propagate_blueprint_task_removal,
    propagate_edge_changes,
    propagate_new_blueprint_task,
    propagate_task_fields,
    touch_flows_of_blueprint,
    user_summary,
    users_by_id,
    utc_now,
)
from app.services.task_flow_notification_service import (
    NOTIFICATION_TYPE_FLOW_BLUEPRINT_DELETED,
    NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_ADDED,
    NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_REMOVED,
    NOTIFICATION_TYPE_FLOW_BLUEPRINT_UPDATED,
    FlowNotifier,
)
from app.services.task_notification_service import NOTIFICATION_CADENCES

BLUEPRINT_FIELDS = ("title", "description")
BLUEPRINT_TASK_FIELDS = (
    "title",
    "description",
    "editable_by_assignee",
    "editable_via_webhook",
    "notification_cadence",
    "notify_on_create_and_delete",
)
BOOLEAN_FIELDS = ("editable_by_assignee", "editable_via_webhook", "notify_on_create_and_delete")
# The blueprint task fields whose change sends the "updated the task"
# notification; the notification settings themselves send none.
DETAIL_FIELDS = ("title", "description", "editable_by_assignee", "editable_via_webhook")


# ---------------------------------------------------------
# Validation
# ---------------------------------------------------------


def _validate_title(title: str | None) -> str:
    cleaned = (title or "").strip()
    if not cleaned:
        raise TaskFlowError(422, "title is required", "TITLE_REQUIRED")
    return cleaned


def _clean_task_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Validate the blueprint task fields present in ``fields``."""
    values: dict[str, Any] = {}
    if "title" in fields:
        values["title"] = _validate_title(fields["title"])
    if "description" in fields:
        values["description"] = fields["description"]
    if "notification_cadence" in fields:
        cadence = fields["notification_cadence"]
        if cadence not in NOTIFICATION_CADENCES:
            raise TaskFlowError(
                422,
                f"Invalid notification_cadence {cadence!r}. Supported values: {', '.join(NOTIFICATION_CADENCES)}",
                "INVALID_NOTIFICATION_CADENCE",
            )
        values["notification_cadence"] = cadence
    for flag in BOOLEAN_FIELDS:
        if flag in fields:
            if fields[flag] is None:
                raise TaskFlowError(422, f"{flag} cannot be null", "INVALID_VALUE")
            values[flag] = bool(fields[flag])
    return values


def _edge_ends(edges: set[Edge]) -> set[int]:
    return {node for edge in edges for node in edge}


def _notify_edited(notifier: FlowNotifier, blueprint: FlowBlueprintV2, blueprint_task_ids: set[int]) -> None:
    """An edge change counts as an edit of both its tasks."""
    for blueprint_task_id in sorted(blueprint_task_ids):
        notifier.blueprint_task_edited(blueprint, blueprint_task_id)


def _require_acyclic(edges: set[Edge]) -> None:
    cycle = find_cycle(edges)
    if cycle:
        raise TaskFlowError(
            422,
            f"This change would create a prerequisite cycle: {' -> '.join(map(str, cycle))}",
            "PREREQUISITE_CYCLE",
        )


def _require_in_blueprint(ids: list[int], blueprint_task_ids: set[int], blueprint_id: int, self_id: int | None) -> None:
    if self_id is not None and self_id in ids:
        raise TaskFlowError(422, "A task can't be its own prerequisite", "PREREQUISITE_CYCLE")
    foreign = [i for i in ids if i not in blueprint_task_ids]
    if foreign:
        raise TaskFlowError(
            422,
            f"Blueprint task(s) {', '.join(map(str, foreign))} don't belong to flow blueprint {blueprint_id}",
            "BLUEPRINT_TASK_MISMATCH",
        )


def _get_blueprint_task(db: Session, task_id: int) -> BlueprintTaskV2:
    task = db.get(BlueprintTaskV2, task_id)
    if task is None:
        raise TaskFlowError(404, "Blueprint task not found", "BLUEPRINT_TASK_NOT_FOUND")
    return task


def _require_blueprint_manager(blueprint: FlowBlueprintV2, caller_id: int, is_admin: bool, action: str) -> None:
    if not is_admin and caller_id != blueprint.owner_id:
        raise TaskFlowError(
            403, f"Only the blueprint's owner or an Admin on All Scopes can {action}", "FORBIDDEN"
        )


# ---------------------------------------------------------
# Edges
# ---------------------------------------------------------


def _add_edges(db: Session, edges: set[Edge]) -> None:
    for task_id, prerequisite_id in edges:
        db.add(BlueprintTaskPrerequisiteV2(task_id=task_id, prerequisite_task_id=prerequisite_id))


def _remove_edges(db: Session, edges: set[Edge]) -> None:
    for task_id, prerequisite_id in edges:
        db.query(BlueprintTaskPrerequisiteV2).filter(
            BlueprintTaskPrerequisiteV2.task_id == task_id,
            BlueprintTaskPrerequisiteV2.prerequisite_task_id == prerequisite_id,
        ).delete(synchronize_session=False)


# ---------------------------------------------------------
# Serialization
# ---------------------------------------------------------


def _serialize_blueprint(
    blueprint: FlowBlueprintV2, users: dict[int, dict[str, Any]], categories: dict[int, list[dict[str, Any]]]
) -> dict[str, Any]:
    return {
        "id": blueprint.id,
        "title": blueprint.title,
        "description": blueprint.description,
        "categories": categories.get(blueprint.id, []),
        "owner": user_summary(users, blueprint.owner_id),
        "created_at": blueprint.created_at,
        "last_updated_at": blueprint.last_updated_at,
        "last_updated_by": user_summary(users, blueprint.last_updated_by),
    }


def _serialize_tasks(db: Session, tasks: list[BlueprintTaskV2]) -> list[dict[str, Any]]:
    edges = blueprint_edges(db, [t.id for t in tasks])
    users = users_by_id(db, [uid for t in tasks for uid in (t.owner_id, t.last_updated_by)])
    categories = task_categories(db, [t.id for t in tasks])
    return [
        {
            "id": task.id,
            "flow_blueprint_id": task.flow_blueprint_id,
            "title": task.title,
            "description": task.description,
            "categories": categories.get(task.id, []),
            "owner": user_summary(users, task.owner_id),
            "created_at": task.created_at,
            "last_updated_at": task.last_updated_at,
            "last_updated_by": user_summary(users, task.last_updated_by),
            "editable_by_assignee": task.editable_by_assignee,
            "editable_via_webhook": task.editable_via_webhook,
            "notification_cadence": task.notification_cadence,
            "notify_on_create_and_delete": task.notify_on_create_and_delete,
            "prerequisite_task_ids": prerequisites_of(edges, task.id),
            "dependent_task_ids": dependents_of(edges, task.id),
        }
        for task in tasks
    ]


def _blueprint_payload(db: Session, blueprint: FlowBlueprintV2) -> dict[str, Any]:
    db.refresh(blueprint)
    users = users_by_id(db, [blueprint.owner_id, blueprint.last_updated_by])
    return {
        "blueprint": _serialize_blueprint(blueprint, users, blueprint_categories(db, [blueprint.id])),
        "tasks": _serialize_tasks(db, blueprint_tasks_of(db, blueprint.id)),
    }


# ---------------------------------------------------------
# Flow blueprints
# ---------------------------------------------------------


def list_blueprints(db: Session) -> list[dict[str, Any]]:
    blueprints = db.query(FlowBlueprintV2).order_by(FlowBlueprintV2.title, FlowBlueprintV2.id).all()
    users = users_by_id(db, [uid for b in blueprints for uid in (b.owner_id, b.last_updated_by)])
    categories = blueprint_categories(db, [b.id for b in blueprints])
    return [_serialize_blueprint(b, users, categories) for b in blueprints]


def create_blueprint(
    db: Session,
    *,
    caller_id: int,
    title: str,
    description: str | None,
    category_ids: list[int] | None = None,
    tasks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Create a blueprint (caller = owner) with its tasks and categories.
    Task items are linked through their request-local ``key`` /
    ``prerequisite_keys``; their categories must be among the blueprint's.
    Each returned task carries its ``key``."""
    title = _validate_title(title)
    keys = [item["key"] for item in tasks]
    if len(set(keys)) != len(keys):
        raise TaskFlowError(422, "Task keys must be unique", "DUPLICATE_TASK_KEY")
    index = {key: -(i + 1) for i, key in enumerate(keys)}
    key_edges: set[Edge] = set()
    for item in tasks:
        for prerequisite_key in item.get("prerequisite_keys") or []:
            if prerequisite_key not in index:
                raise TaskFlowError(422, f"Unknown prerequisite key {prerequisite_key!r}", "UNKNOWN_TASK_KEY")
            if prerequisite_key == item["key"]:
                raise TaskFlowError(422, "A task can't be its own prerequisite", "PREREQUISITE_CYCLE")
            key_edges.add((index[item["key"]], index[prerequisite_key]))
    _require_acyclic(key_edges)
    task_values = [_clean_task_fields(item) for item in tasks]
    blueprint_category_ids = require_categories(db, category_ids or [])
    task_category_ids = [dedupe(item.get("category_ids") or []) for item in tasks]
    for ids_of_task in task_category_ids:
        _require_on_blueprint(ids_of_task, set(blueprint_category_ids))

    now = utc_now()
    try:
        blueprint = FlowBlueprintV2(
            title=title,
            description=description,
            owner_id=caller_id,
            created_at=now,
            last_updated_at=now,
            last_updated_by=caller_id,
        )
        db.add(blueprint)
        db.flush()
        for category_id in blueprint_category_ids:
            db.add(FlowCategoryV2(flow_id=blueprint.id, category_id=category_id))
        ids: dict[int, int] = {}
        for item, values, ids_of_task in zip(tasks, task_values, task_category_ids):
            task = BlueprintTaskV2(
                **values,
                flow_blueprint_id=blueprint.id,
                owner_id=caller_id,
                created_at=now,
                last_updated_at=now,
                last_updated_by=caller_id,
            )
            db.add(task)
            db.flush()
            ids[index[item["key"]]] = task.id
            for category_id in ids_of_task:
                db.add(TaskCategoryV2(task_id=task.id, category_id=category_id))
        _add_edges(db, {(ids[t], ids[p]) for t, p in key_edges})
        db.commit()
    except Exception:
        db.rollback()
        raise
    payload = _blueprint_payload(db, blueprint)
    keys_by_id = {ids[index[key]]: key for key in keys}
    for task in payload["tasks"]:
        task["key"] = keys_by_id[task["id"]]
    return payload


def update_blueprint(
    db: Session, blueprint_id: int, *, caller_id: int, is_admin: bool, changes: dict[str, Any]
) -> dict[str, Any]:
    """Owner or Admin on All Scopes. Bumps the blueprint's and its flows' last
    update. ``category_ids`` replaces the categories; removed ones leave its
    tasks too (edits of those tasks)."""
    blueprint = get_blueprint(db, blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "update it")
    category_ids = (
        require_categories(db, changes.get("category_ids") or []) if "category_ids" in changes else None
    )
    changes = {k: v for k, v in changes.items() if k in BLUEPRINT_FIELDS}
    if not changes and category_ids is None:
        raise TaskFlowError(400, "No updatable fields were provided", "NO_CHANGES")
    if "title" in changes:
        changes["title"] = _validate_title(changes["title"])

    now = utc_now()
    try:
        changed = False
        for field, value in changes.items():
            if getattr(blueprint, field) != value:
                setattr(blueprint, field, value)
                changed = True
        affected_task_ids: list[int] = []
        if category_ids is not None:
            categories_differ, affected_task_ids = _set_blueprint_categories(db, blueprint.id, category_ids)
            changed = changed or categories_differ
        if changed:
            blueprint.last_updated_at = now
            blueprint.last_updated_by = caller_id
            touch_flows_of_blueprint(db, blueprint.id, caller_id=caller_id, now=now)
            notifier = FlowNotifier(db, caller_id)
            notifier.blueprint_event(
                blueprint,
                NOTIFICATION_TYPE_FLOW_BLUEPRINT_UPDATED,
                f"{notifier.actor_name} updated the flow blueprint {blueprint.title}",
            )
        if affected_task_ids:
            categories_changed(db, blueprint_ids=[], task_ids=affected_task_ids, caller_id=caller_id, now=now)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _blueprint_payload(db, blueprint)


def delete_blueprint(db: Session, blueprint_id: int, *, caller_id: int, is_admin: bool) -> None:
    """Owner or Admin on All Scopes. Deletes its tasks, its flows and their tasks."""
    blueprint = get_blueprint(db, blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "delete it")
    task_ids = [t.id for t in blueprint_tasks_of(db, blueprint.id)]
    try:
        notifier = FlowNotifier(db, caller_id)
        notifier.blueprint_event(
            blueprint,
            NOTIFICATION_TYPE_FLOW_BLUEPRINT_DELETED,
            f"{notifier.actor_name} deleted the flow blueprint {blueprint.title}",
        )
        flows = flows_of_blueprint(db, blueprint.id)
        tasks_by_flow = flow_tasks(db, [f.id for f in flows])
        for flow in flows:
            # The flow owners hear of it through the blueprint notification.
            notifier.tasks_deleted(flow, tasks_by_flow[flow.id], notify_owner=False)
        instance_ids = (
            [row[0] for row in db.query(TaskV2.id).filter(TaskV2.blueprint_task_id.in_(task_ids)).all()]
            if task_ids
            else []
        )
        delete_flow_rows(db, [f.id for f in flows_of_blueprint(db, blueprint.id)], instance_ids)
        delete_blueprint_links(db, blueprint.id, task_ids)
        if task_ids:
            db.query(BlueprintTaskPrerequisiteV2).filter(
                or_(
                    BlueprintTaskPrerequisiteV2.task_id.in_(task_ids),
                    BlueprintTaskPrerequisiteV2.prerequisite_task_id.in_(task_ids),
                )
            ).delete(synchronize_session=False)
            db.query(BlueprintTaskV2).filter(BlueprintTaskV2.id.in_(task_ids)).delete(synchronize_session=False)
        db.delete(blueprint)
        db.commit()
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------
# Blueprint tasks
# ---------------------------------------------------------


def list_blueprint_tasks(db: Session, blueprint_id: int) -> dict[str, Any]:
    blueprint = get_blueprint(db, blueprint_id)
    return {"flow_blueprint_id": blueprint.id, "tasks": _serialize_tasks(db, blueprint_tasks_of(db, blueprint.id))}


def create_blueprint_task(
    db: Session,
    *,
    caller_id: int,
    is_admin: bool,
    flow_blueprint_id: int,
    fields: dict[str, Any],
    prerequisite_task_ids: list[int],
    dependent_task_ids: list[int],
    category_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Add a task to a blueprint (blueprint owner or Admin on All Scopes),
    with categories among the blueprint's,
    linked after ``prerequisite_task_ids`` and before ``dependent_task_ids``.
    Direct edges from those dependents to those prerequisites are dropped:
    the path through the new task keeps them. Instantiated in every existing
    flow."""
    blueprint = get_blueprint(db, flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "add tasks to it")
    values = _clean_task_fields({**fields, "title": fields.get("title")})
    new_category_ids = require_categories(db, category_ids or [])
    _require_on_blueprint(new_category_ids, _blueprint_category_ids(db, blueprint.id))
    task_ids = {t.id for t in blueprint_tasks_of(db, blueprint.id)}
    prerequisites, dependents = dedupe(prerequisite_task_ids), dedupe(dependent_task_ids)
    _require_in_blueprint([*prerequisites, *dependents], task_ids, blueprint.id, None)

    edges = set(blueprint_edges(db, task_ids))
    made_transitive = edges_made_transitive(prerequisites, dependents) & edges
    placeholder = 0  # identity ids start at 1
    _require_acyclic(
        (edges - made_transitive)
        | {(placeholder, p) for p in prerequisites}
        | {(s, placeholder) for s in dependents}
    )

    now = utc_now()
    notifier = FlowNotifier(db, caller_id)
    try:
        notifier.snapshot_enabled(f.id for f in flows_of_blueprint(db, blueprint.id))
        task = BlueprintTaskV2(
            **values,
            flow_blueprint_id=blueprint.id,
            owner_id=caller_id,
            created_at=now,
            last_updated_at=now,
            last_updated_by=caller_id,
        )
        db.add(task)
        db.flush()
        for category_id in new_category_ids:
            db.add(TaskCategoryV2(task_id=task.id, category_id=category_id))
        added = {(task.id, p) for p in prerequisites} | {(s, task.id) for s in dependents}
        _remove_edges(db, made_transitive)
        _add_edges(db, added)
        blueprint.last_updated_at = now
        blueprint.last_updated_by = caller_id
        db.flush()
        notifier.blueprint_event(
            blueprint,
            NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_ADDED,
            f"{notifier.actor_name} added the task {task.title} to the flow blueprint {blueprint.title}",
        )
        propagate_new_blueprint_task(
            db, task, added, made_transitive, caller_id=caller_id, now=now, notifier=notifier
        )
        _notify_edited(notifier, blueprint, _edge_ends(added | made_transitive) - {task.id})
        notifier.enablement_changed()
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(task)
    return _serialize_tasks(db, [task])[0]


def update_blueprint_task(
    db: Session, task_id: int, *, caller_id: int, is_admin: bool, changes: dict[str, Any]
) -> dict[str, Any]:
    """Partial update (blueprint owner or Admin on All Scopes). ``category_ids``
    (among the blueprint's), ``prerequisite_task_ids`` / ``dependent_task_ids``
    replace the task's lists: removed edges are just
    dropped; for added ones, direct edges they make transitive are dropped.
    Field and edge changes are applied to every instance."""
    task = _get_blueprint_task(db, task_id)
    blueprint = get_blueprint(db, task.flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "update its tasks")
    values = _clean_task_fields({k: v for k, v in changes.items() if k in BLUEPRINT_TASK_FIELDS})
    edges_requested = "prerequisite_task_ids" in changes or "dependent_task_ids" in changes
    category_ids = None
    if "category_ids" in changes:
        category_ids = require_categories(db, changes.get("category_ids") or [])
        _require_on_blueprint(category_ids, _blueprint_category_ids(db, blueprint.id))
    if not values and not edges_requested and category_ids is None:
        raise TaskFlowError(400, "No updatable fields were provided", "NO_CHANGES")

    task_ids = {t.id for t in blueprint_tasks_of(db, blueprint.id)}
    edges = set(blueprint_edges(db, task_ids))
    old_p, old_d = prerequisites_of(edges, task.id), dependents_of(edges, task.id)
    new_p = dedupe(changes.get("prerequisite_task_ids") or []) if "prerequisite_task_ids" in changes else old_p
    new_d = dedupe(changes.get("dependent_task_ids") or []) if "dependent_task_ids" in changes else old_d
    _require_in_blueprint([*new_p, *new_d], task_ids, blueprint.id, task.id)

    added_p = [p for p in new_p if p not in old_p]
    added_d = [s for s in new_d if s not in old_d]
    added = {(task.id, p) for p in added_p} | {(s, task.id) for s in added_d}
    removed = {(task.id, p) for p in old_p if p not in new_p} | {(s, task.id) for s in old_d if s not in new_d}
    made_transitive = (
        edges_made_transitive(new_p, new_d, new_prerequisite_ids=added_p, new_dependent_ids=added_d) & edges
    )
    removed |= made_transitive
    _require_acyclic((edges - removed) | added)

    now = utc_now()
    notifier = FlowNotifier(db, caller_id)
    try:
        notifier.snapshot_enabled(f.id for f in flows_of_blueprint(db, blueprint.id))
        changed = {f: v for f, v in values.items() if getattr(task, f) != v}
        for field, value in changed.items():
            setattr(task, field, value)
        categories_differ = category_ids is not None and _set_task_categories(db, task.id, category_ids)
        if changed or added or removed or categories_differ:
            task.last_updated_at = now
            task.last_updated_by = caller_id
            blueprint.last_updated_at = now
            blueprint.last_updated_by = caller_id
        _remove_edges(db, removed)
        _add_edges(db, added)
        db.flush()
        propagate_task_fields(db, task.id, changed, caller_id=caller_id, now=now)
        propagate_edge_changes(db, blueprint.id, added, removed, caller_id=caller_id, now=now)
        edited = _edge_ends(added | removed)
        if set(changed) & set(DETAIL_FIELDS) or categories_differ:
            edited.add(task.id)
        _notify_edited(notifier, blueprint, edited)
        notifier.enablement_changed()
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(task)
    return _serialize_tasks(db, [task])[0]


def delete_blueprint_task(db: Session, task_id: int, *, caller_id: int, is_admin: bool) -> None:
    """Delete a blueprint task (blueprint owner or Admin on All Scopes) and
    its instances. Its prerequisites become direct prerequisites of its
    dependents, in the blueprint and in every flow."""
    task = _get_blueprint_task(db, task_id)
    blueprint = get_blueprint(db, task.flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "delete its tasks")
    edges = set(blueprint_edges(db, [t.id for t in blueprint_tasks_of(db, blueprint.id)]))

    now = utc_now()
    notifier = FlowNotifier(db, caller_id)
    try:
        notifier.snapshot_enabled(f.id for f in flows_of_blueprint(db, blueprint.id))
        notifier.blueprint_event(
            blueprint,
            NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_REMOVED,
            f"{notifier.actor_name} removed the task {task.title} from the flow blueprint {blueprint.title}",
        )
        _add_edges(db, bridge_edges_on_removal(edges, task.id))
        db.query(BlueprintTaskPrerequisiteV2).filter(
            or_(
                BlueprintTaskPrerequisiteV2.task_id == task.id,
                BlueprintTaskPrerequisiteV2.prerequisite_task_id == task.id,
            )
        ).delete(synchronize_session=False)
        propagate_blueprint_task_removal(db, task.id, caller_id=caller_id, now=now, notifier=notifier)
        delete_task_links(db, [task.id])
        db.delete(task)
        blueprint.last_updated_at = now
        blueprint.last_updated_by = caller_id
        linked = {(t, p) for t, p in edges if task.id in (t, p)}
        _notify_edited(notifier, blueprint, _edge_ends(linked) - {task.id})
        notifier.enablement_changed()
        db.commit()
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------
# Categories
# ---------------------------------------------------------


def _blueprint_category_ids(db: Session, blueprint_id: int) -> set[int]:
    return {
        row[0] for row in db.query(FlowCategoryV2.category_id).filter(FlowCategoryV2.flow_id == blueprint_id).all()
    }


def _task_category_ids(db: Session, task_id: int) -> set[int]:
    return {row[0] for row in db.query(TaskCategoryV2.category_id).filter(TaskCategoryV2.task_id == task_id).all()}


def _require_on_blueprint(category_ids: list[int], blueprint_category_ids: set[int]) -> None:
    outside = [i for i in category_ids if i not in blueprint_category_ids]
    if outside:
        raise TaskFlowError(
            422,
            f"Category(ies) {', '.join(map(str, outside))} aren't assigned to the task's flow blueprint",
            "CATEGORY_NOT_ON_BLUEPRINT",
        )


def _set_blueprint_categories(db: Session, blueprint_id: int, category_ids: list[int]) -> tuple[bool, list[int]]:
    """Replace the blueprint's categories; removed ones leave its tasks too.
    Returns (changed, ids of the tasks that lost a category)."""
    current = _blueprint_category_ids(db, blueprint_id)
    added = [i for i in category_ids if i not in current]
    removed = current - set(category_ids)
    for category_id in added:
        db.add(FlowCategoryV2(flow_id=blueprint_id, category_id=category_id))
    task_ids: list[int] = []
    if removed:
        task_ids = dedupe(
            row[0]
            for row in db.query(TaskCategoryV2.task_id)
            .join(BlueprintTaskV2, BlueprintTaskV2.id == TaskCategoryV2.task_id)
            .filter(BlueprintTaskV2.flow_blueprint_id == blueprint_id, TaskCategoryV2.category_id.in_(removed))
            .all()
        )
        if task_ids:
            db.query(TaskCategoryV2).filter(
                TaskCategoryV2.task_id.in_(task_ids), TaskCategoryV2.category_id.in_(removed)
            ).delete(synchronize_session=False)
        db.query(FlowCategoryV2).filter(
            FlowCategoryV2.flow_id == blueprint_id, FlowCategoryV2.category_id.in_(removed)
        ).delete(synchronize_session=False)
    return bool(added or removed), task_ids


def _set_task_categories(db: Session, task_id: int, category_ids: list[int]) -> bool:
    """Replace the blueprint task's categories; returns whether they changed."""
    current = _task_category_ids(db, task_id)
    added = [i for i in category_ids if i not in current]
    removed = current - set(category_ids)
    for category_id in added:
        db.add(TaskCategoryV2(task_id=task_id, category_id=category_id))
    if removed:
        db.query(TaskCategoryV2).filter(
            TaskCategoryV2.task_id == task_id, TaskCategoryV2.category_id.in_(removed)
        ).delete(synchronize_session=False)
    return bool(added or removed)


def _blueprint_categories_payload(db: Session, blueprint: FlowBlueprintV2) -> dict[str, Any]:
    return {"flow_blueprint_id": blueprint.id, "categories": blueprint_categories(db, [blueprint.id]).get(blueprint.id, [])}


def _task_categories_payload(db: Session, task: BlueprintTaskV2) -> dict[str, Any]:
    return {
        "task_id": task.id,
        "flow_blueprint_id": task.flow_blueprint_id,
        "categories": task_categories(db, [task.id]).get(task.id, []),
    }


def assign_blueprint_categories(
    db: Session, blueprint_id: int, category_ids: list[int], *, caller_id: int, is_admin: bool
) -> dict[str, Any]:
    """Blueprint owner or Admin on All Scopes. Already assigned ones are ignored."""
    blueprint = get_blueprint(db, blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "assign categories to it")
    ids = require_categories(db, category_ids)
    new_ids = [i for i in ids if i not in _blueprint_category_ids(db, blueprint.id)]
    try:
        for category_id in new_ids:
            db.add(FlowCategoryV2(flow_id=blueprint.id, category_id=category_id))
        if new_ids:
            categories_changed(db, blueprint_ids=[blueprint.id], task_ids=[], caller_id=caller_id, now=utc_now())
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _blueprint_categories_payload(db, blueprint)


def revoke_blueprint_category(
    db: Session, blueprint_id: int, category_id: int, *, caller_id: int, is_admin: bool
) -> dict[str, Any]:
    """Blueprint owner or Admin on All Scopes. Also revoked from the blueprint's tasks."""
    blueprint = get_blueprint(db, blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "revoke its categories")
    if category_id not in _blueprint_category_ids(db, blueprint.id):
        raise TaskFlowError(404, "The category isn't assigned to this flow blueprint", "CATEGORY_NOT_ASSIGNED")
    try:
        task_ids = [
            row[0]
            for row in db.query(TaskCategoryV2.task_id)
            .join(BlueprintTaskV2, BlueprintTaskV2.id == TaskCategoryV2.task_id)
            .filter(BlueprintTaskV2.flow_blueprint_id == blueprint.id, TaskCategoryV2.category_id == category_id)
            .all()
        ]
        if task_ids:
            delete_task_links(db, task_ids, category_id)
        db.query(FlowCategoryV2).filter(
            FlowCategoryV2.flow_id == blueprint.id, FlowCategoryV2.category_id == category_id
        ).delete(synchronize_session=False)
        categories_changed(db, blueprint_ids=[blueprint.id], task_ids=task_ids, caller_id=caller_id, now=utc_now())
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _blueprint_categories_payload(db, blueprint)


def assign_task_categories(
    db: Session, task_id: int, category_ids: list[int], *, caller_id: int, is_admin: bool
) -> dict[str, Any]:
    """Blueprint owner or Admin on All Scopes. Each category must already be
    on the task's blueprint; already assigned ones are ignored."""
    task = _get_blueprint_task(db, task_id)
    blueprint = get_blueprint(db, task.flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "assign categories to its tasks")
    ids = require_categories(db, category_ids)
    _require_on_blueprint(ids, _blueprint_category_ids(db, blueprint.id))
    new_ids = [i for i in ids if i not in _task_category_ids(db, task.id)]
    try:
        for category_id in new_ids:
            db.add(TaskCategoryV2(task_id=task.id, category_id=category_id))
        if new_ids:
            categories_changed(db, blueprint_ids=[], task_ids=[task.id], caller_id=caller_id, now=utc_now())
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _task_categories_payload(db, task)


def revoke_task_category(
    db: Session, task_id: int, category_id: int, *, caller_id: int, is_admin: bool
) -> dict[str, Any]:
    """Blueprint owner or Admin on All Scopes."""
    task = _get_blueprint_task(db, task_id)
    blueprint = get_blueprint(db, task.flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "revoke its tasks' categories")
    if category_id not in _task_category_ids(db, task.id):
        raise TaskFlowError(404, "The category isn't assigned to this blueprint task", "CATEGORY_NOT_ASSIGNED")
    try:
        delete_task_links(db, [task.id], category_id)
        categories_changed(db, blueprint_ids=[], task_ids=[task.id], caller_id=caller_id, now=utc_now())
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _task_categories_payload(db, task)
