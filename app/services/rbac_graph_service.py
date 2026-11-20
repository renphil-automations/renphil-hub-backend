"""Role/scope graph validation
(plan_access_control_schema_2026-08-22.md §5).

Owns every rule the two DAGs obey that a per-row CHECK constraint cannot
express. The models carry the per-row half (no self-edge, no duplicate edge,
at most one universal scope); everything spanning more than one row lives
here, and nothing may write ``parent_child_roles`` / ``parent_child_scopes``
without going through this module.

THE TWO GRAPHS ARE NOW SYMMETRIC. Both enforce acyclicity the same way: a
real descendant walk (§5.4) under a transaction-scoped advisory lock (§5.6),
because two concurrent inserts can each be individually acyclic yet jointly
form a cycle.

THAT IS A CHANGE, and the reason the rank code below is commented out rather
than deleted. The role graph used to get acyclicity for free from
``parent.rank < child.rank`` (§5.2): every path strictly increased rank, so
none could return to its origin, so the role graph needed neither a cycle
walk nor a lock — §5.6 says so explicitly. The rank rule has been DISABLED by
requirement (``rank`` is now ``depth``, nullable, and constrains nothing), so
that immunity is gone and the role graph needs exactly what the scope graph
always needed. Every commented-out block below is kept verbatim so the rule
can be switched back on; if it is, the role-side cycle walk and lock become
redundant again but stay correct, so they can be left in place.

Delegation (§6) is deliberately absent: it governs ASSIGNMENTS, and the
first cut of Access Management is role/scope definitions only, with every
write gated to Hub Admin. The closure helpers below are what it will be
built from when the assignments surface lands.

WHY ``effective_pairs`` LIVES HERE, given the paragraph above says this
module does not own assignments. It reads ``role_assignments``, but it is
not a rule ABOUT assignments — it is the closures' own expansion, and the
per-row pairing it protects is a property of how the two closures compose,
not of who may write a row. Putting it here is what lets the delegation
rule, and the read-time visibility fold that comes next
(plan_access_control_algorithm_2026-08-27.md §8.1), share one
``RbacClosures`` snapshot instead of each rebuilding the adjacency. The
module still writes nothing outside ``parent_child_roles`` /
``parent_child_scopes``; the assignments table is read-only from here.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import NamedTuple

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db_v2.models.role import RoleEdgeV2, RoleV2
from app.db_v2.models.role_assignment import RoleAssignmentV2
from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2
from app.db_v2.models.user import UserV2

# Distinct constants so the two graphs never serialize against each other.
# Arbitrary, but must stay stable — the lock is only meaningful if every
# writer picks the same number. No transaction ever takes both, so there is
# no lock-ordering deadlock to reason about.
ROLE_GRAPH_LOCK_KEY = 0x5242_4143_0001
SCOPE_GRAPH_LOCK_KEY = 0x5242_4143_0002


class RbacGraphError(Exception):
    """A graph rule was violated. ``code`` is the machine-readable tag the
    router turns into a 409 body — these errors ARE the product of the admin
    API, since hand-building a role graph is mostly a conversation with the
    validator."""

    def __init__(self, code: str, message: str, **details: object) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------
# Advisory locking
# ---------------------------------------------------------


def _lock_graph(db: Session, key: int) -> None:
    """Take a transaction-scoped advisory lock (§5.6).

    No-op on any non-PostgreSQL dialect. ``pg_advisory_xact_lock`` does not
    exist on SQLite, which is what tests/ runs against; the tests are
    single-threaded so there is nothing to serialize there anyway.
    """
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def lock_role_graph(db: Session) -> None:
    """Serialize role-edge writers for the rest of the transaction (§5.6).

    Required now that the rank rule is disabled. §5.6 originally exempted
    this graph on the grounds that rank ordering is a per-edge property, so
    no combination of individually-valid inserts could produce a cycle — true
    while ranks were enforced, and false the moment they stopped being. With
    the rule off, A->B and B->A can pass validation independently and commit
    a two-node cycle, exactly the scope-graph hazard.

    Must be called BEFORE ``validate_role_edge``, in the same transaction as
    the insert.
    """
    _lock_graph(db, ROLE_GRAPH_LOCK_KEY)


def lock_scope_graph(db: Session) -> None:
    """Serialize scope-edge writers for the rest of the transaction (§5.6).

    Must be called BEFORE ``validate_scope_edge``, in the same transaction as
    the insert — validating without it is a time-of-check/time-of-use hole:
    A->B and B->A can pass independently and commit a two-node cycle.
    """
    _lock_graph(db, SCOPE_GRAPH_LOCK_KEY)


# ---------------------------------------------------------
# Closures — both include the starting node
# ---------------------------------------------------------


def _walk_edges(start_id: int, edges: list[tuple[int, int]]) -> set[int]:
    """Breadth-first reachability over ``(from, to)`` pairs. The caller has
    already loaded the whole edge table: both graphs are tens of rows, so one
    round trip beats N, and the walk is also what runs inside the advisory
    lock where round trips are most expensive.

    Takes no Session — it never had a use for one, and dropping it is what
    lets ``RbacClosures`` walk the same edge list repeatedly without touching
    the database again."""
    adjacency: dict[int, list[int]] = {}
    for src, dst in edges:
        adjacency.setdefault(src, []).append(dst)

    seen = {start_id}
    frontier = [start_id]
    while frontier:
        current = frontier.pop()
        for nxt in adjacency.get(current, ()):
            if nxt not in seen:
                seen.add(nxt)
                frontier.append(nxt)
    return seen


def _role_edge_pairs(db: Session) -> list[tuple[int, int]]:
    return [
        (row[0], row[1])
        for row in db.query(RoleEdgeV2.parent_role_id, RoleEdgeV2.child_role_id).all()
    ]


def _scope_edge_pairs(db: Session) -> list[tuple[int, int]]:
    return [
        (row[0], row[1])
        for row in db.query(ScopeEdgeV2.parent_scope_id, ScopeEdgeV2.child_scope_id).all()
    ]


class RbacClosures:
    """Both DAGs and both ⊥ rows, loaded ONCE, with memoized walks
    (algorithm plan §8.2).

    Every closure helper below is a one-shot wrapper around an instance of
    this, so the ordinary call shape is unchanged. The class exists for the
    callers that need MANY closures from one consistent snapshot —
    ``held_closures`` / ``effective_pairs`` expand one closure per assignment
    row, and ``can_delegate`` walks the granter's rows the same way.

    THE COST THIS EXISTS TO AVOID, quoted because it is the thing that makes
    the read-time visibility path unusable if it is copied: the free
    functions rescan the WHOLE of ``parent_child_roles`` (and
    ``parent_child_scopes``) on every single call. ``can_delegate`` used to
    call both inside a loop over the granter's assignments, and
    ``list_revocable`` calls ``can_delegate`` once per assignment row in the
    org — O(rows × assignments) full table scans. Harmless at today's volumes
    (both graphs are tens of rows), lethal the moment the per-request
    visibility fold starts asking the same questions per node.

    A snapshot is exactly as stale as the transaction that built it. Build
    one per request, never cache one across requests: an edge added in
    between would not be seen, and this is an authorization input.
    """

    def __init__(self, db: Session) -> None:
        self._role_edges = _role_edge_pairs(db)
        self._scope_edges = _scope_edge_pairs(db)
        self._role_edges_up = [(c, p) for p, c in self._role_edges]
        self._scope_edges_up = [(c, p) for p, c in self._scope_edges]

        # Both ⊥ ids are held as SETS rather than as a single id or None.
        # What keeps them to one row each is the partial unique index, and
        # this code should not independently assume what the index already
        # guarantees — unioning a set of any size is the same operation, so
        # the defensive shape costs nothing and cannot go wrong if a second
        # row ever appears through some path nobody anticipated.
        self._public_role_ids: set[int] = {
            row[0] for row in db.query(RoleV2.id).filter(RoleV2.is_public.is_(True)).all()
        }

        # One pass over `scopes` for all three sets rather than three
        # queries: the universal short-circuit needs every id, the ordinary
        # branch needs the ⊥ ids, and both branches need to know whether the
        # starting id exists at all.
        self._all_scope_ids: set[int] = set()
        self._universal_scope_ids: set[int] = set()
        self._public_scope_ids: set[int] = set()
        for scope_id, is_universal, is_public in db.query(
            ScopeV2.id, ScopeV2.is_universal, ScopeV2.is_public
        ).all():
            self._all_scope_ids.add(scope_id)
            if is_universal:
                self._universal_scope_ids.add(scope_id)
            if is_public:
                self._public_scope_ids.add(scope_id)

        self._role_descendant_cache: dict[int, set[int]] = {}
        self._scope_descendant_cache: dict[int, set[int]] = {}

    # -- descendants ----------------------------------------------

    def role_descendants(self, role_id: int) -> set[int]:
        """See the module-level ``role_descendants``."""
        cached = self._role_descendant_cache.get(role_id)
        if cached is None:
            cached = _walk_edges(role_id, self._role_edges) | self._public_role_ids
            self._role_descendant_cache[role_id] = cached
        # A copy, so a caller mutating the result cannot corrupt the cache
        # for the next one. These sets are tens of ids.
        return set(cached)

    def scope_descendants(self, scope_id: int) -> set[int]:
        """See the module-level ``scope_descendants``."""
        cached = self._scope_descendant_cache.get(scope_id)
        if cached is None:
            if scope_id not in self._all_scope_ids:
                cached = set()
            elif scope_id in self._universal_scope_ids:
                cached = set(self._all_scope_ids)
            else:
                cached = _walk_edges(scope_id, self._scope_edges) | self._public_scope_ids
            self._scope_descendant_cache[scope_id] = cached
        return set(cached)

    # -- the universal scope(s), already loaded by __init__ -----------

    def universal_scope_ids(self) -> set[int]:
        """The ``is_universal`` scope ids this snapshot loaded — a copy, so
        a caller cannot mutate the snapshot. Exposed so
        ``hub_admin_target_ids`` can skip its own ``scopes`` query when a
        request already holds a snapshot (moderation plan 2m: the mention
        directory is a per-keystroke path and every round trip counts)."""
        return set(self._universal_scope_ids)

    # -- ancestors: no cache, no ⊥ (see the free functions) --------

    def role_ancestors(self, role_id: int) -> set[int]:
        return _walk_edges(role_id, self._role_edges_up)

    def scope_ancestors(self, scope_id: int) -> set[int]:
        return _walk_edges(scope_id, self._scope_edges_up)


def role_descendants(db: Session, role_id: int) -> set[int]:
    """Every role whose access ``role_id`` inherits, INCLUDING itself.

    Self-inclusion is the convention both closures share (§2.4): a grant on
    (Program Lead, A) is satisfied by holding exactly that. Callers wanting
    "strictly beneath me" — the delegation rule (§6.1) is the one that does —
    must subtract the starting id themselves.

    The PUBLIC role — "Any Role", the lattice's bottom — is unioned in
    unconditionally (algorithm plan §4.4), because every role implicitly
    inherits it. Unlike the universal scope's short-circuit this is an
    addition, not a replacement: the walk still runs and its result still
    matters.

    Deliberately does NOT validate that ``role_id`` exists, which is the
    behaviour it has always had — ``validate_role_edge`` looks roles up
    separately via ``_get_role`` and wants its own error message. An unknown
    id therefore returns ``{that id} | {public}`` rather than empty. The
    scope side does validate, because it has to read ``is_universal``
    anyway; the asymmetry predates this change.
    """
    return RbacClosures(db).role_descendants(role_id)


def role_ancestors(db: Session, role_id: int) -> set[int]:
    """Every role that inherits ``role_id``'s access, including itself.

    No ⊥ here, and the asymmetry is the same one ``scope_ancestors``
    documents: everything inherits the public role, so nothing meaningful is
    gained by walking UP from an arbitrary role into it, and this direction
    must never be used to answer "is X covered by Y" — that is a descendants
    question. ``role_ancestors(public_role)`` would be every role, but the
    public role is barred from the edge table, so the walk cannot reach it.
    """
    return RbacClosures(db).role_ancestors(role_id)


def scope_descendants(db: Session, scope_id: int) -> set[int]:
    """Every scope covered by holding ``scope_id``, including itself.

    A universal scope short-circuits to EVERY scope row rather than reading
    ``parent_child_scopes`` (§3.4). That is the whole point of the flag: a scope
    created tomorrow is inside "All Scopes" without anyone remembering to
    add an edge. §5.5 keeps a universal scope out of ``parent_child_scopes``
    entirely, so there is no path where both branches could disagree.

    The PUBLIC scope — "Any Scope", the bottom — is unioned into the
    ordinary branch unconditionally (algorithm plan §4.4). The universal
    branch needs no special case: "every scope row" already contains it, and
    the CHECK on ``scopes`` makes sure no single row is both ends at once.
    """
    return RbacClosures(db).scope_descendants(scope_id)


def scope_ancestors(db: Session, scope_id: int) -> set[int]:
    """Every scope containing ``scope_id``, including itself.

    Note the asymmetry with ``scope_descendants``: a universal scope contains
    everything, but nothing contains it, so it is NOT added here. Walking up
    from an ordinary scope will never reach it — it holds no edges — which is
    exactly right. It also means this must never be used to answer "is X
    covered by Y"; that is a descendants question.

    The public scope gets the mirror treatment for the mirror reason: every
    scope contains it, so it is not an ANCESTOR of anything and is not
    unioned in here. It holds no edges either, so the walk cannot wander
    into it.
    """
    return RbacClosures(db).scope_ancestors(scope_id)


# ---------------------------------------------------------
# Effective access — §4.1, expanded PER ASSIGNMENT ROW
# ---------------------------------------------------------


class HeldClosure(NamedTuple):
    """One ``role_assignments`` row with both of its closures expanded.

    ``role_id`` / ``scope_id`` are the row's own ids, kept alongside the
    expansions because the delegation rule needs them: "strictly beneath the
    role I hold" cannot be answered once the held role has been absorbed
    into a set with everything below it.
    """

    role_id: int
    scope_id: int
    role_ids: set[int]
    scope_ids: set[int]


def held_assignments(db: Session, hub_user_id: int) -> list[tuple[int, int]]:
    """The user's raw ``(role_id, scope_id)`` assignment ROWS.

    One query, one place, so every consumer of "what does this user hold"
    starts from the same rows.
    """
    return [
        (row[0], row[1])
        for row in db.query(RoleAssignmentV2.role_id, RoleAssignmentV2.scope_id)
        .filter(RoleAssignmentV2.user_id == hub_user_id)
        .all()
    ]


def held_closures(
    db: Session, hub_user_id: int, *, closures: RbacClosures | None = None
) -> list[HeldClosure]:
    """Every assignment row the user holds, each with its two closures.

    THIS IS THE PRIMITIVE, and everything about effective access is built on
    it precisely so the pairing stays intact one level down. Returning a
    LIST OF ROWS rather than a flat set is the whole point: the moment the
    rows are merged, which role went with which scope is gone, and no
    consumer can recover it.

    Pass ``closures`` to share one snapshot across several calls; omitted, a
    fresh one is built (one load of each edge table, not one per row).
    """
    graph = closures if closures is not None else RbacClosures(db)
    return [
        HeldClosure(
            role_id=role_id,
            scope_id=scope_id,
            role_ids=graph.role_descendants(role_id),
            scope_ids=graph.scope_descendants(scope_id),
        )
        for role_id, scope_id in held_assignments(db, hub_user_id)
    ]


def effective_pairs(
    db: Session, hub_user_id: int, *, closures: RbacClosures | None = None
) -> set[tuple[int, int]]:
    """§4.1's ``effective(U)`` — every ``(role, scope)`` pair the user's
    assignments reach::

        effective(U) = ⋃ over each of U's assignment ROWS (R, S):
                           role_descendants*(R) × scope_descendants*(S)

    PER ROW, NEVER THE UNION OF ROLES CROSSED WITH THE UNION OF SCOPES. This
    is the pairing bug ``role_assignments`` exists to prevent, and it is the
    easier version to write, which is why it is now restated in five places:
    ``role_assignment.py``'s module docstring, schema plan §6.2,
    ``rbac_delegation_service``'s module docstring, algorithm plan §4.1, and
    here. The cross-product is taken INSIDE the loop, over one row's two
    closures; the union across rows happens after. Alice holding
    (Program Lead, A) and (Program Member, B) must never yield
    (Program Lead, B).

    WHAT THIS IS AND IS NOT USABLE FOR. It answers "does the user hold a
    pair at or above this stored grant?" — §4.2's match direction, and the
    read path in §8.1. It CANNOT answer the delegation question, and
    ``can_delegate`` deliberately does not call it: §6.1 needs the target
    role to be a PROPER descendant of a held role, and properness is a
    per-row fact that flattening has already destroyed. A user holding
    exactly (Program Lead, A) has (Program Lead, A) in this set, yet may not
    grant it. ``can_delegate`` uses ``held_closures`` instead, one level
    down, sharing this function's snapshot and its walks.
    """
    pairs: set[tuple[int, int]] = set()
    for held in held_closures(db, hub_user_id, closures=closures):
        for role_id in held.role_ids:
            for scope_id in held.scope_ids:
                pairs.add((role_id, scope_id))
    return pairs


def audience_user_ids(
    db: Session,
    pairs: set[tuple[int, int]],
    *,
    closures: RbacClosures | None = None,
) -> set[int]:
    """Every ``hub_users`` id whose assignments reach AT LEAST ONE of the
    object ``pairs`` — ``audience_count``'s loop, generalised from one pair
    to a set and returning the ids instead of ``len()``
    (plan_thread_moderation_2026-09-18.md §5.9, M9).

    THE REVERSE OF ``effective_pairs``. That function starts from one user
    and expands every assignment row into the pairs they reach; this starts
    from a set of fixed OBJECT pairs and asks which ``role_assignments`` ROWS
    reach any of them — §4.2's match direction, run in the audience
    direction instead of the seed direction:

        a held row (R_h, S_h) reaches the object pair (r, s)
        iff r in role_descendants(R_h) and s in scope_descendants(S_h)

    which is exactly ``grants_matching_pairs``'s per-row membership test.
    The two directions MUST agree — ``u ∈ audience_user_ids({p})`` ⟺
    ``p ∈ effective_pairs(u)`` — and ``tests/test_thread_mentions_scoping.py``'s
    property test pins that over random org shapes, because the mention
    directory now depends on this loop answering the same question the
    read-time fold answers for the caller.

    WHY A SET OF PAIRS AND NOT ONE CALL PER PAIR. A node's root path
    carries a bag of grants (§7), and the audience of the bag is the UNION
    of each pair's audience. Taking the set here means the assignment table
    is read ONCE per node rather than once per grant on its chain; the
    membership test is ``any(...)`` over the pairs for each row, and the
    closures are memoised per held id inside ``RbacClosures``, so the cost is
    rows × pairs set-membership checks over sets of tens of ids.

    ⊥ NEEDS NO SPECIAL CASE HERE, and that is worth calling out because
    every other place ⊥ appears in this codebase does. ``role_descendants`` /
    ``scope_descendants`` already union the public id in unconditionally
    (§4.4), so if a pair's role is the public role, `r in
    role_descendants(R_h)` is true for every ``R_h`` — every row matches on
    that axis, which is exactly "everyone WITH AN ASSIGNMENT" for a grant
    written on ``(⊥role, scope)``. Same for the universal scope on the OTHER
    side: `scope_descendants(S_h)` is every scope only when that held scope
    IS universal, so a grant on ``(role, All Scopes)`` correctly reaches only
    hub-wide assignees (§4.3) with no extra logic.

    "EVERYONE WITH AN ASSIGNMENT" IS NOT "EVERYONE". A ``hub_users`` row with
    zero ``role_assignments`` rows never appears in this loop and so never
    reaches ANY pair, ⊥ included — identical to the forward direction, where
    such a user's ``effective_pairs`` is empty. Do not special-case ⊥ to
    every ``hub_users`` row here (moderation plan §11.13): that would make
    the reverse answer "yes" for someone the forward fold answers "no" for,
    i.e. name someone as reachable who cannot open the node.

    SOFT-DELETED USERS ARE NEVER IN THE AUDIENCE
    (plan_admin_soft_delete_user_2026-10-19.md §3.4). Their assignment rows
    are kept for Restore, but they can't sign in, so they reach nothing:
    not a mention roster, not a notification, not the admin set
    (``hub_admin_user_ids``), not ``audience_count``. The forward/reverse
    agreement above holds for every NON-deleted user; a deleted user has no
    forward direction (no request of theirs gets past sign-in).

    An empty ``pairs`` returns an empty set without touching the database.

    Does not validate that the ids in ``pairs`` exist — a pair that names an
    unknown role or scope simply matches no row.
    """
    if not pairs:
        return set()
    graph = closures if closures is not None else RbacClosures(db)
    rows = (
        db.query(RoleAssignmentV2.user_id, RoleAssignmentV2.role_id, RoleAssignmentV2.scope_id)
        .join(UserV2, UserV2.id == RoleAssignmentV2.user_id)
        .filter(UserV2.not_deleted())
        .all()
    )

    reached: set[int] = set()
    for user_id, held_role_id, held_scope_id in rows:
        if user_id in reached:
            continue
        role_reach = graph.role_descendants(held_role_id)
        scope_reach = graph.scope_descendants(held_scope_id)
        if any(r in role_reach and s in scope_reach for r, s in pairs):
            reached.add(user_id)
    return reached


def audience_count(
    db: Session, role_id: int, scope_id: int, *, closures: RbacClosures | None = None
) -> int:
    """§0.2 / plan §9 — how many distinct people a grant stored on
    ``(role_id, scope_id)`` would reach right now: the picker's live preview,
    computed BEFORE a grant is written, not read back off one that already
    exists.

    Defined as ``len(audience_user_ids(db, {(role_id, scope_id)}))`` — one
    loop, two readers — so the picker's preview and the mention directory's
    reverse fold can never disagree about who a pair reaches. Everything
    about the match direction, ⊥ and the universal scope is documented on
    ``audience_user_ids``.

    Counts DISTINCT users — someone with two assignment rows that both reach
    the pair is one person, not two.

    Does not validate that ``role_id`` / ``scope_id`` exist; the router does
    that the same way ``create_assignment`` does (a plain 404 via
    ``rbac_service.get_role`` / ``get_scope``), so a bad id never reaches
    here at all.
    """
    return len(audience_user_ids(db, {(role_id, scope_id)}, closures=closures))


# ---------------------------------------------------------
# The virtual Hub Admin grant — (hub_admin, universal scope)
# ---------------------------------------------------------

# `roles.key` of the role whose holders (at the universal scope) are Hub
# Admins. NOT the JWT display name "Hub Admin" (`tab_service.HUB_ADMIN_ROLE`),
# which is an Airtable-sourced string in a different namespace entirely.
# `app.dependencies` re-exports this so its own `is_hub_admin` and the
# lookup below cannot drift; `rbac_assignment_service` deliberately keeps a
# separate copy for the admin-floor guard (an INTEGRITY rule with literal
# semantics — see that module's `_hub_admin_pair_ids`), and that separation
# is documented there, not an oversight here.
HUB_ADMIN_ROLE_KEY = "hub_admin"


def hub_admin_target_ids(
    db: Session, *, closures: RbacClosures | None = None
) -> tuple[int | None, set[int]]:
    """`(hub_admin role id, universal scope ids)` — the pair `is_hub_admin`
    treats as a virtual grant on the hub node (plan §6.5's "an `edit` grant
    on the `hub` node of `(Hub Admin, All Scopes)`").

    MOVED HERE FROM ``app.dependencies`` (moderation plan §5.9) so a domain
    service — ``hub_admin_user_ids`` below, the mention directory's consumer
    — can ask the question without importing the FastAPI dependency module
    backwards, the same rule ``access_visibility_service`` already states
    for refusing that import direction. ``dependencies._hub_admin_target_ids``
    is now a thin alias of this function.

    Universal scope ids come back as a SET even though at most one row can
    ever have `is_universal=true` (`uq_scopes_single_universal`) — the same
    defensive shape `RbacClosures` and the admin-floor guard both use for
    ⊥/universal ids, and for the same reason: unioning a set of any size is
    the same operation, and this code should not independently assume what
    the index already guarantees.

    Pass ``closures`` to skip the ``scopes`` query — a snapshot already
    loaded every scope's ``is_universal`` in its own constructor, and the
    two answers cannot differ inside one transaction. One query instead of
    two per call, on a path the mention directory hits per keystroke.
    """
    role_row = db.query(RoleV2.id).filter(RoleV2.key == HUB_ADMIN_ROLE_KEY).first()
    if closures is not None:
        universal_ids = closures.universal_scope_ids()
    else:
        universal_ids = {
            row[0] for row in db.query(ScopeV2.id).filter(ScopeV2.is_universal.is_(True)).all()
        }
    return (role_row[0] if role_row else None), universal_ids


def hub_admin_pairs(db: Session, *, closures: RbacClosures | None = None) -> set[tuple[int, int]]:
    """The virtual ``(hub_admin, universal)`` pair(s) as an object-pair set —
    what ``hub_admin_user_ids`` feeds to ``audience_user_ids``, exposed so a
    caller that is ALREADY about to read the assignments table for other
    pairs can fold the admin pair into the same read instead of paying a
    second one (``access_visibility_service.users_granted_on_node``). Empty
    when the role or the universal scope does not exist."""
    hub_admin_role_id, universal_scope_ids = hub_admin_target_ids(db, closures=closures)
    if hub_admin_role_id is None or not universal_scope_ids:
        return set()
    return {(hub_admin_role_id, scope_id) for scope_id in universal_scope_ids}


def is_bootstrap_admin_email(email: str | None) -> bool:
    """Is ``email`` on the ``BOOTSTRAP_ADMIN_EMAILS`` list (plan §6.5, §10
    item 6 phase 3)? Stripped and lower-cased like every other email
    comparison in this codebase. ``dependencies.is_hub_admin`` checks this
    FIRST and unconditionally — it is a permanent recovery floor, not a
    transition device.

    DISABLED 2026-10-13 pending a team decision: an unconditional floor
    means a listed person who is demoted in the app silently stays an admin
    (only editing the env var removes them). Until the team picks between
    unconditional and "only when no assignment admin exists", this always
    answers False and `bootstrap_admin_user_ids` below always answers
    empty, so admin status comes from `role_assignments` alone. To restore,
    uncomment the bodies of both functions."""
    return False
    # if not email:
    #     return False
    # return email.strip().lower() in get_settings().bootstrap_admin_emails


def bootstrap_admin_user_ids(db: Session) -> set[int]:
    """``users`` ids of the ``BOOTSTRAP_ADMIN_EMAILS`` people who have a
    row (matched on work or alias email; someone with no row is simply
    absent).
    The reverse-side twin of ``is_bootstrap_admin_email``: every "who else
    is an admin" answer (``hub_admin_user_ids``, and the admin half of
    ``access_visibility_service.users_granted_on_node``) unions this in so
    it agrees with ``is_hub_admin`` for the caller.

    Soft-deleted rows are excluded (plan_admin_soft_delete_user §3.4) —
    keep the ``not_deleted()`` filter when re-enabling.

    DISABLED 2026-10-13, see ``is_bootstrap_admin_email``."""
    return set()
    # emails = get_settings().bootstrap_admin_emails
    # if not emails:
    #     return set()
    # rows = (
    #     db.query(UserV2.id)
    #     .filter(UserV2.matches_any_email(emails), UserV2.not_deleted())
    #     .all()
    # )
    # return {row[0] for row in rows}


def hub_admin_user_ids(db: Session, *, closures: RbacClosures | None = None) -> set[int]:
    """Every ``users`` id that is a Hub Admin — the audience of the
    virtual ``(hub_admin, universal)`` pair, resolved the same way
    ``dependencies.is_hub_admin`` resolves it for the caller (closure
    membership, owner-confirmed 2026-09-03), plus the
    ``BOOTSTRAP_ADMIN_EMAILS`` people, for every user at once (moderation
    plan M10).

    THIS IS THE ONE SEAM FOR "WHO ELSE IS AN ADMIN". Since phase 3
    (2026-10-12) ``is_hub_admin`` no longer reads the Airtable role names in
    the caller's JWT, so there is no admin this function cannot see: its
    two sources are exactly ``is_hub_admin``'s two sources.

    Empty when the ``hub_admin`` role or the universal scope does not exist
    and no bootstrap admin has a row, matching ``is_hub_admin``'s own early
    return — the shape of a fresh/misconfigured database, not an error.
    """
    by_assignment = audience_user_ids(db, hub_admin_pairs(db, closures=closures), closures=closures)
    return by_assignment | bootstrap_admin_user_ids(db)


# ---------------------------------------------------------
# Lookups
# ---------------------------------------------------------


def _get_role(db: Session, role_id: int) -> RoleV2:
    role = db.query(RoleV2).filter(RoleV2.id == role_id).first()
    if role is None:
        raise RbacGraphError("role_not_found", f"Role {role_id} does not exist", role_id=role_id)
    return role


def _get_scope(db: Session, scope_id: int) -> ScopeV2:
    scope = db.query(ScopeV2).filter(ScopeV2.id == scope_id).first()
    if scope is None:
        raise RbacGraphError(
            "scope_not_found", f"Scope {scope_id} does not exist", scope_id=scope_id
        )
    return scope


# ---------------------------------------------------------
# Role edges (§5.1, §5.2)
# ---------------------------------------------------------


def validate_role_edge(db: Session, parent_role_id: int, child_role_id: int) -> None:
    """Rules for adding ``parent -> child`` to the role DAG.

    Callers must hold ``lock_role_graph`` for the cycle check to mean
    anything under concurrency (§5.6) — ``create_role_edge`` takes it.

    The rank ordering rule that used to live here is disabled (see the module
    docstring) and kept commented out below. With it off, the cycle walk is
    the only thing keeping this graph acyclic.
    """
    if parent_role_id == child_role_id:
        raise RbacGraphError(
            "self_edge", "A role cannot be its own parent", role_id=parent_role_id
        )

    parent = _get_role(db, parent_role_id)
    child = _get_role(db, child_role_id)

    # ── DISABLED: rank ordering (§5.2) ────────────────────────────────
    # Kept, not deleted — the requirement was to switch the rule off, and it
    # may be wanted back. Restoring it is uncommenting this block; the cycle
    # check below then becomes redundant but stays correct, so it can stay.
    # Note `rank` is now the nullable `depth` column, so a restored rule has
    # to decide what a NULL means before this compares cleanly.
    #
    # if parent.rank >= child.rank:
    #     raise RbacGraphError(
    #         "rank_violation",
    #         (
    #             f"{parent.name!r} (rank {parent.rank}) cannot be a parent of "
    #             f"{child.name!r} (rank {child.rank}): a parent must rank "
    #             f"strictly above its child. Equal ranks are peers and can "
    #             f"never be related in either direction."
    #         ),
    #         parent_role_id=parent_role_id,
    #         child_role_id=child_role_id,
    #         parent_rank=parent.rank,
    #         child_rank=child.rank,
    #     )

    # §4.4 — the public role is implicitly beneath every role. An edge INTO
    # it is redundant with the union in `role_descendants`, and an edge OUT
    # of it says some role is beneath the bottom, which is a contradiction.
    #
    # THIS MUST PRECEDE THE CYCLE WALK, exactly as the scope graph's
    # equivalent does (see validate_scope_edge, where the reasoning is
    # spelled out in full). The public role is in every descendant set, so
    # `parent_role_id in role_descendants(child_role_id)` is trivially true
    # whenever the parent IS the public role — the cycle check would get
    # there first and blame a cycle that does not exist. Unlike the scope
    # side there was no existing guard here to extend: roles have no
    # is_universal, so this loop is new, and its POSITION is the part that
    # matters.
    for role in (parent, child):
        if role.is_public:
            raise RbacGraphError(
                "public_role_edge",
                (
                    f"{role.name!r} is the public role: every role already "
                    f"inherits it implicitly and it cannot take explicit edges."
                ),
                role_id=role.id,
            )

    # Adding parent -> child closes a loop exactly when `child` can already
    # reach `parent`. Same test, same direction, same error code as
    # validate_scope_edge — the two graphs are symmetric now.
    if parent_role_id in role_descendants(db, child_role_id):
        raise RbacGraphError(
            "cycle",
            (
                f"{parent.name!r} cannot inherit from {child.name!r}: "
                f"{child.name!r} already inherits from {parent.name!r}, "
                f"directly or through another role."
            ),
            parent_role_id=parent_role_id,
            child_role_id=child_role_id,
        )

    exists = (
        db.query(RoleEdgeV2.id)
        .filter(
            RoleEdgeV2.parent_role_id == parent_role_id,
            RoleEdgeV2.child_role_id == child_role_id,
        )
        .first()
    )
    if exists is not None:
        raise RbacGraphError(
            "duplicate_edge",
            f"{parent.name!r} is already a parent of {child.name!r}",
            parent_role_id=parent_role_id,
            child_role_id=child_role_id,
        )


def create_role_edge(db: Session, parent_role_id: int, child_role_id: int) -> RoleEdgeV2:
    """Lock, validate, insert. Does not commit — the caller owns the
    transaction. The lock is taken here rather than left to the caller so
    there is no way to reach ``validate_role_edge`` unprotected on the write
    path — same shape as ``create_scope_edge``."""
    lock_role_graph(db)
    validate_role_edge(db, parent_role_id, child_role_id)
    edge = RoleEdgeV2(
        parent_role_id=parent_role_id,
        child_role_id=child_role_id,
        created_at=_utc_now(),
    )
    db.add(edge)
    db.flush()
    return edge


def delete_role_edge(db: Session, parent_role_id: int, child_role_id: int) -> None:
    """Removing an edge can never violate any rule — it only ever shrinks
    reachability — so there is nothing to validate."""
    edge = (
        db.query(RoleEdgeV2)
        .filter(
            RoleEdgeV2.parent_role_id == parent_role_id,
            RoleEdgeV2.child_role_id == child_role_id,
        )
        .first()
    )
    if edge is None:
        raise RbacGraphError(
            "edge_not_found",
            "That role edge does not exist",
            parent_role_id=parent_role_id,
            child_role_id=child_role_id,
        )
    db.delete(edge)
    db.flush()


# ---------------------------------------------------------
# DISABLED: rank changes (§5.3)
# ---------------------------------------------------------
#
# Both functions below are switched off, not deleted, along with the rank
# ordering rule in validate_role_edge. They existed only to protect that
# rule's invariant: a rank edit was the one thing that could put an existing
# edge in violation, so changing a rank had to re-validate every incident
# edge. With the rule off there is no invariant to protect — `depth` is inert
# metadata — so `update_role` now assigns it directly.
#
# The 409 `rank_change_conflict` error code disappears with them. The
# frontend's dedicated renderer for its `conflicts[]` array was removed at
# the same time; restoring these means restoring that too.
#
# If this comes back: `rank` is now the nullable `depth` column, so both
# functions need a stated rule for NULL (is an unranked role above or below
# everything, or simply un-edgeable?) before the `>=` comparisons are sound.
# On NULL, `new_rank >= child.rank` raises TypeError rather than returning
# False — it will not fail quietly.
#
# def rank_change_conflicts(db: Session, role_id: int, new_rank: int) -> list[dict[str, object]]:
#     """Every existing edge that ``new_rank`` would put in violation.
#
#     This is the ONE thing that can break the role graph's free acyclicity,
#     so it is exposed separately from ``set_role_rank``: the admin API reports
#     the conflicts rather than just refusing, because "you cannot do that" is
#     useless without "these four edges are why".
#     """
#     conflicts: list[dict[str, object]] = []
#
#     as_parent = (
#         db.query(RoleEdgeV2.child_role_id).filter(RoleEdgeV2.parent_role_id == role_id).all()
#     )
#     for (child_id,) in as_parent:
#         child = _get_role(db, child_id)
#         if new_rank >= child.rank:
#             conflicts.append(
#                 {
#                     "edge": "parent_of",
#                     "other_role_id": child.id,
#                     "other_role_name": child.name,
#                     "other_rank": child.rank,
#                 }
#             )
#
#     as_child = (
#         db.query(RoleEdgeV2.parent_role_id).filter(RoleEdgeV2.child_role_id == role_id).all()
#     )
#     for (parent_id,) in as_child:
#         parent = _get_role(db, parent_id)
#         if parent.rank >= new_rank:
#             conflicts.append(
#                 {
#                     "edge": "child_of",
#                     "other_role_id": parent.id,
#                     "other_role_name": parent.name,
#                     "other_rank": parent.rank,
#                 }
#             )
#
#     return conflicts
#
#
# def set_role_rank(db: Session, role_id: int, new_rank: int) -> RoleV2:
#     """Change a role's rank, refusing if any incident edge would break."""
#     role = _get_role(db, role_id)
#     if role.rank == new_rank:
#         return role
#
#     conflicts = rank_change_conflicts(db, role_id, new_rank)
#     if conflicts:
#         raise RbacGraphError(
#             "rank_change_conflict",
#             (
#                 f"Rank {new_rank} would invalidate {len(conflicts)} existing "
#                 f"edge(s) on {role.name!r}. Remove or re-point them first."
#             ),
#             role_id=role_id,
#             new_rank=new_rank,
#             conflicts=conflicts,
#         )
#
#     role.rank = new_rank
#     role.updated_at = _utc_now()
#     db.flush()
#     return role


# ---------------------------------------------------------
# Scope edges (§5.1, §5.4, §5.5, §5.6)
# ---------------------------------------------------------


# Typed pairs a scope edge may NOT join, parent type -> child type
# (plan_scope_types_revert_2026-11-20 R10). Everything else is allowed: a
# plain Scope (type NULL) on either end, Cluster -> Program, and a Program
# under several Clusters. A Cluster may have no Program at all.
REFUSED_SCOPE_EDGE_TYPES = frozenset(
    {
        ("cluster", "cluster"),
        ("program", "program"),
        ("program", "cluster"),
    }
)

_TYPE_RULE = {
    ("cluster", "cluster"): "a Cluster cannot contain another Cluster",
    ("program", "program"): "a Program cannot contain another Program",
    ("program", "cluster"): "a Program cannot contain a Cluster",
}


def scope_edge_type_allowed(parent_type: str | None, child_type: str | None) -> bool:
    """R10 on two `scopes.type` values. Shared with the audit script."""
    return (parent_type, child_type) not in REFUSED_SCOPE_EDGE_TYPES


def check_scope_edge_types(parent: ScopeV2, child: ScopeV2) -> None:
    """409 `scope_edge_type_not_allowed` for a refused pair of types."""
    if scope_edge_type_allowed(parent.type, child.type):
        return
    raise RbacGraphError(
        "scope_edge_type_not_allowed",
        (
            f"{parent.name!r} cannot contain {child.name!r}: "
            f"{_TYPE_RULE[(parent.type, child.type)]}. "
            "A Cluster can contain Programs, and a plain Scope can contain or sit inside anything."
        ),
        parent_scope_id=parent.id,
        child_scope_id=child.id,
        parent_type=parent.type,
        child_type=child.type,
    )


def validate_scope_edge(db: Session, parent_scope_id: int, child_scope_id: int) -> None:
    """Rules for adding ``parent -> child`` to the scope DAG.

    Callers must hold ``lock_scope_graph`` for this to mean anything under
    concurrency (§5.6).
    """
    if parent_scope_id == child_scope_id:
        raise RbacGraphError(
            "self_edge", "A scope cannot contain itself", scope_id=parent_scope_id
        )

    parent = _get_scope(db, parent_scope_id)
    child = _get_scope(db, child_scope_id)

    # §5.5 — the universal scope is implicitly the root. An edge INTO it is
    # a contradiction (nothing contains everything), and an edge OUT of it is
    # redundant with the is_universal short-circuit in scope_descendants,
    # which would then be the only one of the two that anybody reads.
    #
    # BOTH checks must stay AHEAD OF THE CYCLE WALK below, and for the
    # public scope that ordering is load-bearing rather than tidy: it sits
    # in EVERY descendant set by construction, so
    # `parent_scope_id in scope_descendants(child_scope_id)` is trivially
    # true for any edge whose parent is the public scope. Reached in the
    # other order, a perfectly ordinary mistake would come back as "Any
    # Scope already contains X" — a cycle error naming a cycle that does not
    # exist. The is_universal guard already occupied this position, which is
    # why adding to the same loop inherits the right answer for free.
    for scope in (parent, child):
        if scope.is_universal:
            raise RbacGraphError(
                "universal_scope_edge",
                (
                    f"{scope.name!r} is the universal scope: it already contains "
                    f"every scope implicitly and cannot take explicit edges."
                ),
                scope_id=scope.id,
            )
        if scope.is_public:
            raise RbacGraphError(
                "public_scope_edge",
                (
                    f"{scope.name!r} is the public scope: every scope already "
                    f"contains it implicitly and it cannot take explicit edges."
                ),
                scope_id=scope.id,
            )

    # R10 (plan_scope_types_revert_2026-11-20): new edges only, existing ones
    # are audited (scripts/audit_scope_types.py). Ahead of the cycle walk so a
    # refused pair names the type rule rather than a cycle.
    check_scope_edge_types(parent, child)

    if parent_scope_id in scope_descendants(db, child_scope_id):
        raise RbacGraphError(
            "cycle",
            (
                f"{parent.name!r} cannot contain {child.name!r}: "
                f"{child.name!r} already contains {parent.name!r}, directly or "
                f"through another scope."
            ),
            parent_scope_id=parent_scope_id,
            child_scope_id=child_scope_id,
        )

    exists = (
        db.query(ScopeEdgeV2.id)
        .filter(
            ScopeEdgeV2.parent_scope_id == parent_scope_id,
            ScopeEdgeV2.child_scope_id == child_scope_id,
        )
        .first()
    )
    if exists is not None:
        raise RbacGraphError(
            "duplicate_edge",
            f"{parent.name!r} already contains {child.name!r}",
            parent_scope_id=parent_scope_id,
            child_scope_id=child_scope_id,
        )


def create_scope_edge(
    db: Session, parent_scope_id: int, child_scope_id: int, *, source: str = "manual"
) -> ScopeEdgeV2:
    """Lock, validate, insert. The lock is taken here rather than left to the
    caller so there is no way to reach ``validate_scope_edge`` unprotected on
    the write path.

    `source` is 'manual' for every admin path; only the Airtable sync passes
    'airtable_sync' (plan_airtable_sync_v2_2026-10-21.md §3.3 C3). It is not
    on any request body."""
    lock_scope_graph(db)
    validate_scope_edge(db, parent_scope_id, child_scope_id)
    edge = ScopeEdgeV2(
        parent_scope_id=parent_scope_id,
        child_scope_id=child_scope_id,
        source=source,
        created_at=_utc_now(),
    )
    db.add(edge)
    db.flush()
    return edge


def delete_scope_edge(db: Session, parent_scope_id: int, child_scope_id: int) -> None:
    """Removing an edge only shrinks reachability, so nothing to validate.

    Once the assignments surface exists this grows a caller-visible warning:
    narrowing a composite scope can strand assignments that were made when it
    was wider. It cannot today — v1 has no assignments.
    """
    edge = (
        db.query(ScopeEdgeV2)
        .filter(
            ScopeEdgeV2.parent_scope_id == parent_scope_id,
            ScopeEdgeV2.child_scope_id == child_scope_id,
        )
        .first()
    )
    if edge is None:
        raise RbacGraphError(
            "edge_not_found",
            "That scope edge does not exist",
            parent_scope_id=parent_scope_id,
            child_scope_id=child_scope_id,
        )
    db.delete(edge)
    db.flush()
