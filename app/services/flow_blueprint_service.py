"""Flow blueprints (``flow_blueprints``) and their blueprint tasks
(``blueprint_tasks``, edges in ``blueprint_task_prerequisites``).

Blueprints aren't tied to a component: every signed-in user can list them
and create new ones. Only a blueprint's owner may update or delete it. Its
tasks may be added, updated or deleted by the blueprint's owner or an Admin
on All Scopes.

Every edit says whether it applies to the existing flows
(``apply_to_existing_flows``). If so, or if the blueprint has no flows, the
blueprint is edited in place and the change reaches its flows
(``task_flow_service`` propagation helpers): field edits are copied onto the
task instances, new blueprint tasks are instantiated in every flow, deleted
ones remove their instances, and edge changes are mirrored. Otherwise the
blueprint is copied as the next version of its family (tasks, edges and
categories) and the change is made on the copy; the flows keep the version
they were created from. An edit that changes nothing creates no version.

Deleting a blueprint deletes that version only, with its flows.

Titles are unique (case-insensitive) across blueprints and versions. A new
version is titled after the one it was copied from, with its version
number: ``Onboarding (v2)``.

Categories: a blueprint and its tasks get any number of categories
(``flow_category_service``); a task only holds its blueprint's categories,
and revoking one from the blueprint revokes it from its tasks.

Prerequisite edges never form a cycle. Inserting a task between existing
prerequisites and dependents replaces their direct edges with the path
through it; deleting a task links its prerequisites directly to its
dependents.

Notification settings live on the blueprint (one value per version): who
of its flows' owners are notified of what (``FLOW_OWNER_SETTINGS``), and
how the assignees of every task of its flows are (``ASSIGNEE_SETTINGS``).
Changing them follows the same versioning and notifies no one.

Notifications: ``task_flow_notification_service``.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.db_v2.models.category import FlowCategoryV2, TaskCategoryV2
from app.db_v2.models.task import TaskV2
from app.db_v2.models.task_flow import BlueprintTaskPrerequisiteV2, BlueprintTaskV2, FlowBlueprintV2
from app.services.flow_category_service import (
    blueprint_categories,
    categories_changed,
    category_names,
    delete_blueprint_links,
    delete_task_links,
    describe_categories,
    require_categories,
    task_categories,
)
from app.services.task_flow_graph import (
    Edge,
    bridge_edges_on_removal,
    dependents_of,
    find_cycle,
    indirect_path,
    prerequisites_of,
    redundant_edges,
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
from app.services.task_flow_knowledge_sync import mark_blueprint_deleted, mark_blueprints, mark_flow_deleted
from app.services.task_flow_notification_service import (
    NOTIFICATION_TYPE_FLOW_BLUEPRINT_DELETED,
    NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_ADDED,
    NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_REMOVED,
    FlowNotifier,
    describe_detail_changes,
)
from app.services.task_notification_service import NOTIFICATION_CADENCES

BLUEPRINT_FIELDS = ("title", "description")
# Whether the owners of a blueprint's flows are notified of each event.
FLOW_OWNER_SETTINGS = (
    "notify_flow_owners_on_bp_change",
    "notify_flow_owners_on_hold",
    "notify_flow_owners_on_task_status_change",
    "notify_flow_owners_on_task_enable",
    "notify_flow_owners_on_assignment",
    "notify_flow_owners_on_mode_change",
    "notify_flow_owners_on_flow_delete",
)
# How the assignees of every task of a blueprint's flows are notified.
ASSIGNEE_SETTINGS = ("assignee_notification_cadence", "notify_assignee_on_create_and_delete")
NOTIFICATION_SETTINGS = FLOW_OWNER_SETTINGS + ASSIGNEE_SETTINGS
BLUEPRINT_TASK_FIELDS = ("title", "description", "editable_by_assignee", "editable_via_webhook")
BOOLEAN_FIELDS = ("editable_by_assignee", "editable_via_webhook")
_VERSION_SUFFIX = re.compile(r"\s*\(v\d+\)$")


# ---------------------------------------------------------
# Validation
# ---------------------------------------------------------


def _validate_title(title: str | None) -> str:
    cleaned = (title or "").strip()
    if not cleaned:
        raise TaskFlowError(422, "title is required", "TITLE_REQUIRED")
    return cleaned


def _require_unique_title(db: Session, title: str, exclude_id: int | None = None) -> None:
    """Titles are unique, case-insensitive, across blueprints and versions."""
    query = db.query(FlowBlueprintV2.id).filter(func.lower(FlowBlueprintV2.title) == title.lower())
    if exclude_id is not None:
        query = query.filter(FlowBlueprintV2.id != exclude_id)
    if query.first():
        raise TaskFlowError(409, f"A flow blueprint titled {title!r} already exists", "BLUEPRINT_TITLE_EXISTS")


def _version_title(title: str, version: int) -> str:
    """``Onboarding`` / ``Onboarding (v2)`` -> ``Onboarding (v<version>)``."""
    return f"{_VERSION_SUFFIX.sub('', title)} (v{version})"


def _clean_settings(fields: dict[str, Any]) -> dict[str, Any]:
    """Validate the blueprint notification settings present in ``fields``."""
    values: dict[str, Any] = {}
    for setting in NOTIFICATION_SETTINGS:
        if setting in fields:
            if fields[setting] is None:
                raise TaskFlowError(422, f"{setting} cannot be null", "INVALID_VALUE")
            values[setting] = fields[setting] if setting == "assignee_notification_cadence" else bool(fields[setting])
    cadence = values.get("assignee_notification_cadence")
    if cadence is not None and cadence not in NOTIFICATION_CADENCES:
        raise TaskFlowError(
            422,
            f"Invalid assignee_notification_cadence {cadence!r}. Supported values: {', '.join(NOTIFICATION_CADENCES)}",
            "INVALID_NOTIFICATION_CADENCE",
        )
    return values


def _settings_payload(blueprint: FlowBlueprintV2) -> dict[str, dict[str, Any]]:
    """The notification settings, grouped by who they notify."""
    def value(setting: str) -> Any:
        current = getattr(blueprint, setting)
        if setting == "assignee_notification_cadence":
            return current or "always"
        return current is not False

    return {
        "flow_owners": {setting: value(setting) for setting in FLOW_OWNER_SETTINGS},
        "assignees": {setting: value(setting) for setting in ASSIGNEE_SETTINGS},
    }


def _clean_task_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Validate the blueprint task fields present in ``fields``."""
    values: dict[str, Any] = {}
    if "title" in fields:
        values["title"] = _validate_title(fields["title"])
    if "description" in fields:
        values["description"] = fields["description"]
    for flag in BOOLEAN_FIELDS:
        if flag in fields:
            if fields[flag] is None:
                raise TaskFlowError(422, f"{flag} cannot be null", "INVALID_VALUE")
            values[flag] = bool(fields[flag])
    return values


def _edge_ends(edges: set[Edge]) -> set[int]:
    return {node for edge in edges for node in edge}


def _edge_changes(db: Session, added: set[Edge], removed: set[Edge]) -> dict[int, list[str]]:
    """An edge change is an edit of both its tasks: task id -> phrases such as
    "added the prerequisite X" / "removed the dependent Y"."""
    ids = _edge_ends(added | removed)
    titles = (
        dict(db.query(BlueprintTaskV2.id, BlueprintTaskV2.title).filter(BlueprintTaskV2.id.in_(ids)).all())
        if ids
        else {}
    )
    changes: dict[int, list[str]] = {}
    for verb, edges in (("added", added), ("removed", removed)):
        for task_id, prerequisite_id in sorted(edges):
            changes.setdefault(task_id, []).append(f"{verb} the prerequisite {titles.get(prerequisite_id)}")
            changes.setdefault(prerequisite_id, []).append(f"{verb} the dependent {titles.get(task_id)}")
    return changes


def _notify_edited(notifier: FlowNotifier, blueprint: FlowBlueprintV2, changes: dict[int, list[str]]) -> None:
    for blueprint_task_id in sorted(changes):
        notifier.blueprint_task_edited(blueprint, blueprint_task_id, changes[blueprint_task_id])


def _require_acyclic(edges: set[Edge]) -> None:
    cycle = find_cycle(edges)
    if cycle:
        raise TaskFlowError(
            422,
            f"This change would create a prerequisite cycle: {' -> '.join(map(str, cycle))}",
            "PREREQUISITE_CYCLE",
        )


def _require_not_redundant(edges: set[Edge], requested: set[Edge], names: dict[int, str]) -> None:
    """A requested direct edge can't duplicate an indirect one: refused when
    its prerequisite is already reached through another task."""
    for task_id, prerequisite_id in sorted(requested):
        path = indirect_path(edges, task_id, prerequisite_id)
        if path:
            raise TaskFlowError(
                422,
                f"{names.get(task_id)} already depends on {names.get(prerequisite_id)} indirectly "
                f"({' -> '.join(str(names.get(n)) for n in path)}), so it can't also be a direct prerequisite",
                "REDUNDANT_PREREQUISITE",
            )


def _newly_redundant(before: set[Edge], after: set[Edge], keep: set[Edge]) -> set[Edge]:
    """Edges a change makes redundant (outside ``keep``): dropped, the longer
    path keeps the dependency."""
    return (redundant_edges(after) - redundant_edges(before)) - keep


def _task_titles(db: Session, task_ids: set[int]) -> dict[int, str]:
    if not task_ids:
        return {}
    return dict(db.query(BlueprintTaskV2.id, BlueprintTaskV2.title).filter(BlueprintTaskV2.id.in_(task_ids)).all())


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


def _remap(edges: set[Edge], ids: dict[int, int]) -> set[Edge]:
    return {(ids.get(t, t), ids.get(p, p)) for t, p in edges}


# ---------------------------------------------------------
# Versions
# ---------------------------------------------------------


def _family(root_id: int) -> Any:
    """Filter on the versions of a family (rows from before versions have no root)."""
    return or_(FlowBlueprintV2.root_blueprint_id == root_id, FlowBlueprintV2.id == root_id)


def _new_version(
    db: Session, source: FlowBlueprintV2, *, caller_id: int, now: datetime
) -> tuple[FlowBlueprintV2, dict[int, int]]:
    """Copy ``source`` (tasks, edges, categories) as the next version of its
    family; the caller owns the copy and its tasks. Returns the copy and
    old -> new task ids."""
    root_id = source.root_blueprint_id or source.id
    if source.root_blueprint_id is None:
        source.root_blueprint_id = source.id
    latest = db.query(func.max(FlowBlueprintV2.version)).filter(_family(root_id)).scalar() or 1
    title = _version_title(source.title, latest + 1)
    _require_unique_title(db, title)
    version = FlowBlueprintV2(
        title=title,
        description=source.description,
        owner_id=caller_id,
        created_at=now,
        last_updated_at=now,
        last_updated_by=caller_id,
        root_blueprint_id=root_id,
        based_on_blueprint_id=source.id,
        version=latest + 1,
        **{setting: getattr(source, setting) for setting in NOTIFICATION_SETTINGS},
    )
    db.add(version)
    db.flush()
    for category_id in sorted(_blueprint_category_ids(db, source.id)):
        db.add(FlowCategoryV2(flow_id=version.id, category_id=category_id))
    ids: dict[int, int] = {}
    for task in blueprint_tasks_of(db, source.id):
        copy = BlueprintTaskV2(
            **{field: getattr(task, field) for field in BLUEPRINT_TASK_FIELDS},
            flow_blueprint_id=version.id,
            owner_id=caller_id,
            created_at=now,
            last_updated_at=now,
            last_updated_by=caller_id,
        )
        db.add(copy)
        db.flush()
        ids[task.id] = copy.id
    if ids:
        for task_id, category_id in (
            db.query(TaskCategoryV2.task_id, TaskCategoryV2.category_id)
            .filter(TaskCategoryV2.task_id.in_(list(ids)))
            .order_by(TaskCategoryV2.id)
            .all()
        ):
            db.add(TaskCategoryV2(task_id=ids[task_id], category_id=category_id))
        _add_edges(db, _remap(set(blueprint_edges(db, list(ids))), ids))
    db.flush()
    return version, ids


def _version_to_edit(
    db: Session, blueprint: FlowBlueprintV2, apply_to_existing_flows: bool, *, caller_id: int, now: datetime
) -> tuple[FlowBlueprintV2, dict[int, int]]:
    """The blueprint itself, or a new version of it when it has flows that
    must keep it as is. Returns it and old -> new task ids (empty when the
    blueprint itself is edited)."""
    if apply_to_existing_flows or not flows_of_blueprint(db, blueprint.id):
        return blueprint, {}
    version, ids = _new_version(db, blueprint, caller_id=caller_id, now=now)
    FlowNotifier(db, caller_id).version_created(version, blueprint)
    # Marked first, so the new version's event is named after its creation.
    mark_blueprints(db, [version.id], "version_created", with_flows=False)
    return version, ids


def _detach_version(db: Session, blueprint: FlowBlueprintV2) -> None:
    """Before a version is deleted: the versions copied from it lose that
    link and, if it's its family's first version, the oldest remaining one
    becomes the family's root."""
    for other in db.query(FlowBlueprintV2).filter(FlowBlueprintV2.based_on_blueprint_id == blueprint.id).all():
        other.based_on_blueprint_id = None
    if (blueprint.root_blueprint_id or blueprint.id) == blueprint.id:
        rest = (
            db.query(FlowBlueprintV2)
            .filter(FlowBlueprintV2.root_blueprint_id == blueprint.id, FlowBlueprintV2.id != blueprint.id)
            .order_by(FlowBlueprintV2.version, FlowBlueprintV2.id)
            .all()
        )
        for other in rest:
            other.root_blueprint_id = rest[0].id
    db.flush()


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
        "root_blueprint_id": blueprint.root_blueprint_id or blueprint.id,
        "based_on_blueprint_id": blueprint.based_on_blueprint_id,
        "version": blueprint.version or 1,
        "notification_settings": _settings_payload(blueprint),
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
    blueprints = (
        db.query(FlowBlueprintV2)
        .order_by(
            FlowBlueprintV2.title,
            func.coalesce(FlowBlueprintV2.root_blueprint_id, FlowBlueprintV2.id),
            FlowBlueprintV2.version,
            FlowBlueprintV2.id,
        )
        .all()
    )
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
    settings: dict[str, Any] | None = None,
    tasks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Create a blueprint (caller = owner) with its tasks and categories.
    Task items are linked through their request-local ``key`` /
    ``prerequisite_keys``; their categories must be among the blueprint's.
    Each returned task carries its ``key``."""
    title = _validate_title(title)
    _require_unique_title(db, title)
    settings = _clean_settings(settings or {})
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
    _require_not_redundant(
        key_edges, key_edges, {index[item["key"]]: item.get("title") or item["key"] for item in tasks}
    )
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
            **settings,
        )
        db.add(blueprint)
        db.flush()
        blueprint.root_blueprint_id = blueprint.id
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
        mark_blueprints(db, [blueprint.id], "created", with_flows=False)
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
    db: Session,
    blueprint_id: int,
    *,
    caller_id: int,
    is_admin: bool,
    changes: dict[str, Any],
    apply_to_existing_flows: bool,
) -> dict[str, Any]:
    """Owner or Admin on All Scopes. Bumps the blueprint's and its flows' last
    update. ``category_ids`` replaces the categories; removed ones leave its
    tasks too (edits of those tasks). The notification settings follow the
    same versioning, without notifying."""
    blueprint = get_blueprint(db, blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "update it")
    category_ids = (
        require_categories(db, changes.get("category_ids") or []) if "category_ids" in changes else None
    )
    settings = _clean_settings(changes)
    changes = {k: v for k, v in changes.items() if k in BLUEPRINT_FIELDS}
    if not changes and category_ids is None and not settings:
        raise TaskFlowError(400, "No updatable fields were provided", "NO_CHANGES")
    if "title" in changes:
        changes["title"] = _validate_title(changes["title"])
    settings = {k: v for k, v in settings.items() if getattr(blueprint, k) != v}
    if (
        not describe_detail_changes({f: getattr(blueprint, f) for f in BLUEPRINT_FIELDS}, changes)
        and (category_ids is None or set(category_ids) == _blueprint_category_ids(db, blueprint.id))
        and not settings
    ):
        return {**_blueprint_payload(db, blueprint), "created_version": False}

    now = utc_now()
    try:
        source = blueprint
        old = {field: getattr(source, field) for field in BLUEPRINT_FIELDS}
        blueprint, _ = _version_to_edit(db, blueprint, apply_to_existing_flows, caller_id=caller_id, now=now)
        if "title" in changes:
            _require_unique_title(db, changes["title"], exclude_id=blueprint.id)
        for field, value in {**changes, **settings}.items():
            setattr(blueprint, field, value)
        if settings:
            # Not described: settings changes don't notify.
            blueprint.last_updated_at = now
            blueprint.last_updated_by = caller_id
        described = describe_detail_changes(old, changes)
        added, removed, removed_by_task = (
            _set_blueprint_categories(db, blueprint.id, category_ids) if category_ids is not None else ([], [], {})
        )
        names = category_names(db, [*added, *removed])
        described += describe_categories(names, added, removed)
        if described:
            blueprint.last_updated_at = now
            blueprint.last_updated_by = caller_id
            touch_flows_of_blueprint(db, blueprint.id, caller_id=caller_id, now=now)
            FlowNotifier(db, caller_id).blueprint_updated(blueprint, described)
        if removed_by_task:
            categories_changed(
                db,
                blueprint_changes={},
                task_changes={i: describe_categories(names, removed=c) for i, c in removed_by_task.items()},
                caller_id=caller_id,
                now=now,
            )
        if changes or added or removed:
            trigger = "updated" if changes else "categories_changed"
        else:
            trigger = "settings_changed"
        mark_blueprints(db, [blueprint.id], trigger)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {**_blueprint_payload(db, blueprint), "created_version": blueprint is not source}


def delete_blueprint(db: Session, blueprint_id: int, *, caller_id: int, is_admin: bool) -> None:
    """Owner or Admin on All Scopes. Deletes this version only: its tasks,
    its flows and their tasks."""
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
            notifier.flow_deleted(flow, tasks_by_flow[flow.id], notify_owner=False)
            mark_flow_deleted(db, flow, "blueprint_deleted")
        mark_blueprint_deleted(db, blueprint)
        # Versions copied from this one, or rooted at it, change their links.
        root_id = blueprint.root_blueprint_id or blueprint.id
        relatives = [
            row[0]
            for row in db.query(FlowBlueprintV2.id)
            .filter(
                or_(
                    FlowBlueprintV2.based_on_blueprint_id == blueprint.id,
                    FlowBlueprintV2.root_blueprint_id == root_id,
                ),
                FlowBlueprintV2.id != blueprint.id,
            )
            .all()
        ]
        mark_blueprints(db, relatives, "updated")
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
        _detach_version(db, blueprint)
        db.delete(blueprint)
        db.commit()
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------
# Blueprint tasks
# ---------------------------------------------------------


def count_flows(db: Session, blueprint_id: int) -> dict[str, Any]:
    """How many flows run this blueprint version, in every component: an
    edit without ``apply_to_existing_flows`` creates a version only if > 0."""
    blueprint = get_blueprint(db, blueprint_id)
    return {"flow_blueprint_id": blueprint.id, "flow_count": len(flows_of_blueprint(db, blueprint.id))}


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
    apply_to_existing_flows: bool,
) -> dict[str, Any]:
    """Add a task to a blueprint (blueprint owner or Admin on All Scopes),
    with categories among the blueprint's,
    linked after ``prerequisite_task_ids`` and before ``dependent_task_ids``.
    Refused if one of those links is already implied by another. Direct
    edges the new task makes redundant (e.g. from those dependents to those
    prerequisites) are dropped: the path through it keeps them. Instantiated
    in every existing flow. Returns ``{"task", "created_version"}``."""
    blueprint = get_blueprint(db, flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "add tasks to it")
    values = _clean_task_fields({**fields, "title": fields.get("title")})
    new_category_ids = require_categories(db, category_ids or [])
    _require_on_blueprint(new_category_ids, _blueprint_category_ids(db, blueprint.id))
    task_ids = {t.id for t in blueprint_tasks_of(db, blueprint.id)}
    prerequisites, dependents = dedupe(prerequisite_task_ids), dedupe(dependent_task_ids)
    _require_in_blueprint([*prerequisites, *dependents], task_ids, blueprint.id, None)

    edges = set(blueprint_edges(db, task_ids))
    placeholder = 0  # identity ids start at 1
    requested = {(placeholder, p) for p in prerequisites} | {(s, placeholder) for s in dependents}
    _require_acyclic(edges | requested)
    names = {**_task_titles(db, set(prerequisites) | set(dependents)), placeholder: values["title"]}
    _require_not_redundant(edges | requested, requested, names)
    made_transitive = _newly_redundant(edges, edges | requested, requested)

    now = utc_now()
    notifier = FlowNotifier(db, caller_id)
    try:
        source = blueprint
        blueprint, ids = _version_to_edit(db, blueprint, apply_to_existing_flows, caller_id=caller_id, now=now)
        prerequisites = [ids.get(i, i) for i in prerequisites]
        dependents = [ids.get(i, i) for i in dependents]
        made_transitive = _remap(made_transitive, ids)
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
            f"{notifier.actor_name} added the task {task.title} to the flow blueprint "
            f"{blueprint.title}",
        )
        propagate_new_blueprint_task(
            db, task, added, made_transitive, caller_id=caller_id, now=now, notifier=notifier
        )
        neighbours = _edge_changes(db, added, made_transitive)
        neighbours.pop(task.id, None)
        _notify_edited(notifier, blueprint, neighbours)
        notifier.enablement_changed()
        mark_blueprints(db, [blueprint.id], "task_added")
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(task)
    return {"task": _serialize_tasks(db, [task])[0], "created_version": blueprint is not source}


def update_blueprint_task(
    db: Session,
    task_id: int,
    *,
    caller_id: int,
    is_admin: bool,
    changes: dict[str, Any],
    apply_to_existing_flows: bool,
) -> dict[str, Any]:
    """Partial update (blueprint owner or Admin on All Scopes). ``category_ids``
    (among the blueprint's), ``prerequisite_task_ids`` / ``dependent_task_ids``
    replace the task's lists: removed edges are just dropped. Refused if one
    of its links is already implied by another; direct edges elsewhere that
    the change makes redundant are dropped.
    Field and edge changes are applied to every instance. Returns
    ``{"task", "created_version"}``."""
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
    after = (edges - removed) | added
    _require_acyclic(after)
    if edges_requested:
        own = {(task.id, p) for p in new_p} | {(s, task.id) for s in new_d}
        _require_not_redundant(after, own, _task_titles(db, {task.id, *new_p, *new_d}))
        removed |= _newly_redundant(edges, after, own)
    if (
        not added
        and not removed
        and all(getattr(task, f) == v for f, v in values.items())
        and (category_ids is None or set(category_ids) == _task_category_ids(db, task.id))
    ):
        return {"task": _serialize_tasks(db, [task])[0], "created_version": False}

    now = utc_now()
    notifier = FlowNotifier(db, caller_id)
    try:
        source = blueprint
        blueprint, ids = _version_to_edit(db, blueprint, apply_to_existing_flows, caller_id=caller_id, now=now)
        if ids:
            task = db.get(BlueprintTaskV2, ids[task.id])
            added, removed = _remap(added, ids), _remap(removed, ids)
        notifier.snapshot_enabled(f.id for f in flows_of_blueprint(db, blueprint.id))
        old = {field: getattr(task, field) for field in BLUEPRINT_TASK_FIELDS}
        changed = {f: v for f, v in values.items() if old[f] != v}
        for field, value in changed.items():
            setattr(task, field, value)
        added_categories, removed_categories = (
            _set_task_categories(db, task.id, category_ids) if category_ids is not None else ([], [])
        )
        if changed or added or removed or added_categories or removed_categories:
            task.last_updated_at = now
            task.last_updated_by = caller_id
            blueprint.last_updated_at = now
            blueprint.last_updated_by = caller_id
        _remove_edges(db, removed)
        _add_edges(db, added)
        db.flush()
        propagate_task_fields(db, task.id, changed, caller_id=caller_id, now=now)
        propagate_edge_changes(db, blueprint.id, added, removed, caller_id=caller_id, now=now)
        own = describe_detail_changes(old, changed)
        own += describe_categories(
            category_names(db, [*added_categories, *removed_categories]), added_categories, removed_categories
        )
        edited = _edge_changes(db, added, removed)
        if own:
            edited[task.id] = [*own, *edited.get(task.id, [])]
        _notify_edited(notifier, blueprint, edited)
        notifier.enablement_changed()
        mark_blueprints(db, [blueprint.id], "task_updated")
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(task)
    return {"task": _serialize_tasks(db, [task])[0], "created_version": blueprint is not source}


def delete_blueprint_task(
    db: Session, task_id: int, *, caller_id: int, is_admin: bool, apply_to_existing_flows: bool
) -> dict[str, Any]:
    """Delete a blueprint task (blueprint owner or Admin on All Scopes) and
    its instances. Its prerequisites become direct prerequisites of its
    dependents, in the blueprint and in every flow. Returns the deleted id,
    its blueprint and ``created_version``."""
    task = _get_blueprint_task(db, task_id)
    blueprint = get_blueprint(db, task.flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "delete its tasks")

    now = utc_now()
    notifier = FlowNotifier(db, caller_id)
    try:
        source = blueprint
        blueprint, ids = _version_to_edit(db, blueprint, apply_to_existing_flows, caller_id=caller_id, now=now)
        if ids:
            task = db.get(BlueprintTaskV2, ids[task.id])
        edges = set(blueprint_edges(db, [t.id for t in blueprint_tasks_of(db, blueprint.id)]))
        notifier.snapshot_enabled(f.id for f in flows_of_blueprint(db, blueprint.id))
        notifier.blueprint_event(
            blueprint,
            NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_REMOVED,
            f"{notifier.actor_name} removed the task {task.title} from the flow blueprint "
            f"{blueprint.title}",
        )
        linked = {(t, p) for t, p in edges if task.id in (t, p)}
        bridged = bridge_edges_on_removal(edges, task.id)
        _require_acyclic((edges - linked) | bridged)
        neighbours = _edge_changes(db, bridged, linked)
        neighbours.pop(task.id, None)
        _add_edges(db, bridged)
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
        _notify_edited(notifier, blueprint, neighbours)
        notifier.enablement_changed()
        deleted = {"deleted_id": task.id, "flow_blueprint_id": blueprint.id, "created_version": blueprint is not source}
        mark_blueprints(db, [blueprint.id], "task_removed")
        db.commit()
    except Exception:
        db.rollback()
        raise
    return deleted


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


def _set_blueprint_categories(
    db: Session, blueprint_id: int, category_ids: list[int]
) -> tuple[list[int], list[int], dict[int, list[int]]]:
    """Replace the blueprint's categories; removed ones leave its tasks too.
    Returns (added, removed, task id -> the categories it lost)."""
    current = _blueprint_category_ids(db, blueprint_id)
    added = [i for i in category_ids if i not in current]
    removed = sorted(current - set(category_ids))
    for category_id in added:
        db.add(FlowCategoryV2(flow_id=blueprint_id, category_id=category_id))
    removed_by_task: dict[int, list[int]] = {}
    if removed:
        for task_id, category_id in (
            db.query(TaskCategoryV2.task_id, TaskCategoryV2.category_id)
            .join(BlueprintTaskV2, BlueprintTaskV2.id == TaskCategoryV2.task_id)
            .filter(BlueprintTaskV2.flow_blueprint_id == blueprint_id, TaskCategoryV2.category_id.in_(removed))
            .all()
        ):
            removed_by_task.setdefault(task_id, []).append(category_id)
        if removed_by_task:
            db.query(TaskCategoryV2).filter(
                TaskCategoryV2.task_id.in_(list(removed_by_task)), TaskCategoryV2.category_id.in_(removed)
            ).delete(synchronize_session=False)
        db.query(FlowCategoryV2).filter(
            FlowCategoryV2.flow_id == blueprint_id, FlowCategoryV2.category_id.in_(removed)
        ).delete(synchronize_session=False)
    return added, removed, removed_by_task


def _set_task_categories(db: Session, task_id: int, category_ids: list[int]) -> tuple[list[int], list[int]]:
    """Replace the blueprint task's categories; returns (added, removed)."""
    current = _task_category_ids(db, task_id)
    added = [i for i in category_ids if i not in current]
    removed = sorted(current - set(category_ids))
    for category_id in added:
        db.add(TaskCategoryV2(task_id=task_id, category_id=category_id))
    if removed:
        db.query(TaskCategoryV2).filter(
            TaskCategoryV2.task_id == task_id, TaskCategoryV2.category_id.in_(removed)
        ).delete(synchronize_session=False)
    return added, removed


def _blueprint_categories_payload(db: Session, blueprint: FlowBlueprintV2, created_version: bool) -> dict[str, Any]:
    return {
        "flow_blueprint_id": blueprint.id,
        "categories": blueprint_categories(db, [blueprint.id]).get(blueprint.id, []),
        "created_version": created_version,
    }


def _task_categories_payload(db: Session, task: BlueprintTaskV2, created_version: bool) -> dict[str, Any]:
    return {
        "task_id": task.id,
        "flow_blueprint_id": task.flow_blueprint_id,
        "categories": task_categories(db, [task.id]).get(task.id, []),
        "created_version": created_version,
    }


def assign_blueprint_categories(
    db: Session,
    blueprint_id: int,
    category_ids: list[int],
    *,
    caller_id: int,
    is_admin: bool,
    apply_to_existing_flows: bool,
) -> dict[str, Any]:
    """Blueprint owner or Admin on All Scopes. Already assigned ones are ignored."""
    blueprint = get_blueprint(db, blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "assign categories to it")
    ids = require_categories(db, category_ids)
    new_ids = [i for i in ids if i not in _blueprint_category_ids(db, blueprint.id)]
    if not new_ids:
        return _blueprint_categories_payload(db, blueprint, False)
    now = utc_now()
    try:
        source = blueprint
        blueprint, _ = _version_to_edit(db, blueprint, apply_to_existing_flows, caller_id=caller_id, now=now)
        for category_id in new_ids:
            db.add(FlowCategoryV2(flow_id=blueprint.id, category_id=category_id))
        categories_changed(
            db,
            blueprint_changes={blueprint.id: describe_categories(category_names(db, new_ids), added=new_ids)},
            task_changes={},
            caller_id=caller_id,
            now=now,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _blueprint_categories_payload(db, blueprint, blueprint is not source)


def revoke_blueprint_category(
    db: Session,
    blueprint_id: int,
    category_id: int,
    *,
    caller_id: int,
    is_admin: bool,
    apply_to_existing_flows: bool,
) -> dict[str, Any]:
    """Blueprint owner or Admin on All Scopes. Also revoked from the blueprint's tasks."""
    blueprint = get_blueprint(db, blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "revoke its categories")
    if category_id not in _blueprint_category_ids(db, blueprint.id):
        raise TaskFlowError(404, "The category isn't assigned to this flow blueprint", "CATEGORY_NOT_ASSIGNED")
    now = utc_now()
    try:
        source = blueprint
        blueprint, _ = _version_to_edit(db, blueprint, apply_to_existing_flows, caller_id=caller_id, now=now)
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
        removed = describe_categories(category_names(db, [category_id]), removed=[category_id])
        categories_changed(
            db,
            blueprint_changes={blueprint.id: removed},
            task_changes={i: removed for i in task_ids},
            caller_id=caller_id,
            now=now,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _blueprint_categories_payload(db, blueprint, blueprint is not source)


def assign_task_categories(
    db: Session,
    task_id: int,
    category_ids: list[int],
    *,
    caller_id: int,
    is_admin: bool,
    apply_to_existing_flows: bool,
) -> dict[str, Any]:
    """Blueprint owner or Admin on All Scopes. Each category must already be
    on the task's blueprint; already assigned ones are ignored."""
    task = _get_blueprint_task(db, task_id)
    blueprint = get_blueprint(db, task.flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "assign categories to its tasks")
    ids = require_categories(db, category_ids)
    _require_on_blueprint(ids, _blueprint_category_ids(db, blueprint.id))
    new_ids = [i for i in ids if i not in _task_category_ids(db, task.id)]
    if not new_ids:
        return _task_categories_payload(db, task, False)
    now = utc_now()
    try:
        source = blueprint
        blueprint, task_ids = _version_to_edit(db, blueprint, apply_to_existing_flows, caller_id=caller_id, now=now)
        if task_ids:
            task = db.get(BlueprintTaskV2, task_ids[task.id])
        for category_id in new_ids:
            db.add(TaskCategoryV2(task_id=task.id, category_id=category_id))
        categories_changed(
            db,
            blueprint_changes={},
            task_changes={task.id: describe_categories(category_names(db, new_ids), added=new_ids)},
            caller_id=caller_id,
            now=now,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _task_categories_payload(db, task, blueprint is not source)


def revoke_task_category(
    db: Session,
    task_id: int,
    category_id: int,
    *,
    caller_id: int,
    is_admin: bool,
    apply_to_existing_flows: bool,
) -> dict[str, Any]:
    """Blueprint owner or Admin on All Scopes."""
    task = _get_blueprint_task(db, task_id)
    blueprint = get_blueprint(db, task.flow_blueprint_id)
    _require_blueprint_manager(blueprint, caller_id, is_admin, "revoke its tasks' categories")
    if category_id not in _task_category_ids(db, task.id):
        raise TaskFlowError(404, "The category isn't assigned to this blueprint task", "CATEGORY_NOT_ASSIGNED")
    now = utc_now()
    try:
        source = blueprint
        blueprint, task_ids = _version_to_edit(db, blueprint, apply_to_existing_flows, caller_id=caller_id, now=now)
        if task_ids:
            task = db.get(BlueprintTaskV2, task_ids[task.id])
        delete_task_links(db, [task.id], category_id)
        categories_changed(
            db,
            blueprint_changes={},
            task_changes={task.id: describe_categories(category_names(db, [category_id]), removed=[category_id])},
            caller_id=caller_id,
            now=now,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return _task_categories_payload(db, task, blueprint is not source)
