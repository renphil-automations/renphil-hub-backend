"""Permission Management wire shapes
(plan_access_control_schema_2026-08-22.md §6,
session_handoff_2026-08-24-permission-management-plan.md §5).

Separate from `app/schemas/rbac.py` on purpose — that module's own
docstring says it deliberately references neither `hub_users` nor
`role_assignments`, since role/scope DEFINITIONS (Step 2) shipped before
this surface existed. Keeping the split means that docstring stays true
rather than stale.

Same conventions as `rbac.py`: `StrictRequestModel` (extra="forbid") for
request bodies, `StrictStr` everywhere.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, StrictBool, StrictStr, field_validator, model_validator

from app.schemas.tab import StrictRequestModel


class AssignmentResponse(BaseModel):
    id: int
    user_id: int
    user_email: str
    role_id: int
    scope_id: int

    # Both nullable together only when the granter's hub_users row was later
    # deleted (ON DELETE SET NULL on granted_by_user_id) — granted_by_email
    # is the immutable snapshot that survives that, so display IT, never a
    # live lookup through granted_by_user_id, whenever it might be null
    # (handoff §7).
    granted_by_user_id: int | None = None
    granted_by_email: str | None = None

    created_at: datetime


class AssignmentListAPIResponse(BaseModel):
    data: list[AssignmentResponse] = Field(default_factory=list)


class RevocableAssignmentListAPIResponse(AssignmentListAPIResponse):
    view_as: bool = Field(
        default=False,
        description="True when computed from the View As parameters (`view_as` pairs).",
    )
    view_as_from: str | None = Field(default=None, description="The `view_as_from` audit email, echoed back under View As; null when none was sent or without `view_as` pairs.")


class AssignmentAPIResponse(BaseModel):
    data: AssignmentResponse


class CreatedAssignmentAPIResponse(AssignmentAPIResponse):
    view_as: bool = Field(
        default=False,
        description="True when the grant was authorised against the View As parameters (`view_as` pairs).",
    )
    view_as_from: str | None = Field(default=None, description="The `view_as_from` audit email, echoed back under View As; null when none was sent or without `view_as` pairs.")


class CreateAssignmentRequest(StrictRequestModel):
    """Target is identified by email, not a hub_users id — the caller
    (granter) has no reason to know the target's internal id. The server
    resolves it and 409s `target_not_provisioned` if no hub_users row
    exists yet (plan session handoff 2026-08-24 §3.2, §5.3)."""

    user_email: EmailStr
    role_id: int
    scope_id: int


class HubUserResponse(BaseModel):
    """Deliberately minimal — id, email, name only, never has_signed_in or
    anything else. This is a people-directory search, a different kind of
    exposure than role/scope names (handoff §5.4)."""

    id: int
    email: str
    name: str | None = None


class HubUserListAPIResponse(BaseModel):
    data: list[HubUserResponse] = Field(default_factory=list)


# ---------------------------------------------------------
# Admin user-management table (owner decision, 2026-09-12) — every hub_users
# row plus every role_assignments row it holds. Deliberately NOT the same
# shape as HubUserResponse above: that one is the privacy-conscious search
# picker (handoff §5.4); this is the Hub-Admin-only management surface, so
# has_signed_in is included and there is no query-length gate at all — the
# privacy boundary here is `require_hub_admin` itself (see the router).
# ---------------------------------------------------------


class HubUserAdminResponse(BaseModel):
    id: int
    email: str
    name: str | None = None
    has_signed_in: bool
    # Middleware plan §5.9. `airtable_linked`: the person has an Airtable
    # record, so their names come from Airtable and "Sync to Airtable" no
    # longer applies. `send_to_airtable`: true on, false off, null not decided.
    first_name: str | None = None
    last_name: str | None = None
    send_to_airtable: bool | None = None
    airtable_linked: bool = False
    # Soft delete (plan_admin_soft_delete_user_2026-10-19.md §3.5). The list
    # includes deleted users; the frontend shows them in their own tab.
    # `deleted_by` is the deleting admin's email (a snapshot).
    is_deleted: bool = False
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    # Every (role, scope) row this user holds directly, one row per grant —
    # never the expanded closure, same convention as AssignmentResponse
    # everywhere else on this router. Empty for the (currently: 181 of 182)
    # users who hold none. A deleted user's rows are kept (inert until Restore).
    assignments: list[AssignmentResponse] = Field(default_factory=list)


class HubUserAdminListAPIResponse(BaseModel):
    data: list[HubUserAdminResponse] = Field(default_factory=list)


class HubUserAdminAPIResponse(BaseModel):
    data: HubUserAdminResponse


# ---------------------------------------------------------
# Admin soft delete / restore previews
# (plan_admin_soft_delete_user_2026-10-19.md §3.1, §3.2, §3.5)
# ---------------------------------------------------------


class DeleteUserGrantedCounts(BaseModel):
    """Rows this user GRANTED to other people. Kept, attribution intact."""

    assignments: int
    resource_grants: int


class DeleteUserCounts(BaseModel):
    """What the user has. A soft delete KEEPS all of it (inert while they
    are deleted, live again on Restore) except `locks_held`, which the
    delete releases."""

    assignments: int
    resource_grants: int
    bookmarks: int
    locks_held: int
    notifications: int
    unread_notifications: int
    granted_by_others: DeleteUserGrantedCounts


class DeleteUserBlocker(BaseModel):
    code: str
    message: str


class _UserLifecycleBase(BaseModel):
    id: int
    email: str
    name: str | None = None
    has_signed_in: bool
    is_self: bool
    is_deleted: bool
    deleted_at: datetime | None = None
    deleted_by: str | None = None


class DeleteUserPreviewResponse(_UserLifecycleBase):
    is_hub_admin: bool
    counts: DeleteUserCounts
    # Every guard that would refuse the delete; empty means it would go through.
    blockers: list[DeleteUserBlocker] = Field(default_factory=list)


class DeleteUserPreviewAPIResponse(BaseModel):
    data: DeleteUserPreviewResponse


class RestoreUserCounts(BaseModel):
    """What comes back on Restore: every row was kept."""

    assignments: int
    resource_grants: int
    bookmarks: int
    notifications: int


class RestoreUserPreviewResponse(_UserLifecycleBase):
    # They hold the literal (Hub Admin, universal scope) pair, so a Restore
    # makes them a Hub Admin again. The dialog warns prominently.
    restores_hub_admin: bool
    counts: RestoreUserCounts
    # `not_deleted` when there is nothing to restore; empty otherwise.
    blockers: list[DeleteUserBlocker] = Field(default_factory=list)


class RestoreUserPreviewAPIResponse(BaseModel):
    data: RestoreUserPreviewResponse


class CreateHubUserRequest(StrictRequestModel):
    """Admin pre-registration of a person (owner decision, 2026-10-04). The
    main reason this exists is to let someone OUTSIDE the org email domains
    sign in: `AuthService._enforce_login_allowed` admits any email that
    already has a `hub_users` row. `name` is required (owner decision) —
    sign-in never overwrites an existing row's name, so a row created
    without one would stay nameless forever."""

    email: EmailStr
    # Middleware plan MW48: the Add user screen sends First Name and Last
    # Name (both), and the name is "First Last". `name` alone is still
    # accepted, for a client from before that screen (the backend is
    # deployed first): such a row has no First or Last Name, like one made at
    # sign-in without them.
    name: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    first_name: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    last_name: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    # "Sync to Airtable" (2-way plan D20): true = on, false = off, omitted or
    # null = not decided.
    send_to_airtable: StrictBool | None = None

    @field_validator("name", "first_name", "last_name")
    @classmethod
    def _not_blank(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        stripped = " ".join(value.split())
        if not stripped:
            raise ValueError(f"{info.field_name} must not be blank")
        return stripped

    @model_validator(mode="after")
    def _a_name(self) -> "CreateHubUserRequest":
        if (self.first_name is None) != (self.last_name is None):
            raise ValueError("first_name and last_name go together")
        if self.first_name is None and self.name is None:
            raise ValueError("first_name and last_name are required")
        return self


class UpdateHubUserRequest(StrictRequestModel):
    """An admin's edit of a person made in the Hub:
    First Name, Last Name and "Sync to Airtable". Every field optional; the
    router requires at least one. `send_to_airtable` is three-state, so an
    explicit null means "not decided"."""

    first_name: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    last_name: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    send_to_airtable: StrictBool | None = None

    @field_validator("first_name", "last_name")
    @classmethod
    def _not_blank(cls, value: str | None, info) -> str | None:
        if value is None:
            raise ValueError(f"{info.field_name} can't be cleared")
        stripped = " ".join(value.split())
        if not stripped:
            raise ValueError(f"{info.field_name} must not be blank")
        return stripped


class UpdateAssignmentRequest(StrictRequestModel):
    """Both fields optional; the router requires at least one. Whichever is
    omitted keeps the assignment's current value — the same partial-update
    convention as UpdateRoleRequest/UpdateScopeRequest in schemas/rbac.py.

    user_id is deliberately not editable here: re-pointing an assignment at
    a different PERSON is a revoke-and-grant, not an update, since it would
    also change granted_by/created_at's meaning. Only role_id and/or
    scope_id — the pairing an existing grant holds — may move."""

    role_id: int | None = None
    scope_id: int | None = None
