"""Request / response schemas for flow blueprints and Task Flow components."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.view_as import VIEW_AS_FLAG_DESCRIPTION, VIEW_AS_FROM_DESCRIPTION

FlowStatus = Literal["Pending", "In Progress", "Completed", "Blocked", "Skipped"]
FlowTaskStatus = FlowStatus
FlowMode = Literal["1-person", "group", "1-per-person"]
NotificationCadence = Literal["always", "never", "on_status_change"]

_CADENCE_DESCRIPTION = (
    "When the assignees of every task of the blueprint's flows are notified of changes: `always` (detail and "
    "status changes), `on_status_change` (status changes only), `never`."
)
_MODE_DESCRIPTION = (
    "`1-person`: one flow, exactly one assignee. `group`: one flow shared by every assignee. "
    "`1-per-person`: one flow per assignee, every task assigned to them."
)


class UserSummary(BaseModel):
    id: int = Field(..., description="users.id")
    name: str | None = None
    email: str | None = None


class CategorySummary(BaseModel):
    id: int = Field(..., description="categories.id")
    name: str


class _ViewAsEcho(BaseModel):
    view_as: bool = Field(default=False, description=VIEW_AS_FLAG_DESCRIPTION)
    view_as_from: str | None = Field(default=None, description=VIEW_AS_FROM_DESCRIPTION)


# ---------------------------------------------------------
# Flow blueprints
# ---------------------------------------------------------


_CREATED_VERSION_DESCRIPTION = (
    "True when the change was saved as a new version of the blueprint, because it has flows and "
    "`apply_to_existing_flows` was false. The ids in the response are then the new version's."
)


_ON_BP_CHANGE_DESCRIPTION = (
    "Notify the owners of its flows when the blueprint changes: details, categories, tasks or prerequisites."
)
_ON_HOLD_DESCRIPTION = "Notify the owners of its flows when a flow is put on hold or released."
_ON_TASK_STATUS_CHANGE_DESCRIPTION = "Notify the owners of its flows when a task's status changes."
_ON_TASK_ENABLE_DESCRIPTION = "Notify the owners of its flows when a task is enabled or disabled again."
_ON_ASSIGNMENT_DESCRIPTION = "Notify the owners of its flows when assignees are added to or removed from a task."
_ON_MODE_CHANGE_DESCRIPTION = "Notify the owners of its flows when a flow's mode changes."
_ON_FLOW_DELETE_DESCRIPTION = "Notify the owner of a flow when the flow itself is deleted (once per flow)."
_ON_CREATE_AND_DELETE_DESCRIPTION = (
    "Notify the assignees of every task of its flows when they are assigned or unassigned, when the task is "
    "created or deleted, and (once per flow) when the flow is deleted."
)


class FlowOwnerNotificationSettings(BaseModel):
    """Whether the owners of the blueprint's flows are notified of each event."""

    notify_flow_owners_on_bp_change: bool = Field(default=True, description=_ON_BP_CHANGE_DESCRIPTION)
    notify_flow_owners_on_hold: bool = Field(default=True, description=_ON_HOLD_DESCRIPTION)
    notify_flow_owners_on_task_status_change: bool = Field(
        default=True, description=_ON_TASK_STATUS_CHANGE_DESCRIPTION
    )
    notify_flow_owners_on_task_enable: bool = Field(default=True, description=_ON_TASK_ENABLE_DESCRIPTION)
    notify_flow_owners_on_assignment: bool = Field(default=True, description=_ON_ASSIGNMENT_DESCRIPTION)
    notify_flow_owners_on_mode_change: bool = Field(default=True, description=_ON_MODE_CHANGE_DESCRIPTION)
    notify_flow_owners_on_flow_delete: bool = Field(default=True, description=_ON_FLOW_DELETE_DESCRIPTION)


class AssigneeNotificationSettings(BaseModel):
    """How the assignees of every task of the blueprint's flows are notified."""

    assignee_notification_cadence: NotificationCadence = Field(default="always", description=_CADENCE_DESCRIPTION)
    notify_assignee_on_create_and_delete: bool = Field(default=True, description=_ON_CREATE_AND_DELETE_DESCRIPTION)


class NotificationSettings(BaseModel):
    """The blueprint's notification settings, grouped by who they notify."""

    flow_owners: FlowOwnerNotificationSettings = Field(default_factory=FlowOwnerNotificationSettings)
    assignees: AssigneeNotificationSettings = Field(default_factory=AssigneeNotificationSettings)


class FlowOwnerNotificationSettingsUpdate(BaseModel):
    """Only the fields present change."""

    notify_flow_owners_on_bp_change: bool | None = Field(default=None, description=_ON_BP_CHANGE_DESCRIPTION)
    notify_flow_owners_on_hold: bool | None = Field(default=None, description=_ON_HOLD_DESCRIPTION)
    notify_flow_owners_on_task_status_change: bool | None = Field(
        default=None, description=_ON_TASK_STATUS_CHANGE_DESCRIPTION
    )
    notify_flow_owners_on_task_enable: bool | None = Field(default=None, description=_ON_TASK_ENABLE_DESCRIPTION)
    notify_flow_owners_on_assignment: bool | None = Field(default=None, description=_ON_ASSIGNMENT_DESCRIPTION)
    notify_flow_owners_on_mode_change: bool | None = Field(default=None, description=_ON_MODE_CHANGE_DESCRIPTION)
    notify_flow_owners_on_flow_delete: bool | None = Field(default=None, description=_ON_FLOW_DELETE_DESCRIPTION)


class AssigneeNotificationSettingsUpdate(BaseModel):
    """Only the fields present change."""

    assignee_notification_cadence: NotificationCadence | None = Field(
        default=None, description=_CADENCE_DESCRIPTION
    )
    notify_assignee_on_create_and_delete: bool | None = Field(
        default=None, description=_ON_CREATE_AND_DELETE_DESCRIPTION
    )


class NotificationSettingsUpdate(BaseModel):
    flow_owners: FlowOwnerNotificationSettingsUpdate | None = None
    assignees: AssigneeNotificationSettingsUpdate | None = None

    def flat(self) -> dict[str, object]:
        """The fields present, by column name."""
        values: dict[str, object] = {}
        for group in (self.flow_owners, self.assignees):
            if group is not None:
                values.update({field: getattr(group, field) for field in group.model_fields_set})
        return values


class FlowBlueprintResponse(BaseModel):
    id: int
    title: str
    description: str | None = None
    categories: list[CategorySummary] = Field(default_factory=list)
    root_blueprint_id: int = Field(..., description="The first version of the blueprint; its own id for that version.")
    based_on_blueprint_id: int | None = Field(default=None, description="The version this one was copied from.")
    version: int = Field(..., description="1, 2, 3… within the versions sharing `root_blueprint_id`.")
    notification_settings: NotificationSettings
    owner: UserSummary | None = None
    created_at: datetime | None = None
    last_updated_at: datetime | None = None
    last_updated_by: UserSummary | None = None


class BlueprintTaskResponse(BaseModel):
    id: int
    flow_blueprint_id: int
    title: str
    description: str | None = None
    categories: list[CategorySummary] = Field(default_factory=list)
    owner: UserSummary | None = None
    created_at: datetime | None = None
    last_updated_at: datetime
    last_updated_by: UserSummary | None = None
    editable_by_assignee: bool
    editable_via_webhook: bool
    prerequisite_task_ids: list[int] = Field(..., description="Blueprint tasks that must be done before this one.")
    dependent_task_ids: list[int] = Field(..., description="Blueprint tasks this one is a prerequisite of.")


class ListFlowBlueprintsResponse(BaseModel):
    success: bool = True
    blueprints: list[FlowBlueprintResponse]


class FlowBlueprintWithTasksResponse(BaseModel):
    success: bool = True
    blueprint: FlowBlueprintResponse
    tasks: list[BlueprintTaskResponse]


class UpdateFlowBlueprintResponse(FlowBlueprintWithTasksResponse):
    created_version: bool = Field(..., description=_CREATED_VERSION_DESCRIPTION)


class CreatedBlueprintTaskResponse(BlueprintTaskResponse):
    key: str = Field(..., description="The task's `key` from the request.")


class CreateFlowBlueprintResponse(FlowBlueprintWithTasksResponse):
    tasks: list[CreatedBlueprintTaskResponse]


class _BlueprintTaskFields(BaseModel):
    description: str | None = None
    category_ids: list[int] = Field(
        default_factory=list, description="categories.id; each must be one of the blueprint's categories."
    )
    editable_by_assignee: bool = True
    editable_via_webhook: bool = False


class NewBlueprintTaskItem(_BlueprintTaskFields):
    key: str = Field(..., min_length=1, description="Request-local id, referenced by `prerequisite_keys`.")
    title: str = Field(..., min_length=1)
    prerequisite_keys: list[str] = Field(
        default_factory=list, description="`key`s of the tasks in this request that must be done before this one."
    )


class CreateFlowBlueprintRequest(BaseModel):
    title: str = Field(..., min_length=1)
    description: str | None = None
    category_ids: list[int] = Field(default_factory=list, description="categories.id")
    notification_settings: NotificationSettings = Field(
        default_factory=NotificationSettings, description="Omitted groups or fields take their defaults."
    )
    tasks: list[NewBlueprintTaskItem] = Field(default_factory=list)


class UpdateFlowBlueprintRequest(BaseModel):
    """Partial update: only the fields present in the body change."""

    title: str | None = Field(default=None, min_length=1)
    description: str | None = None
    category_ids: list[int] | None = Field(
        default=None, description="Replaces the categories; removed ones are also removed from its tasks."
    )
    notification_settings: NotificationSettingsUpdate | None = Field(
        default=None, description="Only the settings present change."
    )


class BlueprintFlowCountResponse(BaseModel):
    success: bool = True
    flow_blueprint_id: int
    flow_count: int = Field(
        ...,
        description="Flows created from this blueprint version, in every component. When > 0, an edit with "
        "`apply_to_existing_flows=false` creates a new version.",
    )


class ListBlueprintTasksResponse(BaseModel):
    success: bool = True
    flow_blueprint_id: int
    tasks: list[BlueprintTaskResponse]


class CreateBlueprintTaskRequest(_BlueprintTaskFields):
    flow_blueprint_id: int
    title: str = Field(..., min_length=1)
    prerequisite_task_ids: list[int] = Field(
        default_factory=list, description="Blueprint tasks (same blueprint) that must be done before this one."
    )
    dependent_task_ids: list[int] = Field(
        default_factory=list, description="Blueprint tasks (same blueprint) this one becomes a prerequisite of."
    )


class UpdateBlueprintTaskRequest(BaseModel):
    """Partial update: only the fields present in the body change. The two
    id lists replace the task's current ones."""

    title: str | None = Field(default=None, min_length=1)
    description: str | None = None
    category_ids: list[int] | None = Field(
        default=None, description="Replaces the categories; each must be one of the blueprint's categories."
    )
    editable_by_assignee: bool | None = None
    editable_via_webhook: bool | None = None
    prerequisite_task_ids: list[int] | None = Field(default=None, description="Replaces the prerequisites.")
    dependent_task_ids: list[int] | None = Field(default=None, description="Replaces the dependents.")


class BlueprintTaskMutationResponse(BaseModel):
    success: bool = True
    task: BlueprintTaskResponse
    created_version: bool = Field(..., description=_CREATED_VERSION_DESCRIPTION)


class DeleteBlueprintTaskResponse(BaseModel):
    success: bool = True
    deleted_id: int = Field(..., description="The deleted blueprint task; the new version's copy when one was created.")
    flow_blueprint_id: int
    created_version: bool = Field(..., description=_CREATED_VERSION_DESCRIPTION)


class DeleteResponse(BaseModel):
    success: bool = True
    deleted_id: int


# ---------------------------------------------------------
# Flows
# ---------------------------------------------------------


class FlowTaskResponse(BaseModel):
    id: int
    flow_id: int
    blueprint_task_id: int | None = None
    title: str
    description: str | None = None
    categories: list[CategorySummary] = Field(default_factory=list, description="The blueprint task's categories.")
    status: FlowTaskStatus
    is_on_hold: bool
    owner: UserSummary | None = None
    assignees: list[UserSummary]
    prerequisite_task_ids: list[int]
    is_enabled: bool = Field(
        ..., description="Every direct or indirect prerequisite is Completed or Skipped; only then can the status change."
    )
    created_at: datetime
    last_updated_at: datetime
    last_updated_by: UserSummary | None = None
    status_last_updated_at: datetime
    status_last_updated_by: UserSummary | None = None
    editable_by_assignee: bool
    editable_via_webhook: bool
    is_assignee: bool
    can_edit_status: bool = Field(
        ...,
        description="The caller may change the status: a manager of the flow, or an assignee while "
        "`editable_by_assignee` is true. `is_enabled` and `is_on_hold` are separate conditions.",
    )
    can_skip: bool = Field(..., description="The caller may set `Skipped`; same as `can_edit_status`.")


class FlowResponse(BaseModel):
    """``status`` is computed from the tasks; it can't be set directly."""

    id: int
    flow_blueprint_id: int
    flow_blueprint_title: str | None = None
    flow_blueprint_version: int | None = Field(default=None, description="The blueprint version the flow runs.")
    categories: list[CategorySummary] = Field(default_factory=list, description="The flow blueprint's categories.")
    component_id: int
    status: FlowStatus
    mode: FlowMode
    is_on_hold: bool
    owner: UserSummary | None = None
    assignees: list[UserSummary]
    created_at: datetime
    last_updated_at: datetime
    last_updated_by: UserSummary | None = None
    status_last_updated_at: datetime | None = None
    status_last_updated_by: UserSummary | None = None
    is_owner: bool
    is_assignee: bool
    can_manage: bool = Field(..., description="Flow owner, editor of the Task Flow, or Admin on All Scopes.")
    tasks: list[FlowTaskResponse]


class ListFlowsResponse(_ViewAsEcho):
    success: bool = True
    component_id: int
    can_view_all_flows: bool = Field(
        ..., description="Editor of the component (or Admin on All Scopes): every flow is returned."
    )
    flows: list[FlowResponse]


class FlowTaskItem(BaseModel):
    blueprint_task_id: int
    status: FlowTaskStatus = "Pending"
    assignee_ids: list[int] = Field(default_factory=list, description="users.id of the task's assignees.")


class CreateFlowRequest(BaseModel):
    component_id: int = Field(..., description="The Task Flow component's id.")
    flow_blueprint_id: int
    mode: FlowMode = Field(default="1-person", description=_MODE_DESCRIPTION)
    is_on_hold: bool = False
    assignees: list[int] = Field(default_factory=list, description="users.id of the flow's assignees.")
    tasks: list[FlowTaskItem] = Field(
        default_factory=list, description="Per blueprint task settings; omitted blueprint tasks use the defaults."
    )


class UpdateFlowRequest(BaseModel):
    """Partial update: only the fields present in the body change."""

    assignees: list[int] | None = Field(default=None, description="Replaces the flow's assignees (users.id).")
    mode: FlowMode | None = Field(default=None, description="Becomes 1-person only with a single assignee.")
    is_on_hold: bool | None = None


class FlowsMutationResponse(_ViewAsEcho):
    success: bool = True
    flows: list[FlowResponse] = Field(
        ..., description="The created/updated flow(s): one per assignee for 1-per-person, the updated flow first."
    )


class ListFlowTasksResponse(_ViewAsEcho):
    success: bool = True
    flow_id: int
    flow_status: FlowStatus
    tasks: list[FlowTaskResponse]


class UpdateFlowTaskRequest(BaseModel):
    """Partial update: only the fields present in the body change."""

    assignees: list[int] | None = Field(default=None, description="Replaces the task's assignees (users.id).")
    status: FlowTaskStatus | None = None


class FlowTaskMutationResponse(_ViewAsEcho):
    success: bool = True
    task: FlowTaskResponse
    flow: FlowResponse


class DeleteFlowResponse(_ViewAsEcho):
    success: bool = True
    deleted_id: int


class DeleteFlowsRequest(BaseModel):
    flow_ids: list[int] = Field(..., min_length=1, description="Flows of this component to delete.")


class DeleteFlowsResponse(_ViewAsEcho):
    success: bool = True
    component_id: int
    deleted_ids: list[int]


# ---------------------------------------------------------
# Categories
# ---------------------------------------------------------


class CategoryResponse(BaseModel):
    id: int
    name: str
    description: str | None = None
    created_by: UserSummary | None = None
    created_at: datetime
    can_delete: bool = Field(..., description="The caller created it or is an Admin on All Scopes.")


class ListCategoriesResponse(BaseModel):
    success: bool = True
    categories: list[CategoryResponse]


class CreateCategoryRequest(BaseModel):
    name: str = Field(..., min_length=1, description="Unique, case-insensitive.")
    description: str | None = None


class CategoryMutationResponse(BaseModel):
    success: bool = True
    category: CategoryResponse


class DeleteCategoriesRequest(BaseModel):
    category_ids: list[int] = Field(..., min_length=1)


class DeleteCategoriesResponse(BaseModel):
    success: bool = True
    deleted_ids: list[int]


class AssignCategoriesRequest(BaseModel):
    category_ids: list[int] = Field(..., min_length=1, description="Already assigned ones are ignored.")


class BlueprintCategoriesResponse(BaseModel):
    success: bool = True
    flow_blueprint_id: int
    categories: list[CategorySummary]
    created_version: bool = Field(..., description=_CREATED_VERSION_DESCRIPTION)


class BlueprintTaskCategoriesResponse(BaseModel):
    success: bool = True
    task_id: int
    flow_blueprint_id: int
    categories: list[CategorySummary]
    created_version: bool = Field(..., description=_CREATED_VERSION_DESCRIPTION)
