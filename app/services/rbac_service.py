"""Role/scope entity lifecycle
(plan_access_control_schema_2026-08-22.md §3.2, §3.4).

Split from ``rbac_graph_service`` on purpose: that module owns the RULES the
two DAGs obey, this one owns the rows' create/read/update/delete. Edge
operations live there, not here — anything touching ``parent_child_roles`` or
``parent_child_scopes`` has to go through the validator. ``create_role`` and
``create_scope`` do write edges, for their optional ``parent_ids``, but only
by calling that module's ``create_*_edge``; the rule stays in one place and
this one gains no second opinion about what a legal edge is.

v1 covers definitions only. Assignments (and the §6 delegation rule that
governs them) are a later phase.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import AirtableDesignationMappingV2
from app.db_v2.models.resource_grant import ResourceGrantV2
from app.db_v2.models.role import RoleEdgeV2, RoleV2
from app.db_v2.models.role_assignment import RoleAssignmentV2
from app.db_v2.models.scope import ORIGIN_HUB, ORIGINS, SCOPE_TYPES, ScopeEdgeV2, ScopeV2
from app.db_v2.models.user import UserV2
# `set_role_rank` was imported here to route rank edits through the validator.
# That rule is disabled (see rbac_graph_service's "DISABLED: rank changes"
# block); `depth` is now assigned directly in `update_role`.
#
# The two edge creators are imported for `create_role`/`create_scope`'s
# optional `parent_ids` only. That does not move edge OWNERSHIP into this
# module — the lock, the validation and the insert all still happen in
# rbac_graph_service; this module just calls the same front door the edge
# endpoints call, inside the create transaction.
from app.services.rbac_graph_service import (
    RbacGraphError,
    create_role_edge,
    create_scope_edge,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------
# Serialization — direct edges only, never the closure
# ---------------------------------------------------------


def _role_edge_map(db: Session) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
    """(parents_by_child, children_by_parent) for every role in one query.

    Built once per list request rather than per row: the alternative is two
    queries per role, which is the classic N+1 on a screen whose entire job
    is showing every role at once.
    """
    parents: dict[int, list[int]] = {}
    children: dict[int, list[int]] = {}
    for parent_id, child_id in db.query(
        RoleEdgeV2.parent_role_id, RoleEdgeV2.child_role_id
    ).all():
        parents.setdefault(child_id, []).append(parent_id)
        children.setdefault(parent_id, []).append(child_id)
    return parents, children


def _scope_edge_map(db: Session) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
    parents: dict[int, list[int]] = {}
    children: dict[int, list[int]] = {}
    for parent_id, child_id in db.query(
        ScopeEdgeV2.parent_scope_id, ScopeEdgeV2.child_scope_id
    ).all():
        parents.setdefault(child_id, []).append(parent_id)
        children.setdefault(parent_id, []).append(child_id)
    return parents, children


def _designation_by_role(db: Session, role_id: int | None = None) -> dict[int, str]:
    """role id -> the Designation whose mapping names it, in one query: for
    every role, or for `role_id` alone.

    The same lookup as `update_role`'s `role_name_follows_designation` guard
    (action 'role' and that role id), so `follows_designation` and the guard
    can't disagree. Old rows with action 'role' and no role name no role.
    """
    query = db.query(AirtableDesignationMappingV2.role_id, AirtableDesignationMappingV2.designation).filter(
        AirtableDesignationMappingV2.action == "role"
    )
    if role_id is None:
        query = query.filter(AirtableDesignationMappingV2.role_id.isnot(None))
    else:
        query = query.filter(AirtableDesignationMappingV2.role_id == role_id)
    return {mapped_role_id: designation for mapped_role_id, designation in query.all()}


def serialize_role(
    role: RoleV2,
    parents: dict[int, list[int]],
    children: dict[int, list[int]],
    follows_designation: str | None = None,
) -> dict:
    return {
        "id": role.id,
        "key": role.key,
        "name": role.name,
        "description": role.description,
        # Nullable and inert — kept on the wire so the rank rule can be
        # switched back on without a migration. The UI does not render it.
        "depth": role.depth,
        "is_system": bool(role.is_system),
        "is_public": bool(role.is_public),
        "parent_ids": sorted(parents.get(role.id, [])),
        "child_ids": sorted(children.get(role.id, [])),
        # The Designation naming this role (see `_designation_by_role`), else None.
        "follows_designation": follows_designation,
    }


def serialize_scope(
    scope: ScopeV2, parents: dict[int, list[int]], children: dict[int, list[int]]
) -> dict:
    return {
        "id": scope.id,
        "key": scope.key,
        "name": scope.name,
        "description": scope.description,
        "is_universal": bool(scope.is_universal),
        "is_system": bool(scope.is_system),
        "is_public": bool(scope.is_public),
        # 'cluster' / 'program' / None (a plain Scope). Set once, on create
        # (admin) or by the Airtable sync; never changed.
        "type": scope.type,
        # 'Hub' / 'Airtable' (None only on rows not yet backfilled).
        "origin": scope.origin,
        "parent_ids": sorted(parents.get(scope.id, [])),
        "child_ids": sorted(children.get(scope.id, [])),
    }


# ---------------------------------------------------------
# Roles
# ---------------------------------------------------------


def list_roles(db: Session) -> list[dict]:
    """Ordered by name.

    This used to lead with `rank` so the response read top-of-org first. That
    ordering is gone with the rule: `depth` is nullable now and usually NULL,
    and the two dialects disagree about where NULLs sort (Postgres puts them
    last on ASC, SQLite first), so leading with it would make list order
    differ between production and the test suite for no benefit — nothing
    renders it. Name alone is stable everywhere.
    """
    parents, children = _role_edge_map(db)
    designations = _designation_by_role(db)
    rows = db.query(RoleV2).order_by(RoleV2.name).all()
    return [serialize_role(r, parents, children, designations.get(r.id)) for r in rows]


def get_role(db: Session, role_id: int) -> dict | None:
    role = db.query(RoleV2).filter(RoleV2.id == role_id).first()
    if role is None:
        return None
    parents, children = _role_edge_map(db)
    return serialize_role(role, parents, children, _designation_by_role(db, role.id).get(role.id))


def _assert_role_key_free(db: Session, key: str, name: str) -> None:
    if db.query(RoleV2.id).filter(RoleV2.key == key).first():
        raise RbacGraphError("duplicate_key", f"A role with key {key!r} already exists", key=key)
    if db.query(RoleV2.id).filter(RoleV2.name == name).first():
        raise RbacGraphError(
            "duplicate_name", f"A role named {name!r} already exists", name=name
        )


def create_role(
    db: Session,
    *,
    key: str,
    name: str,
    description: str | None,
    depth: int | None = None,
    is_public: bool = False,
    parent_ids: Sequence[int] = (),
) -> dict:
    """`depth` is optional and constrains nothing (see RoleV2.depth). The UI
    does not send it; the parameter stays so the rank rule can be restored
    without changing this signature.

    `is_public` marks this row as "Any Role", the lattice's bottom (algorithm
    plan §4.4). Set here or never — it is absent from UpdateRoleRequest.

    `parent_ids` attaches the new role beneath existing ones. This is the one
    place in this module that writes edges, and it still does not own the
    rules: it delegates to ``create_role_edge``, which locks and validates
    exactly as the edge endpoint does. The point is the TRANSACTION — the row
    and its edges land together or not at all, because the caller commits once
    at the end. Doing it as create-then-edge from the client can strand an
    unattached role when the second call fails, which is precisely the mess
    the "Add role" affordance exists to avoid.

    A brand-new role has no descendants, so no parent edge here can close a
    cycle. The walk still runs — this is the shared write path, and a rule
    that only holds because of who is calling is not a rule.
    """
    _assert_role_key_free(db, key, name)

    # Checked here as well as by the partial unique index, purely so the
    # caller gets a named error instead of an IntegrityError — same split as
    # the universal-scope check in `create_scope`. The index is still the
    # thing that makes it true under concurrency.
    if is_public:
        existing_public = db.query(RoleV2).filter(RoleV2.is_public.is_(True)).first()
        if existing_public is not None:
            raise RbacGraphError(
                "public_role_exists",
                (
                    f"{existing_public.name!r} is already the public role. There "
                    f"can only be one, or \"the bottom of the lattice\" becomes "
                    f"ambiguous and every closure gains two of them."
                ),
                role_id=existing_public.id,
            )

    role = RoleV2(
        key=key,
        name=name,
        description=description,
        depth=depth,
        is_system=False,
        is_public=is_public,
        created_at=_utc_now(),
    )
    db.add(role)
    db.flush()

    # dict.fromkeys, not set(): a repeated id would otherwise hit the edge's
    # primary key on flush, and order stays deterministic for the error
    # message if one of them is invalid.
    for parent_id in dict.fromkeys(parent_ids):
        create_role_edge(db, parent_id, role.id)

    # Re-read rather than echo `parent_ids` back: what the caller gets is then
    # what the table holds, deduped and sorted by the same path a list request
    # takes. Skipped entirely in the common no-parent case.
    parents, children = _role_edge_map(db) if parent_ids else ({}, {})
    # A role created just now is in no mapping yet: `follows_designation` is None.
    return serialize_role(role, parents, children)


def update_role(
    db: Session,
    role_id: int,
    *,
    name: str | None,
    description: str | None,
    depth: int | None,
    description_provided: bool,
    depth_provided: bool = False,
    follow_designation: bool = False,
) -> dict | None:
    """`key` is not updatable — see UpdateRoleRequest's docstring.

    A role mapped from an Airtable Designation keeps its Designation's name
    (plan_airtable_middleware §4.2, MW30): a name CHANGE is refused with
    `role_name_follows_designation`, whoever asks, Hub Admins included.
    Sending the current name again is not a change (the form sends every
    field), and the description and depth stay editable. Only the sync's own
    rename passes `follow_designation=True`.

    `description_provided` / `depth_provided` distinguish "omitted, leave
    alone" from "explicitly sent as null, clear it", the same three-way the
    nav-tab `icon` field uses (schemas/tab.py). Without it there is no way to
    clear either field once set — and `depth` is nullable precisely so it can
    be cleared.
    """
    role = db.query(RoleV2).filter(RoleV2.id == role_id).first()
    if role is None:
        return None

    if name is not None and name != role.name:
        if not follow_designation:
            mapped = (
                db.query(AirtableDesignationMappingV2.designation)
                .filter(AirtableDesignationMappingV2.action == "role", AirtableDesignationMappingV2.role_id == role_id)
                .first()
            )
            if mapped is not None:
                raise RbacGraphError(
                    "role_name_follows_designation",
                    (
                        f"This role is mapped to the Designation '{mapped[0]}' in Airtable, so its name can't "
                        f"be changed here. To rename it, remove the mapping in the Airtable Sync settings first."
                    ),
                    role_id=role_id,
                    designation=mapped[0],
                )
        if db.query(RoleV2.id).filter(RoleV2.name == name, RoleV2.id != role_id).first():
            raise RbacGraphError(
                "duplicate_name", f"A role named {name!r} already exists", name=name
            )
        role.name = name

    if description_provided:
        role.description = description

    # Assigned directly. This used to route through
    # rbac_graph_service.set_role_rank, because a rank change was the one edit
    # that could invalidate existing edges (§5.3) — with the rank rule
    # disabled there is no invariant left to re-validate, and `depth` is inert
    # metadata. Restoring the rule means restoring that call here.
    if depth_provided:
        role.depth = depth

    role.updated_at = _utc_now()
    db.flush()

    parents, children = _role_edge_map(db)
    return serialize_role(role, parents, children, _designation_by_role(db, role.id).get(role.id))


def _deleted_user_assignment_count(db: Session, criterion) -> int:
    """How many of the assignments matching ``criterion`` belong to
    soft-deleted users. Those rows are kept for Restore and still block a
    role/scope delete (the FK is RESTRICT; owner, 2026-10-19, plan_admin_
    soft_delete_user §6.2), so the refusal says how many there are."""
    return (
        db.query(RoleAssignmentV2)
        .join(UserV2, UserV2.id == RoleAssignmentV2.user_id)
        .filter(criterion, UserV2.is_deleted.is_(True))
        .count()
    )


def _deleted_users_note(deleted_count: int) -> str:
    if not deleted_count:
        return ""
    noun = "belongs to a deleted user" if deleted_count == 1 else "belong to deleted users"
    return (
        f" {deleted_count} of these {noun}: restore them, remove the "
        f"assignment, then delete them again."
    )


def delete_role(db: Session, role_id: int) -> bool:
    """Refuses on a system role, one that still has assignments, or one still
    granted on a node.

    Both counts are done here rather than left to the FK's RESTRICT so the
    caller gets a count and a reason instead of an opaque IntegrityError.
    Incident EDGES are not checked — they CASCADE, which is correct: an edge
    describing a role that no longer exists is meaningless, and keeping it
    would block the delete for no benefit.

    THE TWO COUNTS ARE INDEPENDENT and a role can be blocked by either;
    clearing one does not clear the other. Assignments are checked first only
    because that check predates ``resource_grants``.
    """
    role = db.query(RoleV2).filter(RoleV2.id == role_id).first()
    if role is None:
        return False

    if role.is_system:
        raise RbacGraphError(
            "system_role",
            f"{role.name!r} is a system role and cannot be deleted",
            role_id=role_id,
        )

    assignment_count = (
        db.query(RoleAssignmentV2).filter(RoleAssignmentV2.role_id == role_id).count()
    )
    if assignment_count:
        deleted_count = _deleted_user_assignment_count(db, RoleAssignmentV2.role_id == role_id)
        raise RbacGraphError(
            "role_in_use",
            (
                f"{role.name!r} is still assigned to {assignment_count} "
                f"user/scope combination(s). Remove those assignments first."
                f"{_deleted_users_note(deleted_count)}"
            ),
            role_id=role_id,
            assignment_count=assignment_count,
            deleted_user_assignment_count=deleted_count,
        )

    # The second pre-count, and it is not optional: algorithm plan §7 gives
    # `resource_grants` the same RESTRICT discipline on `role_id` that
    # `role_assignments` has, for the same reason — deleting a role must not
    # silently revoke access. Without this, a role that is granted on a node
    # but assigned to nobody sails past the check above and is refused by the
    # FK instead, as an IntegrityError the router has no branch for: a 500,
    # from a code path that already knows exactly how to say why.
    #
    # A DISTINCT CODE from `role_in_use`, deliberately. The two failures have
    # different remedies — remove assignments from people, versus remove
    # grants from nodes — and an admin who clears every assignment and gets
    # `role_in_use` a second time with a different count has been told
    # nothing useful.
    grant_count = db.query(ResourceGrantV2).filter(ResourceGrantV2.role_id == role_id).count()
    if grant_count:
        raise RbacGraphError(
            "role_granted_on_nodes",
            (
                f"{role.name!r} is still granted on {grant_count} node(s). "
                f"Remove those grants first."
            ),
            role_id=role_id,
            grant_count=grant_count,
        )

    # A mapped role's Designation mapping goes with it (MW31): the option is
    # then unmapped, and the sync raises `designation_added` for it. The
    # foreign key CASCADEs too; deleting here as well makes it independent
    # of the dialect (SQLite enforces keys only with PRAGMA foreign_keys).
    db.query(AirtableDesignationMappingV2).filter(AirtableDesignationMappingV2.role_id == role_id).delete(
        synchronize_session=False
    )
    db.delete(role)
    db.flush()
    return True


# ---------------------------------------------------------
# Scopes
# ---------------------------------------------------------


def list_scopes(db: Session) -> list[dict]:
    """Universal scope first (it is conceptually the root), then the ordinary
    scopes by name, then the public scope last.

    The two ends bracket the list because that is what they are — the top and
    the bottom of one lattice — and sorting "Any Scope" into the A's would
    put it directly above "All Scopes" in the picker, which is the single
    worst place for it: the two names are one word apart and mean close to
    opposite things on an object grant (algorithm plan §9). Both flags are
    NOT NULL, so unlike `depth` there is no NULL-ordering divergence between
    Postgres and SQLite to worry about here.

    Roles are deliberately NOT reordered to match. `list_roles` has no
    flag-based ordering to extend, and inventing one is a UI decision the
    plan does not make.
    """
    parents, children = _scope_edge_map(db)
    rows = (
        db.query(ScopeV2)
        .order_by(ScopeV2.is_universal.desc(), ScopeV2.is_public.asc(), ScopeV2.name)
        .all()
    )
    return [serialize_scope(s, parents, children) for s in rows]


def list_linked_scope_ids(db: Session) -> list[int]:
    """Ids of every scope with an Airtable record, any type, for the
    ADMIN-ONLY GET /v2/rbac/scopes/linked-ids (the edit modal shows a linked
    scope as linked). Not in `serialize_scope`: every signed-in user reads
    that, and `linked` stays admin-only (plan_scope_types_revert §6)."""
    rows = db.query(ScopeV2.id).filter(ScopeV2.airtable_record_id.isnot(None)).order_by(ScopeV2.id).all()
    return [row[0] for row in rows]


def get_scope(db: Session, scope_id: int) -> dict | None:
    scope = db.query(ScopeV2).filter(ScopeV2.id == scope_id).first()
    if scope is None:
        return None
    parents, children = _scope_edge_map(db)
    return serialize_scope(scope, parents, children)


def create_scope(
    db: Session,
    *,
    key: str,
    name: str,
    description: str | None,
    is_universal: bool,
    is_public: bool = False,
    parent_ids: Sequence[int] = (),
    scope_type: str | None = None,
    origin: str = ORIGIN_HUB,
) -> dict:
    """`parent_ids` behaves exactly as it does in ``create_role`` — see there
    for why the edges are written in this transaction rather than by a second
    request. Passing both `is_universal` and a parent is refused by
    ``validate_scope_edge`` (§5.5), and refused whole: the caller has not
    committed yet, so the scope row goes back with the edge. `is_public` is
    barred from the edge table on the same terms, so it behaves identically.

    `is_public` marks this row as "Any Scope", the lattice's BOTTOM
    (algorithm plan §4.4) — the mirror of `is_universal`'s top, and never the
    same row as it.

    `scope_type` (None = Scope, 'cluster', 'program') is set here and never
    again (plan_scope_types_revert_2026-11-20 R2). It is written before the
    `parent_ids` edges, so the edge type rules (R10) see it. Refused
    together with `is_universal` / `is_public` (409 `scope_type_locked`).

    `origin` is server-set: 'Hub' for the admin endpoint, 'Airtable' when
    the sync creates the scope (R8). It is never on a request body."""
    if scope_type is not None and scope_type not in SCOPE_TYPES:
        raise ValueError(f"unknown scope type {scope_type!r}")
    if origin not in ORIGINS:
        raise ValueError(f"unknown scope origin {origin!r}")
    if scope_type is not None and (is_universal or is_public):
        which = "the universal scope" if is_universal else "the public scope"
        raise RbacGraphError(
            "scope_type_locked",
            f"{which.capitalize()} can't have a type: it is neither a Cluster nor a Program.",
            reason="universal" if is_universal else "public",
            key=key,
            type=scope_type,
        )

    if db.query(ScopeV2.id).filter(ScopeV2.key == key).first():
        raise RbacGraphError("duplicate_key", f"A scope with key {key!r} already exists", key=key)
    if db.query(ScopeV2.id).filter(ScopeV2.name == name).first():
        raise RbacGraphError(
            "duplicate_name", f"A scope named {name!r} already exists", name=name
        )

    # A row cannot be both ends of the lattice: the descendant walk would
    # short-circuit to every scope AND append this row to every other walk.
    # The DB carries this as a CHECK; this is here so the caller gets a
    # named error rather than an IntegrityError, same as the two below.
    if is_universal and is_public:
        raise RbacGraphError(
            "universal_and_public",
            (
                "A scope cannot be both the universal scope and the public "
                "scope. \"All Scopes\" is the top of the lattice — held in an "
                "ASSIGNMENT it covers every scope. \"Any Scope\" is the "
                "bottom — written on an OBJECT it is reachable from every "
                "scope. One row cannot be both."
            ),
            key=key,
        )

    # Checked here as well as by the partial unique index, purely so the
    # caller gets a named error instead of an IntegrityError. The index is
    # still the thing that makes it true under concurrency.
    if is_universal:
        existing = db.query(ScopeV2).filter(ScopeV2.is_universal.is_(True)).first()
        if existing is not None:
            raise RbacGraphError(
                "universal_scope_exists",
                (
                    f"{existing.name!r} is already the universal scope. There can "
                    f"only be one, or \"every scope\" becomes ambiguous."
                ),
                scope_id=existing.id,
            )

    if is_public:
        existing_public = db.query(ScopeV2).filter(ScopeV2.is_public.is_(True)).first()
        if existing_public is not None:
            raise RbacGraphError(
                "public_scope_exists",
                (
                    f"{existing_public.name!r} is already the public scope. There "
                    f"can only be one, or every closure picks up two bottoms."
                ),
                scope_id=existing_public.id,
            )

    scope = ScopeV2(
        key=key,
        name=name,
        description=description,
        is_universal=is_universal,
        is_system=False,
        is_public=is_public,
        type=scope_type,
        origin=origin,
        created_at=_utc_now(),
    )
    db.add(scope)
    db.flush()

    for parent_id in dict.fromkeys(parent_ids):
        create_scope_edge(db, parent_id, scope.id)

    parents, children = _scope_edge_map(db) if parent_ids else ({}, {})
    return serialize_scope(scope, parents, children)


def update_scope(
    db: Session,
    scope_id: int,
    *,
    name: str | None,
    description: str | None,
    description_provided: bool,
) -> dict | None:
    """Neither `key` nor `is_universal` is updatable — see
    UpdateScopeRequest's docstring for why flipping `is_universal` has no
    sane migration in either direction."""
    scope = db.query(ScopeV2).filter(ScopeV2.id == scope_id).first()
    if scope is None:
        return None

    if name is not None and name != scope.name:
        if db.query(ScopeV2.id).filter(ScopeV2.name == name, ScopeV2.id != scope_id).first():
            raise RbacGraphError(
                "duplicate_name", f"A scope named {name!r} already exists", name=name
            )
        scope.name = name

    if description_provided:
        scope.description = description

    scope.updated_at = _utc_now()
    db.flush()

    parents, children = _scope_edge_map(db)
    return serialize_scope(scope, parents, children)


def delete_scope(db: Session, scope_id: int) -> bool:
    """Same terms as delete_role. Edges cascade; assignments and grants both
    block, independently."""
    scope = db.query(ScopeV2).filter(ScopeV2.id == scope_id).first()
    if scope is None:
        return False

    if scope.is_system:
        raise RbacGraphError(
            "system_scope",
            f"{scope.name!r} is a system scope and cannot be deleted",
            scope_id=scope_id,
        )

    assignment_count = (
        db.query(RoleAssignmentV2).filter(RoleAssignmentV2.scope_id == scope_id).count()
    )
    if assignment_count:
        deleted_count = _deleted_user_assignment_count(db, RoleAssignmentV2.scope_id == scope_id)
        raise RbacGraphError(
            "scope_in_use",
            (
                f"{scope.name!r} is still assigned to {assignment_count} "
                f"user/role combination(s). Remove those assignments first."
                f"{_deleted_users_note(deleted_count)}"
            ),
            scope_id=scope_id,
            assignment_count=assignment_count,
            deleted_user_assignment_count=deleted_count,
        )

    # The grants pre-count, mirroring delete_role's — see the long note there
    # for why the FK's RESTRICT is not left to speak for itself, and why this
    # gets its own code rather than reusing `scope_in_use`.
    grant_count = db.query(ResourceGrantV2).filter(ResourceGrantV2.scope_id == scope_id).count()
    if grant_count:
        raise RbacGraphError(
            "scope_granted_on_nodes",
            (
                f"{scope.name!r} is still granted on {grant_count} node(s). "
                f"Remove those grants first."
            ),
            scope_id=scope_id,
            grant_count=grant_count,
        )

    db.delete(scope)
    db.flush()
    return True
