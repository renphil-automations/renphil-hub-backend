"""Task Flow notifications — rows in ``notifications`` (category ``tasks``)
for flow blueprints, flows and their tasks.

Written in the caller's transaction (no commit here). The actor never
notifies themselves, and a recipient gets one row per event and task.
Flow and task rows carry the flow's ``component_id``; blueprint rows carry
no component and link to ``/flow-blueprints``. A flow task's owner is its
flow's owner.

Every setting below is the flow's blueprint's (``flow_blueprints``), shared
by all its flows and their tasks. ``on_…``: ``notify_flow_owners_on_…``; off,
the flow owners aren't notified as such (still as assignees or blueprint
owner). Cadence: ``assignee_notification_cadence``; create / delete:
``notify_assignee_on_create_and_delete``.

When a notification is sent:

* Blueprint edited, deleted, or a blueprint task added / removed: the
  blueprint owner always, the owners of its flows with ``on_bp_change``. A
  change saved as a new version: "version created" to the owner of the
  version it was copied from; the caller owns the new version. The tasks
  this adds or deletes in each flow notify only their assignees (below).
* Blueprint task edited (details or prerequisite edges; for an edge, both
  of its tasks): the blueprint owner always, the owners of its flows with
  ``on_bp_change``, the assignees of that task in each flow with cadence
  ``always``.
* Task status changed: the flow owner with ``on_task_status_change``; the
  task's assignees with cadence ``always`` or ``on_status_change``.
* Assigned / unassigned, flow creation included: the users added / removed
  with create / delete; the flow owner with ``on_assignment``.
* Task deleted from a flow (not when Completed or Skipped): its assignees
  with create / delete.
* Flow deleted (once per flow): its owner with ``on_flow_delete``, the
  assignees of its tasks with create / delete. When its blueprint is
  deleted, the owner only gets the blueprint notification.
* Task enabled or disabled again: the flow owner with ``on_task_enable``
  and the assignees always. Flow put on hold or released (once per flow):
  its owner with ``on_hold`` and its tasks' assignees always. Mode changed:
  the flow owner with ``on_mode_change``.

Changing the notification settings themselves never notifies. Edit
messages say what changed, e.g. "… updated the task X of the flow blueprint
B: renamed it from Y; added the prerequisite Z".
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.db_v2.models.notification import NOTIFICATION_CATEGORY_TASKS, NotificationV2
from app.db_v2.models.task import TaskAssigneeV2, TaskV2
from app.db_v2.models.task_flow import BlueprintTaskV2, FlowBlueprintV2, TaskFlowV2
from app.services.task_notification_service import (
    CADENCE_ALWAYS,
    CADENCE_ON_STATUS_CHANGE,
    TaskNotifier,
    _clip,
)

FLOW_BLUEPRINTS_LINK = "/flow-blueprints"
DONE_STATUSES = ("Completed", "Skipped")

NOTIFICATION_TYPE_FLOW_BLUEPRINT_UPDATED = "flow_blueprint_updated"
NOTIFICATION_TYPE_FLOW_BLUEPRINT_VERSION_CREATED = "flow_blueprint_version_created"
NOTIFICATION_TYPE_FLOW_BLUEPRINT_DELETED = "flow_blueprint_deleted"
NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_ADDED = "flow_blueprint_task_added"
NOTIFICATION_TYPE_FLOW_BLUEPRINT_TASK_REMOVED = "flow_blueprint_task_removed"
NOTIFICATION_TYPE_FLOW_TASK_UPDATED = "flow_task_updated"
NOTIFICATION_TYPE_FLOW_TASK_STATUS_CHANGED = "flow_task_status_changed"
NOTIFICATION_TYPE_FLOW_TASK_ASSIGNED = "flow_task_assigned"
NOTIFICATION_TYPE_FLOW_TASK_UNASSIGNED = "flow_task_unassigned"
NOTIFICATION_TYPE_FLOW_TASK_ASSIGNEES_CHANGED = "flow_task_assignees_changed"
NOTIFICATION_TYPE_FLOW_TASK_DELETED = "flow_task_deleted"
NOTIFICATION_TYPE_FLOW_TASK_ENABLED = "flow_task_enabled"
NOTIFICATION_TYPE_FLOW_TASK_DISABLED = "flow_task_disabled"
NOTIFICATION_TYPE_FLOW_ON_HOLD = "flow_on_hold"
NOTIFICATION_TYPE_FLOW_RELEASED = "flow_released"
NOTIFICATION_TYPE_FLOW_MODE_CHANGED = "flow_mode_changed"
NOTIFICATION_TYPE_FLOW_DELETED = "flow_deleted"


# Detail field -> (phrase when set / true, phrase when cleared / false).
_FLAG_PHRASES = {
    "editable_by_assignee": ("let assignees update its status", "stopped assignees from updating its status"),
    "editable_via_webhook": ("allowed status updates via webhook", "blocked status updates via webhook"),
}


def describe_detail_changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Short phrases for the detail fields that differ between ``old`` and ``new``."""
    changes: list[str] = []
    if "title" in new and new["title"] != old.get("title"):
        changes.append(f"renamed it from {old.get('title')}")
    if "description" in new and (new["description"] or None) != (old.get("description") or None):
        if not new["description"]:
            changes.append("removed its description")
        elif not old.get("description"):
            changes.append("added a description")
        else:
            changes.append("changed its description")
    for field, (on, off) in _FLAG_PHRASES.items():
        if field in new and bool(new[field]) != bool(old.get(field)):
            changes.append(on if new[field] else off)
    return changes


def describe_list_change(noun: str, plural: str, added: list[str], removed: list[str]) -> list[str]:
    """E.g. ``["added the category A", "removed the categories B, C"]``."""
    return [
        f"{verb} the {noun if len(names) == 1 else plural} {', '.join(names)}"
        for verb, names in (("added", added), ("removed", removed))
        if names
    ]


def _with_changes(message: str, changes: list[str] | None) -> str:
    return f"{message}: {'; '.join(changes)}" if changes else message


class FlowNotifier(TaskNotifier):
    """Resolves users once and writes the rows for one request."""

    def __init__(self, db: Session, actor_id: int) -> None:
        super().__init__(db, actor_id)
        self._flow_names: dict[int, str] = {}
        self._enabled: dict[int, bool] = {}

    def _send(
        self,
        kind: str,
        recipient_ids: Iterable[int | None],
        message: str,
        *,
        component_id: int | None = None,
        link: str | None = None,
        seen: set[int] | None = None,
    ) -> None:
        actor = self._user(self.actor_id)
        now = datetime.now(timezone.utc)
        for user_id in dict.fromkeys(recipient_ids):
            if user_id is None or user_id == self.actor_id or (seen is not None and user_id in seen):
                continue
            recipient = self._user(user_id)
            if recipient is None or recipient.is_deleted or not recipient.email:
                continue
            if seen is not None:
                seen.add(user_id)
            self.db.add(
                NotificationV2(
                    recipient_email=recipient.email,
                    type=kind,
                    category=NOTIFICATION_CATEGORY_TASKS,
                    actor_email=actor.email if actor is not None else None,
                    actor_name=self.actor_name,
                    component_id=component_id,
                    thread_id=None,
                    excerpt=_clip(message),
                    link=link,
                    created_at=now,
                )
            )
            self.written += 1

    def _setting(self, flow: TaskFlowV2, setting: str) -> bool:
        """A boolean notification setting of the flow's blueprint (on by default)."""
        blueprint = self.db.get(FlowBlueprintV2, flow.flow_blueprint_id)
        return blueprint is None or getattr(blueprint, setting) is not False

    def _cadence(self, blueprint_id: int) -> str:
        blueprint = self.db.get(FlowBlueprintV2, blueprint_id)
        return (blueprint.assignee_notification_cadence if blueprint is not None else None) or CADENCE_ALWAYS

    def _owner(self, flow: TaskFlowV2, setting: str) -> int | None:
        """The flow owner, if the flow's blueprint notifies flow owners of this event."""
        return flow.owner_id if self._setting(flow, setting) else None

    def _flow_name(self, flow: TaskFlowV2) -> str:
        blueprint_id = flow.flow_blueprint_id
        if blueprint_id not in self._flow_names:
            blueprint = self.db.get(FlowBlueprintV2, blueprint_id)
            self._flow_names[blueprint_id] = blueprint.title if blueprint is not None else "a flow"
        return self._flow_names[blueprint_id]

    def _assignees(self, task_ids: Iterable[int]) -> dict[int, list[int]]:
        ids = list(task_ids)
        result: dict[int, list[int]] = {tid: [] for tid in ids}
        if ids:
            # The session doesn't autoflush: rows added in this request must be visible.
            self.db.flush()
            rows = (
                self.db.query(TaskAssigneeV2.task_id, TaskAssigneeV2.assignee_id)
                .filter(TaskAssigneeV2.task_id.in_(ids))
                .order_by(TaskAssigneeV2.id)
                .all()
            )
            for task_id, assignee_id in rows:
                result[task_id].append(assignee_id)
        return result

    def _flows_of(self, blueprint_id: int) -> list[TaskFlowV2]:
        self.db.flush()
        return (
            self.db.query(TaskFlowV2)
            .filter(TaskFlowV2.flow_blueprint_id == blueprint_id)
            .order_by(TaskFlowV2.id)
            .all()
        )

    # ── blueprint events ────────────────────────────────────────────────

    def blueprint_event(self, blueprint: FlowBlueprintV2, kind: str, message: str) -> None:
        """The blueprint owner and the owners of its flows (``on_bp_change``; call before a deletion)."""
        owners = (
            [flow.owner_id for flow in self._flows_of(blueprint.id)]
            if blueprint.notify_flow_owners_on_bp_change is not False
            else []
        )
        self._send(kind, [blueprint.owner_id, *owners], message, link=FLOW_BLUEPRINTS_LINK)

    def blueprint_updated(self, blueprint: FlowBlueprintV2, changes: list[str]) -> None:
        self.blueprint_event(
            blueprint,
            NOTIFICATION_TYPE_FLOW_BLUEPRINT_UPDATED,
            _with_changes(f"{self.actor_name} updated the flow blueprint {blueprint.title}", changes),
        )

    def version_created(self, version: FlowBlueprintV2, source: FlowBlueprintV2) -> None:
        """A change saved as a new version: the owner of the version it was copied from."""
        self._send(
            NOTIFICATION_TYPE_FLOW_BLUEPRINT_VERSION_CREATED,
            [source.owner_id],
            f"{self.actor_name} created the flow blueprint {version.title}, a new version of {source.title}",
            link=FLOW_BLUEPRINTS_LINK,
        )

    def blueprint_task_edited(
        self, blueprint: FlowBlueprintV2, blueprint_task_id: int, changes: list[str] | None = None
    ) -> None:
        """The blueprint owner and the flow owners (``on_bp_change``); the assignees of
        the task's instances only with cadence ``always``. ``changes``: what
        changed, as short phrases."""
        blueprint_task = self.db.get(BlueprintTaskV2, blueprint_task_id)
        if blueprint_task is None:
            return
        notify_assignees = self._cadence(blueprint.id) == CADENCE_ALWAYS
        self.db.flush()
        instances = (
            self.db.query(TaskV2).filter(TaskV2.blueprint_task_id == blueprint_task_id).order_by(TaskV2.id).all()
        )
        message = _with_changes(
            f"{self.actor_name} updated the task {blueprint_task.title} of the flow blueprint {blueprint.title}",
            changes,
        )
        seen: set[int] = set()
        self._send(
            NOTIFICATION_TYPE_FLOW_TASK_UPDATED, [blueprint.owner_id], message, link=FLOW_BLUEPRINTS_LINK, seen=seen
        )
        assignees = self._assignees(t.id for t in instances) if notify_assignees else {}
        for task in instances:
            flow = self.db.get(TaskFlowV2, task.flow_id) if task.flow_id is not None else None
            if flow is None:
                continue
            self._send(
                NOTIFICATION_TYPE_FLOW_TASK_UPDATED,
                [self._owner(flow, "notify_flow_owners_on_bp_change"), *assignees.get(task.id, [])],
                message,
                component_id=flow.component_id,
                seen=seen,
            )

    # ── flow and task events ────────────────────────────────────────────

    def task_assignees_changed(
        self, task: TaskV2, flow: TaskFlowV2, added: list[int], removed: list[int], *, notify_owner: bool = True
    ) -> None:
        """Assignees added (task creation included) or removed."""
        if not (added or removed):
            return
        actor, flow_name, component_id = self.actor_name, self._flow_name(flow), flow.component_id
        if not self._setting(flow, "notify_assignee_on_create_and_delete"):
            added_notices, removed_notices = [], []
        else:
            added_notices, removed_notices = added, removed
        if added_notices:
            self._send(
                NOTIFICATION_TYPE_FLOW_TASK_ASSIGNED, added_notices,
                f"You've been assigned the task {task.title} in the flow {flow_name} by {actor}",
                component_id=component_id,
            )
        if removed_notices:
            self._send(
                NOTIFICATION_TYPE_FLOW_TASK_UNASSIGNED, removed_notices,
                f"You've been unassigned from the task {task.title} in the flow {flow_name} by {actor}",
                component_id=component_id,
            )
        if not notify_owner or not self._setting(flow, "notify_flow_owners_on_assignment"):
            return
        added_names = ", ".join(self._name(uid) for uid in added)
        removed_names = ", ".join(self._name(uid) for uid in removed)
        if added and removed:
            change = f"assigned {added_names} to the task {task.title} and unassigned {removed_names} from it"
        elif added:
            change = f"assigned {added_names} to the task {task.title}"
        else:
            change = f"unassigned {removed_names} from the task {task.title}"
        self._send(
            NOTIFICATION_TYPE_FLOW_TASK_ASSIGNEES_CHANGED, [flow.owner_id],
            f"{actor} {change} in the flow {flow_name}",
            component_id=component_id,
        )

    def tasks_created(self, flow: TaskFlowV2, tasks: Iterable[TaskV2], *, notify_owner: bool = True) -> None:
        tasks = list(tasks)
        assignees = self._assignees(t.id for t in tasks)
        for task in tasks:
            self.task_assignees_changed(task, flow, assignees[task.id], [], notify_owner=notify_owner)

    def tasks_deleted(self, flow: TaskFlowV2, tasks: Iterable[TaskV2]) -> None:
        """Tasks deleted from a flow; call before the task rows are deleted."""
        if not self._setting(flow, "notify_assignee_on_create_and_delete"):
            return
        tasks = [t for t in tasks if t.status not in DONE_STATUSES]
        assignees = self._assignees(t.id for t in tasks)
        flow_name = self._flow_name(flow)
        for task in tasks:
            self._send(
                NOTIFICATION_TYPE_FLOW_TASK_DELETED, assignees[task.id],
                f"The task {task.title} in the flow {flow_name} was deleted by {self.actor_name}",
                component_id=flow.component_id,
            )

    def flow_deleted(self, flow: TaskFlowV2, tasks: Iterable[TaskV2], *, notify_owner: bool = True) -> None:
        """Once per flow; call before the rows are deleted."""
        owner = self._owner(flow, "notify_flow_owners_on_flow_delete") if notify_owner else None
        assignees = (
            self._assignees(t.id for t in tasks)
            if self._setting(flow, "notify_assignee_on_create_and_delete")
            else {}
        )
        self._send(
            NOTIFICATION_TYPE_FLOW_DELETED, [owner, *(uid for ids in assignees.values() for uid in ids)],
            f"The flow {self._flow_name(flow)} was deleted by {self.actor_name}",
            component_id=flow.component_id,
        )

    def task_status_changed(
        self, task: TaskV2, flow: TaskFlowV2, assignee_ids: list[int], previous_status: str | None = None
    ) -> None:
        """The flow owner (``on_task_status_change``); the assignees only with cadence ``always`` or
        ``on_status_change``."""
        if self._cadence(flow.flow_blueprint_id) not in (CADENCE_ALWAYS, CADENCE_ON_STATUS_CHANGE):
            assignee_ids = []
        self._send(
            NOTIFICATION_TYPE_FLOW_TASK_STATUS_CHANGED,
            [self._owner(flow, "notify_flow_owners_on_task_status_change"), *assignee_ids],
            f"{self.actor_name} changed the status of the task {task.title} in the flow "
            f"{self._flow_name(flow)}" + (f" from {previous_status}" if previous_status else "") + f" to {task.status}",
            component_id=flow.component_id,
        )

    def flow_hold_changed(self, flow: TaskFlowV2, tasks: Iterable[TaskV2]) -> None:
        """Once per flow: the flow owner (``on_hold``) and the assignees of its tasks."""
        assignees = self._assignees(t.id for t in tasks)
        kind = NOTIFICATION_TYPE_FLOW_ON_HOLD if flow.is_on_hold else NOTIFICATION_TYPE_FLOW_RELEASED
        verb = "put on hold" if flow.is_on_hold else "released from hold"
        self._send(
            kind,
            [self._owner(flow, "notify_flow_owners_on_hold"), *(uid for ids in assignees.values() for uid in ids)],
            f"The flow {self._flow_name(flow)} was {verb} by {self.actor_name}",
            component_id=flow.component_id,
        )

    def mode_changed(self, flow: TaskFlowV2) -> None:
        self._send(
            NOTIFICATION_TYPE_FLOW_MODE_CHANGED, [self._owner(flow, "notify_flow_owners_on_mode_change")],
            f"{self.actor_name} changed the mode of the flow {self._flow_name(flow)} to {flow.mode}",
            component_id=flow.component_id,
        )

    # ── enablement ──────────────────────────────────────────────────────

    def snapshot_enabled(self, flow_ids: Iterable[int]) -> None:
        """Record the tasks' enablement before a change; ``enablement_changed``
        then notifies the tasks that flipped. Tasks created since are skipped."""
        ids = list(flow_ids)
        if not ids:
            return
        self.db.flush()
        for task_id, is_enabled in self.db.query(TaskV2.id, TaskV2.is_enabled).filter(TaskV2.flow_id.in_(ids)).all():
            self._enabled[task_id] = bool(is_enabled)

    def enablement_changed(self) -> None:
        if not self._enabled:
            return
        self.db.flush()
        tasks = self.db.query(TaskV2).filter(TaskV2.id.in_(list(self._enabled))).order_by(TaskV2.id).all()
        flipped = [t for t in tasks if bool(t.is_enabled) != self._enabled[t.id]]
        self._enabled = {}
        assignees = self._assignees(t.id for t in flipped)
        for task in flipped:
            flow = self.db.get(TaskFlowV2, task.flow_id) if task.flow_id is not None else None
            if flow is None:
                continue
            if task.is_enabled:
                kind, text = NOTIFICATION_TYPE_FLOW_TASK_ENABLED, "is now enabled"
            else:
                kind, text = NOTIFICATION_TYPE_FLOW_TASK_DISABLED, "was disabled again"
            self._send(
                kind, [self._owner(flow, "notify_flow_owners_on_task_enable"), *assignees[task.id]],
                f"The task {task.title} in the flow {self._flow_name(flow)} {text}",
                component_id=flow.component_id,
            )
