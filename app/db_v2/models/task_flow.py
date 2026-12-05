"""Task Flow tables — flow blueprints and the flows instantiated from them.

* ``flow_blueprints`` — a reusable flow template, not tied to any component.
  Its versions share ``root_blueprint_id`` (the first version, which points
  to itself) and are numbered by ``version``; ``based_on_blueprint_id`` is
  the version a version was copied from.
* ``blueprint_tasks`` — the template's tasks (``flow_blueprint_id``).
* ``blueprint_task_prerequisites`` — one row per edge: ``prerequisite_task_id``
  must be done before ``task_id``. The edges of a blueprint never form a cycle.
* ``task_flows`` — a flow instance, living in a ``task_flow`` component.
  Its tasks are ``tasks`` rows with ``flow_id`` / ``blueprint_task_id`` set
  (see ``task.py``), with their own edges in ``task_prerequisites``.
* ``flow_assignee_relationship`` — one row per (flow, assignee).

Categories of blueprints and blueprint tasks: ``category.py``.

No ORM ``relationship()`` — same rule as every other ``db_v2`` model.
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Identity, Integer, String, Text, func, text

from app.db_v2.database import BaseV2


class FlowBlueprintV2(BaseV2):
    __tablename__ = "flow_blueprints"

    id = Column(Integer, Identity(always=True), primary_key=True)
    title = Column(Text, nullable=False)
    description = Column(Text, nullable=True)
    owner_id = Column(Integer, ForeignKey("users.id", name="owner_id_constraint"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True, server_default=func.now())
    last_updated_at = Column(DateTime(timezone=True), nullable=True, server_default=func.now())
    last_updated_by = Column(Integer, ForeignKey("users.id", name="last_updated_by_constraint"), nullable=True)
    # Set right after the insert; NULL only on rows created before versions.
    root_blueprint_id = Column(
        Integer, ForeignKey("flow_blueprints.id", name="root_blueprint_id_constraint"), nullable=True
    )
    based_on_blueprint_id = Column(
        Integer, ForeignKey("flow_blueprints.id", name="based_on_blueprint_id_constraint"), nullable=True
    )
    version = Column(Integer, nullable=False, default=1, server_default=text("1"))
    # Whether the owners of its flows are notified of these events.
    notify_flow_owners_on_bp_change = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    notify_flow_owners_on_hold = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    notify_flow_owners_on_task_status_change = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    notify_flow_owners_on_task_enable = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    notify_flow_owners_on_assignment = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    notify_flow_owners_on_mode_change = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    notify_flow_owners_on_flow_delete = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    # The assignee notification settings shared by every task of its flows.
    assignee_notification_cadence = Column(
        String, nullable=False, default="always", server_default=text("'always'")
    )
    notify_assignee_on_create_and_delete = Column(Boolean, nullable=False, default=True, server_default=text("true"))


class BlueprintTaskV2(BaseV2):
    __tablename__ = "blueprint_tasks"

    id = Column(Integer, Identity(always=True), primary_key=True)
    title = Column(Text, nullable=False)
    description = Column(Text, nullable=True)
    owner_id = Column(Integer, ForeignKey("users.id", name="owner_id_constraint"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=True, server_default=func.now())
    last_updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_updated_by = Column(Integer, ForeignKey("users.id", name="last_updated_by_constraint"), nullable=True)
    editable_by_assignee = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    editable_via_webhook = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    flow_blueprint_id = Column(
        Integer, ForeignKey("flow_blueprints.id", name="flow_blueprint_id_constraint"), nullable=False
    )


class BlueprintTaskPrerequisiteV2(BaseV2):
    """``prerequisite_task_id`` must be done before ``task_id``."""

    __tablename__ = "blueprint_task_prerequisites"

    id = Column(Integer, Identity(always=True), primary_key=True)
    task_id = Column(Integer, ForeignKey("blueprint_tasks.id", name="task_id_constraint"), nullable=False)
    prerequisite_task_id = Column(
        Integer, ForeignKey("blueprint_tasks.id", name="prerequisite_task_id_constraint"), nullable=False
    )


class TaskFlowV2(BaseV2):
    __tablename__ = "task_flows"

    id = Column(Integer, Identity(always=True), primary_key=True)
    # 'Pending' | 'In Progress' | 'Completed' | 'Blocked' | 'Skipped'
    status = Column(String, nullable=False)
    flow_blueprint_id = Column(
        Integer, ForeignKey("flow_blueprints.id", name="flow_blueprint_id_constraint"), nullable=False
    )
    owner_id = Column(Integer, ForeignKey("users.id", name="owner_id_constraint"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_updated_by = Column(Integer, ForeignKey("users.id", name="last_updated_by_constraint"), nullable=True)
    component_id = Column(Integer, ForeignKey("components.id", name="component_id_constraint"), nullable=False)
    is_on_hold = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    status_last_updated_at = Column(DateTime(timezone=True), nullable=True, server_default=func.now())
    status_last_updated_by = Column(
        Integer, ForeignKey("users.id", name="status_last_updated_by_constraint"), nullable=True
    )
    # '1-person' | 'group' | '1-per-person'
    mode = Column(String, nullable=False, default="1-person", server_default=text("'1-person'"))


class FlowAssigneeV2(BaseV2):
    """One (flow, assignee) link."""

    __tablename__ = "flow_assignee_relationship"

    id = Column(Integer, Identity(always=True), primary_key=True)
    flow_id = Column(Integer, ForeignKey("task_flows.id", name="flow_id_constraint"), nullable=False)
    assignee_id = Column(Integer, ForeignKey("users.id", name="assignee_id_constraint"), nullable=False)
