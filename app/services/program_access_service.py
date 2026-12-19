"""
Which programs a user holds, for the Airtable program filter
(plan_airtable_program_filter_2026-11-25.md §4.3, D1, D2, D5, A5, A6).

A user's programs are the `program` and `cluster` scopes reached by ANY of
their role assignments, with inheritance through `scope_descendants`. The
role does not matter (D1). Inheritance goes down only, so holding a program
never gives its cluster (D5).

Holding the universal scope ("All Scopes", a literal `is_universal` row) in
any role makes the user unrestricted (D2). That is NOT the same as
`is_hub_admin`: the Hub Admin JWT claim, or the hub_admin role on another
scope, gives nothing here (A6).

The public scope ("Any Scope") is in every descendant set, but its `type` is
NULL, so it never counts as a program.

Read from the database on every call, never cached (A5): gaining or losing
an assignment, or renaming a scope, applies on the next request.

Sync code on purpose: callers run it inside the `asyncio.to_thread` step that
already resolves the component bundle and access, passing that request's
`RbacClosures` (or the router's `_LazyRbacClosures`) so no second snapshot of
the scope graph is built. Called by `routers/airtable.py`
(`_resolve_airtable_read`, the own-token previews, the Agent's personal context;
`all_program_scope_names` by the editor preview, PF-4).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.db_v2.models.scope import ScopeV2
from app.helpers.airtable_program_filter import ProgramAccess, normalize_program
from app.services.rbac_graph_service import RbacClosures, held_assignments

# `scopes.type` values that name a program for this filter (D5).
PROGRAM_SCOPE_TYPES = ("program", "cluster")


def program_access_for_user(
    db: Session, hub_user_id: int | None, closures: Any = None
) -> ProgramAccess:
    """The viewer's `ProgramAccess`.

    `closures`: anything with `scope_descendants(id)` and
    `universal_scope_ids()` (a `RbacClosures`, or the router's lazy
    stand-in). Omitted, a fresh `RbacClosures` is built, only when the user
    holds at least one assignment.

    A missing user id (no `hub_users` row) holds nothing: zero programs.
    """
    if hub_user_id is None:
        return ProgramAccess()

    held_scope_ids = {scope_id for _role_id, scope_id in held_assignments(db, hub_user_id)}
    if not held_scope_ids:
        return ProgramAccess()

    graph = closures if closures is not None else RbacClosures(db)

    # D2/A6: a literal universal scope row, in any role.
    if held_scope_ids & graph.universal_scope_ids():
        return ProgramAccess(unrestricted=True)

    reachable: set[int] = set()
    for scope_id in held_scope_ids:
        reachable |= graph.scope_descendants(scope_id)
    if not reachable:
        return ProgramAccess()

    rows = (
        db.query(ScopeV2.name)
        .filter(ScopeV2.id.in_(reachable), ScopeV2.type.in_(PROGRAM_SCOPE_TYPES))
        .all()
    )
    names = frozenset(n for n in (normalize_program(row[0]) for row in rows) if n)
    return ProgramAccess(unrestricted=False, names=names)


def all_program_scope_names(db: Session) -> frozenset[str]:
    """The normalized names of EVERY program and cluster scope (D5), for the
    editor preview's "names that match no Hub program or cluster" warning
    (plan §5.3, PF-4). Not tied to any user. One query, sync, called inside
    the preview's existing `asyncio.to_thread` step, and only when the
    request body has the program filter on with a field. The scope list
    itself never leaves the server: the preview returns cell text only."""
    rows = db.query(ScopeV2.name).filter(ScopeV2.type.in_(PROGRAM_SCOPE_TYPES)).all()
    return frozenset(n for n in (normalize_program(row[0]) for row in rows) if n)
