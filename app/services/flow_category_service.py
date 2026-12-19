"""Categories (``categories``) and their links to flow blueprints
(``flow_categories_relationship``) and blueprint tasks
(``task_categories_relationship``).

Every signed-in user can list categories and create new ones; names are
unique, case-insensitive. A category is deleted by its creator or an Admin
on All Scopes, after it is revoked from every blueprint and blueprint task.

A blueprint task only holds categories its blueprint holds. Assigning and
revoking (``flow_blueprint_service``) is up to the blueprint's owner or an
Admin on All Scopes.

Any category change, deletion included, is a detail edit of the blueprint or
blueprint task it touches: same last update and notifications as a title
or description change.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db_v2.models.category import CategoryV2, FlowCategoryV2, TaskCategoryV2
from app.db_v2.models.task_flow import BlueprintTaskV2, FlowBlueprintV2
from app.services.task_flow_knowledge_sync import mark_blueprints
from app.services.task_flow_notification_service import FlowNotifier, describe_list_change
from app.services.task_flow_service import (
    TaskFlowError,
    dedupe,
    touch_flows_of_blueprint,
    user_summary,
    users_by_id,
    utc_now,
)


# ---------------------------------------------------------
# Links
# ---------------------------------------------------------


def _summaries(db: Session, rows: list[tuple[int, int]]) -> dict[int, list[dict[str, Any]]]:
    """``(owner_id, category_id)`` rows -> ``owner_id -> [{id, name}]`` sorted by name."""
    names = (
        {c.id: c.name for c in db.query(CategoryV2).filter(CategoryV2.id.in_({c for _, c in rows})).all()}
        if rows
        else {}
    )
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for owner_id, category_id in rows:
        if category_id in names:
            result[owner_id].append({"id": category_id, "name": names[category_id]})
    for items in result.values():
        items.sort(key=lambda c: (c["name"].lower(), c["id"]))
    return result


def blueprint_categories(db: Session, blueprint_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    ids = set(blueprint_ids)
    if not ids:
        return {}
    rows = db.query(FlowCategoryV2.flow_id, FlowCategoryV2.category_id).filter(FlowCategoryV2.flow_id.in_(ids))
    return _summaries(db, [tuple(r) for r in rows.all()])


def task_categories(db: Session, blueprint_task_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    ids = set(blueprint_task_ids)
    if not ids:
        return {}
    rows = db.query(TaskCategoryV2.task_id, TaskCategoryV2.category_id).filter(TaskCategoryV2.task_id.in_(ids))
    return _summaries(db, [tuple(r) for r in rows.all()])


def require_categories(db: Session, category_ids: list[int]) -> list[int]:
    """Deduplicated ids; 404 if one doesn't exist."""
    ids = dedupe(category_ids)
    found = {row[0] for row in db.query(CategoryV2.id).filter(CategoryV2.id.in_(ids)).all()} if ids else set()
    missing = [i for i in ids if i not in found]
    if missing:
        raise TaskFlowError(404, f"Category(ies) {', '.join(map(str, missing))} not found", "CATEGORY_NOT_FOUND")
    return ids


def delete_blueprint_links(db: Session, blueprint_id: int, blueprint_task_ids: list[int]) -> None:
    """Before a blueprint is deleted."""
    if blueprint_task_ids:
        delete_task_links(db, blueprint_task_ids)
    db.query(FlowCategoryV2).filter(FlowCategoryV2.flow_id == blueprint_id).delete(synchronize_session=False)


def delete_task_links(db: Session, blueprint_task_ids: list[int], category_id: int | None = None) -> None:
    """Before blueprint tasks are deleted, or to revoke ``category_id`` from them."""
    query = db.query(TaskCategoryV2).filter(TaskCategoryV2.task_id.in_(blueprint_task_ids))
    if category_id is not None:
        query = query.filter(TaskCategoryV2.category_id == category_id)
    query.delete(synchronize_session=False)


def category_names(db: Session, category_ids: Iterable[int]) -> dict[int, str]:
    ids = set(category_ids)
    return dict(db.query(CategoryV2.id, CategoryV2.name).filter(CategoryV2.id.in_(ids)).all()) if ids else {}


def describe_categories(
    names: dict[int, str], added: Iterable[int] = (), removed: Iterable[int] = ()
) -> list[str]:
    """E.g. ``["added the category A", "removed the categories B, C"]``."""
    def named(ids: Iterable[int]) -> list[str]:
        return sorted((names[i] for i in ids if i in names), key=str.lower)

    return describe_list_change("category", "categories", named(added), named(removed))


def categories_changed(
    db: Session,
    *,
    blueprint_changes: dict[int, list[str]],
    task_changes: dict[int, list[str]],
    caller_id: int,
    now: datetime,
) -> None:
    """Record category changes on blueprints and blueprint tasks as detail
    edits: last update bumped (a blueprint's flows too) and the blueprint /
    blueprint task "updated" notifications sent. Both map an id to what
    changed (``describe_categories``)."""
    tasks = sorted(
        db.query(BlueprintTaskV2).filter(BlueprintTaskV2.id.in_(set(task_changes))).all(), key=lambda t: t.id
    )
    all_ids = set(blueprint_changes) | {t.flow_blueprint_id for t in tasks}
    if not all_ids:
        return
    blueprints = {b.id: b for b in db.query(FlowBlueprintV2).filter(FlowBlueprintV2.id.in_(all_ids)).all()}
    for item in [*blueprints.values(), *tasks]:
        item.last_updated_at = now
        item.last_updated_by = caller_id
    db.flush()
    # Flows show their blueprint's and blueprint tasks' categories.
    mark_blueprints(db, sorted(blueprints), "categories_changed")
    notifier = FlowNotifier(db, caller_id)
    for blueprint_id in sorted(blueprint_changes):
        touch_flows_of_blueprint(db, blueprint_id, caller_id=caller_id, now=now)
        notifier.blueprint_updated(blueprints[blueprint_id], blueprint_changes[blueprint_id])
    for task in tasks:
        notifier.blueprint_task_edited(blueprints[task.flow_blueprint_id], task.id, task_changes[task.id])


# ---------------------------------------------------------
# Categories
# ---------------------------------------------------------


def _serialize(category: CategoryV2, users: dict[int, dict[str, Any]], caller_id: int, is_admin: bool) -> dict[str, Any]:
    return {
        "id": category.id,
        "name": category.name,
        "description": category.description,
        "created_by": user_summary(users, category.created_by),
        "created_at": category.created_at,
        "can_delete": is_admin or category.created_by == caller_id,
    }


def list_categories(db: Session, *, caller_id: int, is_admin: bool) -> list[dict[str, Any]]:
    categories = db.query(CategoryV2).order_by(func.lower(CategoryV2.name), CategoryV2.id).all()
    users = users_by_id(db, [c.created_by for c in categories])
    return [_serialize(c, users, caller_id, is_admin) for c in categories]


def create_category(
    db: Session, *, caller_id: int, is_admin: bool, name: str, description: str | None
) -> dict[str, Any]:
    """The caller becomes the category's creator."""
    name = (name or "").strip()
    if not name:
        raise TaskFlowError(422, "name is required", "NAME_REQUIRED")
    if db.query(CategoryV2.id).filter(func.lower(CategoryV2.name) == name.lower()).first():
        raise TaskFlowError(409, f"A category named {name!r} already exists", "CATEGORY_EXISTS")
    try:
        category = CategoryV2(name=name, description=description, created_by=caller_id, created_at=utc_now())
        db.add(category)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(category)
    return _serialize(category, users_by_id(db, [caller_id]), caller_id, is_admin)


def delete_categories(db: Session, category_ids: list[int], *, caller_id: int, is_admin: bool) -> list[int]:
    """All or nothing: each category must exist and be the caller's (unless
    Admin on All Scopes). Revoked from blueprints and blueprint tasks first,
    as edits of each."""
    ids = require_categories(db, category_ids)
    if not is_admin:
        foreign = [
            row[0]
            for row in db.query(CategoryV2.id).filter(CategoryV2.id.in_(ids), CategoryV2.created_by != caller_id).all()
        ]
        if foreign:
            raise TaskFlowError(
                403,
                f"Only the creator or an Admin on All Scopes can delete category(ies) {', '.join(map(str, sorted(foreign)))}",
                "FORBIDDEN",
            )
    names = category_names(db, ids)
    removed_from_blueprints: dict[int, list[int]] = defaultdict(list)
    for flow_id, category_id in db.query(FlowCategoryV2.flow_id, FlowCategoryV2.category_id).filter(
        FlowCategoryV2.category_id.in_(ids)
    ):
        removed_from_blueprints[flow_id].append(category_id)
    removed_from_tasks: dict[int, list[int]] = defaultdict(list)
    for task_id, category_id in db.query(TaskCategoryV2.task_id, TaskCategoryV2.category_id).filter(
        TaskCategoryV2.category_id.in_(ids)
    ):
        removed_from_tasks[task_id].append(category_id)
    try:
        db.query(TaskCategoryV2).filter(TaskCategoryV2.category_id.in_(ids)).delete(synchronize_session=False)
        db.query(FlowCategoryV2).filter(FlowCategoryV2.category_id.in_(ids)).delete(synchronize_session=False)
        db.query(CategoryV2).filter(CategoryV2.id.in_(ids)).delete(synchronize_session=False)
        categories_changed(
            db,
            blueprint_changes={i: describe_categories(names, removed=c) for i, c in removed_from_blueprints.items()},
            task_changes={i: describe_categories(names, removed=c) for i, c in removed_from_tasks.items()},
            caller_id=caller_id,
            now=utc_now(),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return ids
