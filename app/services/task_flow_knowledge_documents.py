"""RenPhil Knowledge documents for flow blueprints and Task Flow instances.

The Agent indexes two kinds of documents (``schema_version`` 1):

* ``flow_blueprint:<id>`` — one blueprint version with its tasks, their
  prerequisite graph and notification settings. Every signed-in user may see
  blueprints, as in the Hub UI.
* ``task_flow:<id>`` — one flow instance with its tasks, statuses, assignees
  and what each task waits on. Visible to the flow owner, its assignees,
  editors of the Task Flow component and Admins on All Scopes; the Agent asks
  ``POST /data/agent/access/task-flow-documents`` at query time instead of
  trusting the access block stored with the vectors.

Documents are viewer-independent snapshots of committed state, built in
batches (a few queries for any number of documents) so the reconciliation
manifest stays cheap. ``content_fingerprint`` hashes everything except the
event fields (``operation``, ``occurred_at``, ``trigger``), so the Agent can
tell whether its indexed copy is current.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from fastapi.encoders import jsonable_encoder
from sqlalchemy.orm import Session

from app.db_v2.models.task_flow import BlueprintTaskV2, FlowBlueprintV2, TaskFlowV2
from app.services.flow_category_service import blueprint_categories, task_categories
from app.services.task_flow_graph import Edge, dependents_of, prerequisites_of
from app.services.task_flow_service import (
    DONE_STATUSES,
    STATUS_BLOCKED,
    STATUS_COMPLETED,
    STATUS_IN_PROGRESS,
    STATUS_PENDING,
    STATUS_SKIPPED,
    blueprint_edges,
    flow_assignees,
    flow_tasks,
    task_assignees,
    task_edges,
    user_summary,
    users_by_id,
    utc_now,
)

SCHEMA_VERSION = 1
FLOW_BLUEPRINT = "flow_blueprint"
TASK_FLOW = "task_flow"
DOCUMENT_TYPES = (FLOW_BLUEPRINT, TASK_FLOW)
TASK_FLOW_ACCESS_RULE = "editors_see_all_else_owner_or_assignee"

BLUEPRINT_TRIGGERS = (
    "created",
    "updated",
    "version_created",
    "task_added",
    "task_updated",
    "task_removed",
    "categories_changed",
    "settings_changed",
    "reconciled",
)
FLOW_TRIGGERS = (
    "created",
    "assignees_changed",
    "mode_changed",
    "hold_changed",
    "task_status_changed",
    "task_assignees_changed",
    "blueprint_change_applied",
    "reconciled",
)

_EVENT_FIELDS = ("operation", "occurred_at", "trigger", "content_fingerprint")
_MODE_LABELS = {
    "1-person": "1-person (one assignee does every task)",
    "group": "group (one shared flow for every assignee)",
    "1-per-person": "1-per-person (each assignee has their own flow)",
}


# ---------------------------------------------------------
# Identifiers
# ---------------------------------------------------------


def document_id(document_type: str, object_id: int) -> str:
    return f"{document_type}:{int(object_id)}"


def parse_document_id(value: str) -> tuple[str, int] | None:
    """``"task_flow:12"`` -> ``("task_flow", 12)``; ``None`` when malformed."""
    kind, sep, raw_id = str(value or "").partition(":")
    if not sep or kind not in DOCUMENT_TYPES or not raw_id.isascii() or not raw_id.isdigit():
        return None
    object_id = int(raw_id)
    if object_id <= 0 or str(object_id) != raw_id:
        return None
    return kind, object_id


# ---------------------------------------------------------
# Graph helpers
# ---------------------------------------------------------


def _depths(node_ids: Iterable[int], edges: Iterable[Edge]) -> dict[int, int]:
    """0 for a task without prerequisites, else the length of its longest
    prerequisite chain. The graph is acyclic (enforced on every write); a
    cycle in damaged data is cut instead of recursing forever."""
    prerequisites: dict[int, list[int]] = {n: [] for n in node_ids}
    for task_id, prerequisite_id in edges:
        prerequisites.setdefault(task_id, []).append(prerequisite_id)
        prerequisites.setdefault(prerequisite_id, [])
    depth: dict[int, int] = {}
    visiting: set[int] = set()

    def visit(node: int) -> int:
        if node in depth:
            return depth[node]
        if node in visiting:
            return 0
        visiting.add(node)
        value = max((visit(p) + 1 for p in prerequisites[node]), default=0)
        visiting.discard(node)
        depth[node] = value
        return value

    for node in list(prerequisites):
        visit(node)
    return depth


def _ancestors(node: int, edges: list[Edge]) -> list[int]:
    """Every direct or indirect prerequisite of ``node``, nearest first."""
    seen: list[int] = []
    frontier = prerequisites_of(edges, node)
    while frontier:
        nxt: list[int] = []
        for p in frontier:
            if p not in seen and p != node:
                seen.append(p)
                nxt.extend(prerequisites_of(edges, p))
        frontier = nxt
    return seen


def _graph_summary(task_ids: list[int], edges: list[Edge]) -> dict[str, Any]:
    with_prerequisites = {t for t, _p in edges}
    with_dependents = {p for _t, p in edges}
    return {
        "task_count": len(task_ids),
        "prerequisite_count": len(edges),
        "start_task_ids": [t for t in task_ids if t not in with_prerequisites],
        "end_task_ids": [t for t in task_ids if t not in with_dependents],
    }


# ---------------------------------------------------------
# Text helpers
# ---------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _when(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if value is not None else "unknown"


def _person(user: dict[str, Any] | None) -> str:
    if not user:
        return "nobody"
    name = (user.get("name") or "").strip()
    email = (user.get("email") or "").strip()
    if name and email:
        return f"{name} ({email})"
    return name or email or f"user #{user.get('id')}"


def _people(users: list[dict[str, Any]]) -> str:
    return ", ".join(_person(u) for u in users) if users else "nobody"


def _category_names(categories: list[dict[str, Any]]) -> str:
    return ", ".join(c["name"] for c in categories) if categories else "none"


def _titled(items: list[dict[str, Any]], with_status: bool = False) -> str:
    if not items:
        return "none"
    if with_status:
        return ", ".join(f"{i['title']} ({i['status']})" for i in items)
    return ", ".join(i["title"] for i in items)


def _yes(value: Any) -> str:
    return "yes" if value else "no"


def fingerprint(document: dict[str, Any]) -> str:
    """Hash of the document's content, without its event fields."""
    content = {k: v for k, v in document.items() if k not in _EVENT_FIELDS}
    canonical = json.dumps(jsonable_encoder(content), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _finish(document: dict[str, Any], *, trigger: str, occurred_at: datetime | None) -> dict[str, Any]:
    encoded = jsonable_encoder(document)
    encoded["content_fingerprint"] = fingerprint(encoded)
    encoded["operation"] = "upsert"
    encoded["trigger"] = trigger
    encoded["occurred_at"] = _iso(occurred_at or utc_now())
    ordered_keys = (
        "schema_version", "document_type", "document_id", "operation", "occurred_at", "trigger",
        "content_fingerprint",
    )
    return {**{k: encoded[k] for k in ordered_keys}, **{k: v for k, v in encoded.items() if k not in ordered_keys}}


# ---------------------------------------------------------
# Flow blueprints
# ---------------------------------------------------------


def _blueprint_settings(blueprint: FlowBlueprintV2) -> dict[str, dict[str, Any]]:
    # Imported lazily: flow_blueprint_service imports this module's callers.
    from app.services.flow_blueprint_service import _settings_payload

    return _settings_payload(blueprint)


def _blueprint_search_text(document: dict[str, Any]) -> str:
    bp = document["blueprint"]
    version = bp["version"]
    lines = [
        f"# Flow blueprint: {bp['title']}",
        f"Flow blueprint (Task Flow template) \"{bp['title']}\", version {version['number']} "
        f"of its family (first version: blueprint #{version['root_blueprint_id']}"
        + (f", copied from blueprint #{version['based_on_blueprint_id']}" if version["based_on_blueprint_id"] else "")
        + ").",
        f"Owner: {_person(bp['owner'])}.",
        f"Categories: {_category_names(bp['categories'])}.",
        f"Created {_when(bp['created_at'])}; last updated {_when(bp['last_updated_at'])} "
        f"by {_person(bp['last_updated_by'])}.",
    ]
    if bp["description"]:
        lines.append(f"Description: {bp['description']}")
    graph = document["graph"]
    by_id = {t["id"]: t for t in document["tasks"]}
    lines.append(
        f"It has {graph['task_count']} task(s) and {graph['prerequisite_count']} prerequisite link(s). "
        f"Starts with: {', '.join(by_id[i]['title'] for i in graph['start_task_ids']) or 'none'}. "
        f"Ends with: {', '.join(by_id[i]['title'] for i in graph['end_task_ids']) or 'none'}."
    )
    lines.append("")
    lines.append("## Tasks in order")
    for index, task in enumerate(document["tasks"], start=1):
        lines.append(f"### {index}. {task['title']}")
        lines.append(f"Step depth: {task['depth']}. Prerequisites: {_titled(task['prerequisites'])}. "
                     f"Followed by: {_titled(task['dependents'])}.")
        lines.append(f"Categories: {_category_names(task['categories'])}. "
                     f"Assignees can change its status: {_yes(task['editable_by_assignee'])}. "
                     f"Editable via webhook: {_yes(task['editable_via_webhook'])}.")
        if task["description"]:
            lines.append(f"Description: {task['description']}")
    settings = bp["notification_settings"]
    lines.append("")
    lines.append("## Notification settings")
    lines.append(
        "Flow owners are notified of: "
        + (", ".join(k.removeprefix("notify_flow_owners_on_").replace("_", " ")
                     for k, v in settings["flow_owners"].items() if v) or "nothing")
        + "."
    )
    assignees = settings["assignees"]
    lines.append(
        f"Assignee notification cadence: {assignees['assignee_notification_cadence']}; "
        f"assignees notified when their tasks are created or deleted: "
        f"{_yes(assignees['notify_assignee_on_create_and_delete'])}."
    )
    return "\n".join(lines)


def build_blueprint_documents(
    db: Session,
    blueprint_ids: Iterable[int],
    *,
    trigger: str = "updated",
    occurred_at: datetime | None = None,
) -> dict[int, dict[str, Any]]:
    """``blueprint_id -> document`` for the blueprints that exist."""
    ids = sorted({int(i) for i in blueprint_ids})
    if not ids:
        return {}
    blueprints = db.query(FlowBlueprintV2).filter(FlowBlueprintV2.id.in_(ids)).all()
    if not blueprints:
        return {}
    present = [b.id for b in blueprints]
    all_tasks = (
        db.query(BlueprintTaskV2)
        .filter(BlueprintTaskV2.flow_blueprint_id.in_(present))
        .order_by(BlueprintTaskV2.id)
        .all()
    )
    tasks_by_bp: dict[int, list[BlueprintTaskV2]] = {bid: [] for bid in present}
    for task in all_tasks:
        tasks_by_bp[task.flow_blueprint_id].append(task)
    edges = blueprint_edges(db, [t.id for t in all_tasks])
    bp_categories = blueprint_categories(db, present)
    t_categories = task_categories(db, [t.id for t in all_tasks])
    users = users_by_id(
        db,
        [
            *(uid for b in blueprints for uid in (b.owner_id, b.last_updated_by)),
            *(uid for t in all_tasks for uid in (t.owner_id, t.last_updated_by)),
        ],
    )

    documents: dict[int, dict[str, Any]] = {}
    for blueprint in blueprints:
        tasks = tasks_by_bp[blueprint.id]
        task_ids = [t.id for t in tasks]
        own_ids = set(task_ids)
        own_edges = [(t, p) for t, p in edges if t in own_ids and p in own_ids]
        depth = _depths(task_ids, own_edges)
        titles = {t.id: t.title for t in tasks}
        ordered = sorted(tasks, key=lambda t: (depth.get(t.id, 0), t.id))

        def in_order(task_ids: list[int]) -> list[int]:
            return sorted(task_ids, key=lambda i: (depth.get(i, 0), i))

        document = {
            "schema_version": SCHEMA_VERSION,
            "document_type": FLOW_BLUEPRINT,
            "document_id": document_id(FLOW_BLUEPRINT, blueprint.id),
            "access": {"visibility": "all_signed_in_users"},
            "blueprint": {
                "id": blueprint.id,
                "title": blueprint.title,
                "description": blueprint.description,
                "categories": bp_categories.get(blueprint.id, []),
                "owner": user_summary(users, blueprint.owner_id),
                "created_at": blueprint.created_at,
                "last_updated_at": blueprint.last_updated_at,
                "last_updated_by": user_summary(users, blueprint.last_updated_by),
                "version": {
                    "number": blueprint.version or 1,
                    "root_blueprint_id": blueprint.root_blueprint_id or blueprint.id,
                    "based_on_blueprint_id": blueprint.based_on_blueprint_id,
                },
                "notification_settings": _blueprint_settings(blueprint),
            },
            "tasks": [
                {
                    "id": task.id,
                    "title": task.title,
                    "description": task.description,
                    "categories": t_categories.get(task.id, []),
                    "owner": user_summary(users, task.owner_id),
                    "editable_by_assignee": bool(task.editable_by_assignee),
                    "editable_via_webhook": bool(task.editable_via_webhook),
                    "prerequisites": [
                        {"id": p, "title": titles[p]} for p in in_order(prerequisites_of(own_edges, task.id))
                    ],
                    "dependents": [
                        {"id": d, "title": titles[d]} for d in in_order(dependents_of(own_edges, task.id))
                    ],
                    "depth": depth.get(task.id, 0),
                    "created_at": task.created_at,
                    "last_updated_at": task.last_updated_at,
                    "last_updated_by": user_summary(users, task.last_updated_by),
                }
                for task in ordered
            ],
            "graph": _graph_summary([t.id for t in ordered], own_edges),
        }
        document["search_text"] = _blueprint_search_text(document)
        documents[blueprint.id] = _finish(document, trigger=trigger, occurred_at=occurred_at)
    return documents


# ---------------------------------------------------------
# Flow instances
# ---------------------------------------------------------


def _progress(statuses: list[str]) -> dict[str, Any]:
    total = len(statuses)
    counts = {status: statuses.count(status) for status in
              (STATUS_COMPLETED, STATUS_SKIPPED, STATUS_IN_PROGRESS, STATUS_PENDING, STATUS_BLOCKED)}
    done = counts[STATUS_COMPLETED] + counts[STATUS_SKIPPED]
    return {
        "total": total,
        "completed": counts[STATUS_COMPLETED],
        "skipped": counts[STATUS_SKIPPED],
        "in_progress": counts[STATUS_IN_PROGRESS],
        "pending": counts[STATUS_PENDING],
        "blocked": counts[STATUS_BLOCKED],
        "done_ratio": round(done / total, 4) if total else 0.0,
    }


def _flow_search_text(document: dict[str, Any]) -> str:
    flow = document["flow"]
    bp = flow["blueprint"]
    progress = flow["progress"]
    by_id = {t["id"]: t for t in document["tasks"]}
    lines = [
        f"# Task flow: {bp['title']} (flow #{flow['id']})",
        f"A Task Flow instance of the flow blueprint \"{bp['title']}\" (version {bp['version']}). "
        f"Flow status: {flow['status']}. Mode: {_MODE_LABELS.get(flow['mode'], flow['mode'])}. "
        f"On hold: {_yes(flow['is_on_hold'])}.",
        f"Progress: {progress['completed'] + progress['skipped']} of {progress['total']} task(s) done "
        f"({progress['completed']} completed, {progress['skipped']} skipped), {progress['in_progress']} in progress, "
        f"{progress['pending']} pending, {progress['blocked']} blocked.",
        f"Flow owner: {_person(flow['owner'])}. Assignees: {_people(flow['assignees'])}.",
        f"Categories: {_category_names(flow['categories'])}.",
        f"Created {_when(flow['created_at'])}; last updated {_when(flow['last_updated_at'])} "
        f"by {_person(flow['last_updated_by'])}; status last changed {_when(flow['status_last_updated_at'])} "
        f"by {_person(flow['status_last_updated_by'])}.",
        "Next tasks to work on: "
        + (", ".join(f"{by_id[i]['title']} ({by_id[i]['status']}, assigned to {_people(by_id[i]['assignees'])})"
                     for i in document["next_task_ids"]) or "none")
        + ".",
        "",
        "## Tasks",
    ]
    for index, task in enumerate(document["tasks"], start=1):
        lines.append(f"### {index}. {task['title']} — {task['status']}")
        lines.append(f"Assigned to: {_people(task['assignees'])}. Status last changed "
                     f"{_when(task['status_last_updated_at'])} by {_person(task['status_last_updated_by'])}.")
        lines.append(f"Prerequisites: {_titled(task['prerequisites'], with_status=True)}. "
                     f"Waiting on: {_titled(task['waiting_on'], with_status=True)}. "
                     f"Followed by: {_titled(task['dependents'])}.")
        lines.append(f"Can be worked on now (enabled): {_yes(task['is_enabled'])}. On hold: {_yes(task['is_on_hold'])}. "
                     f"Assignees can change its status: {_yes(task['editable_by_assignee'])}.")
        if task["categories"]:
            lines.append(f"Categories: {_category_names(task['categories'])}.")
        if task["description"]:
            lines.append(f"Description: {task['description']}")
    return "\n".join(lines)


def _flow_documents_for(
    db: Session,
    flows: list[TaskFlowV2],
    *,
    trigger: str,
    occurred_at: datetime | None,
) -> dict[int, dict[str, Any]]:
    if not flows:
        return {}
    flow_ids = [f.id for f in flows]
    assignees = flow_assignees(db, flow_ids)
    tasks = flow_tasks(db, flow_ids)
    all_tasks = [t for ts in tasks.values() for t in ts]
    t_assignees = task_assignees(db, [t.id for t in all_tasks])
    edges = task_edges(db, [t.id for t in all_tasks])
    blueprint_ids = {f.flow_blueprint_id for f in flows}
    blueprints = {
        b.id: b for b in db.query(FlowBlueprintV2).filter(FlowBlueprintV2.id.in_(blueprint_ids)).all()
    }
    flow_categories = blueprint_categories(db, blueprint_ids)
    t_categories = task_categories(db, {t.blueprint_task_id for t in all_tasks if t.blueprint_task_id})
    users = users_by_id(
        db,
        [
            *(uid for f in flows for uid in (f.owner_id, f.last_updated_by, f.status_last_updated_by)),
            *(uid for ids in assignees.values() for uid in ids),
            *(uid for t in all_tasks for uid in (t.owner_id, t.last_updated_by, t.status_last_updated_by)),
            *(uid for ids in t_assignees.values() for uid in ids),
        ],
    )

    documents: dict[int, dict[str, Any]] = {}
    for flow in flows:
        own = tasks[flow.id]
        own_ids = {t.id for t in own}
        own_edges = [(t, p) for t, p in edges if t in own_ids and p in own_ids]
        depth = _depths(own_ids, own_edges)
        by_id = {t.id: t for t in own}
        ordered = sorted(own, key=lambda t: (depth.get(t.id, 0), t.id))
        blueprint = blueprints.get(flow.flow_blueprint_id)
        flow_on_hold = bool(flow.is_on_hold)

        def in_order(task_ids: list[int]) -> list[int]:
            return sorted(task_ids, key=lambda i: (depth.get(i, 0), i))

        def brief(task_id: int, with_status: bool) -> dict[str, Any]:
            item = {"id": task_id, "title": by_id[task_id].title}
            if with_status:
                item["status"] = by_id[task_id].status
            return item

        serialized_tasks = []
        next_task_ids = []
        for task in ordered:
            waiting = in_order([a for a in _ancestors(task.id, own_edges) if by_id[a].status not in DONE_STATUSES])
            on_hold = bool(task.is_on_hold) or flow_on_hold
            if task.is_enabled and not on_hold and task.status not in DONE_STATUSES:
                next_task_ids.append(task.id)
            serialized_tasks.append(
                {
                    "id": task.id,
                    "blueprint_task_id": task.blueprint_task_id,
                    "title": task.title,
                    "description": task.description,
                    "categories": t_categories.get(task.blueprint_task_id, []) if task.blueprint_task_id else [],
                    "status": task.status,
                    "is_enabled": bool(task.is_enabled),
                    "is_on_hold": on_hold,
                    "owner": user_summary(users, task.owner_id),
                    "assignees": [user_summary(users, uid) for uid in t_assignees[task.id]],
                    "prerequisites": [brief(p, True) for p in in_order(prerequisites_of(own_edges, task.id))],
                    "dependents": [brief(d, False) for d in in_order(dependents_of(own_edges, task.id))],
                    "waiting_on": [brief(a, True) for a in waiting],
                    "editable_by_assignee": bool(task.editable_by_assignee),
                    "editable_via_webhook": bool(task.editable_via_webhook),
                    "created_at": task.created_at,
                    "last_updated_at": task.last_updated_at,
                    "last_updated_by": user_summary(users, task.last_updated_by),
                    "status_last_updated_at": task.status_last_updated_at,
                    "status_last_updated_by": user_summary(users, task.status_last_updated_by),
                }
            )
        document = {
            "schema_version": SCHEMA_VERSION,
            "document_type": TASK_FLOW,
            "document_id": document_id(TASK_FLOW, flow.id),
            "access": {
                "component_id": flow.component_id,
                "owner_user_id": flow.owner_id,
                "assignee_user_ids": list(assignees[flow.id]),
                "rule": TASK_FLOW_ACCESS_RULE,
            },
            "flow": {
                "id": flow.id,
                "component_id": flow.component_id,
                "status": flow.status,
                "mode": flow.mode,
                "is_on_hold": flow_on_hold,
                "blueprint": {
                    "id": flow.flow_blueprint_id,
                    "title": blueprint.title if blueprint is not None else None,
                    "version": (blueprint.version or 1) if blueprint is not None else None,
                    "root_blueprint_id": (
                        (blueprint.root_blueprint_id or blueprint.id) if blueprint is not None else None
                    ),
                },
                "categories": flow_categories.get(flow.flow_blueprint_id, []),
                "owner": user_summary(users, flow.owner_id),
                "assignees": [user_summary(users, uid) for uid in assignees[flow.id]],
                "created_at": flow.created_at,
                "last_updated_at": flow.last_updated_at,
                "last_updated_by": user_summary(users, flow.last_updated_by),
                "status_last_updated_at": flow.status_last_updated_at,
                "status_last_updated_by": user_summary(users, flow.status_last_updated_by),
                "progress": _progress([t.status for t in own]),
            },
            "tasks": serialized_tasks,
            "next_task_ids": next_task_ids,
        }
        document["search_text"] = _flow_search_text(document)
        documents[flow.id] = _finish(document, trigger=trigger, occurred_at=occurred_at)
    return documents


def build_flow_documents(
    db: Session,
    flow_ids: Iterable[int],
    *,
    trigger: str = "blueprint_change_applied",
    occurred_at: datetime | None = None,
) -> dict[int, dict[str, Any]]:
    """``flow_id -> document`` for the flows that exist."""
    ids = sorted({int(i) for i in flow_ids})
    if not ids:
        return {}
    flows = db.query(TaskFlowV2).filter(TaskFlowV2.id.in_(ids)).order_by(TaskFlowV2.id).all()
    return _flow_documents_for(db, flows, trigger=trigger, occurred_at=occurred_at)


def build_document(db: Session, value: str, *, trigger: str = "reconciled") -> dict[str, Any] | None:
    """The current document for ``value`` (``task_flow:<id>`` /
    ``flow_blueprint:<id>``), or ``None`` when it no longer exists."""
    parsed = parse_document_id(value)
    if parsed is None:
        return None
    kind, object_id = parsed
    if kind == TASK_FLOW:
        return build_flow_documents(db, [object_id], trigger=trigger).get(object_id)
    return build_blueprint_documents(db, [object_id], trigger=trigger).get(object_id)


def delete_document(
    document_type: str,
    *,
    object_id: int,
    trigger: str,
    occurred_at: datetime | None = None,
    component_id: int | None = None,
    flow_blueprint_id: int | None = None,
    root_blueprint_id: int | None = None,
    version: int | None = None,
) -> dict[str, Any]:
    """The delete event for a flow or a blueprint version."""
    base = {
        "schema_version": SCHEMA_VERSION,
        "document_type": document_type,
        "document_id": document_id(document_type, object_id),
        "operation": "delete",
        "occurred_at": _iso(occurred_at or utc_now()),
        "trigger": trigger,
    }
    if document_type == TASK_FLOW:
        base["flow"] = {"id": object_id, "component_id": component_id, "flow_blueprint_id": flow_blueprint_id}
    else:
        base["blueprint"] = {"id": object_id, "root_blueprint_id": root_blueprint_id, "version": version}
    return base


def authorized_document_ids(
    db: Session,
    document_ids: Iterable[str],
    *,
    hub_user_id: int,
    access: Any,
) -> list[str]:
    """The ``document_ids`` the user may see right now, in request order.

    ``access`` is the user's ``ViewerAccess`` (Admins on All Scopes have
    ``full_access``). Same rule as the Task Flow component's flow list:

    * ``flow_blueprint:<id>`` — any signed-in user, while the blueprint exists.
    * ``task_flow:<id>`` — the flow exists, its component is a Task Flow the
      user can view (payload granted), and the user can edit that component,
      is an Admin on All Scopes, owns the flow, or is one of its assignees.

    Anything malformed, missing or not allowed is left out (fail closed).
    """
    from app.db_v2.models.component import ComponentV2
    from app.services.task_flow_service import TASK_FLOW_WIDGET_TYPE

    requested = list(dict.fromkeys(str(value) for value in document_ids))
    parsed = {value: parse_document_id(value) for value in requested}
    blueprint_ids = {p[1] for p in parsed.values() if p and p[0] == FLOW_BLUEPRINT}
    flow_ids = {p[1] for p in parsed.values() if p and p[0] == TASK_FLOW}

    existing_blueprints = (
        {row[0] for row in db.query(FlowBlueprintV2.id).filter(FlowBlueprintV2.id.in_(blueprint_ids)).all()}
        if blueprint_ids
        else set()
    )
    flows = {f.id: f for f in db.query(TaskFlowV2).filter(TaskFlowV2.id.in_(flow_ids)).all()} if flow_ids else {}
    component_ids = {f.component_id for f in flows.values()}
    task_flow_components = (
        {
            row[0]
            for row in db.query(ComponentV2.id)
            .filter(ComponentV2.id.in_(component_ids), ComponentV2.type == TASK_FLOW_WIDGET_TYPE)
            .all()
        }
        if component_ids
        else set()
    )
    assignees = flow_assignees(db, list(flows)) if flows else {}

    def flow_allowed(flow: TaskFlowV2) -> bool:
        if flow.component_id not in task_flow_components:
            return False
        node = ("component", flow.component_id)
        verdict = access.verdict(node)
        if not verdict.view or not access.is_granted(node):
            return False
        if verdict.edit:
            return True
        return flow.owner_id == hub_user_id or hub_user_id in assignees.get(flow.id, [])

    allowed: list[str] = []
    for value in requested:
        item = parsed[value]
        if item is None:
            continue
        kind, object_id = item
        if kind == FLOW_BLUEPRINT and object_id in existing_blueprints:
            allowed.append(value)
        elif kind == TASK_FLOW and object_id in flows and flow_allowed(flows[object_id]):
            allowed.append(value)
    return allowed


def manifest(db: Session) -> list[dict[str, str]]:
    """Every current document id with its content fingerprint."""
    blueprint_ids = [row[0] for row in db.query(FlowBlueprintV2.id).order_by(FlowBlueprintV2.id).all()]
    flows = db.query(TaskFlowV2).order_by(TaskFlowV2.id).all()
    entries: list[dict[str, str]] = []
    for document in build_blueprint_documents(db, blueprint_ids, trigger="reconciled").values():
        entries.append({"document_id": document["document_id"], "content_fingerprint": document["content_fingerprint"]})
    for document in _flow_documents_for(db, flows, trigger="reconciled", occurred_at=None).values():
        entries.append({"document_id": document["document_id"], "content_fingerprint": document["content_fingerprint"]})
    return entries
