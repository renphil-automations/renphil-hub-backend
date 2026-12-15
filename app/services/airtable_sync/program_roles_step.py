"""The Program Roles step (plan v2 §3.4 A1–A4, §3.5, §8 step 6; A-1).

A row's identity is the PAIR "<Employee Record ID>|<Original Program Record
ID>" (A1), kept as an `airtable_sync_records` row (`entity =
'program_role'`, `hub_id` = the person's `users.id`) whose
`managed_assignment_id` points at the sync's `role_assignments` row and whose
`base` is the agreed `{role_id, scope_id, designation}`.

Per pair, one transaction, in this order (A3, then A2):

  employee not in the Users snapshot → `employee_not_in_users`, counted, no
           item (D-2; the person, if linked, gets `user_deleted`)
  person   soft-deleted in the Hub → `skipped_deleted_in_hub` (M7: never
           given, changed or stripped); held by a person-level item, or not
           a Hub user yet → `user_not_synced`: the pair waits, no item, and
           its items are carried
  duplicate the pair appears twice → `duplicate_program_role` ("—")
  mapping  "Don't sync" → skipped quietly (`skipped_dont_sync`); if the sync
           already gave the pair → `assignment_removed` (owner, 2026-10-23:
           losing access is never silent, v1 M5)
  program  not in the Public snapshot → `missing_program` ("—", A-1); known
           but its scope (or its C2 alias's cluster scope) doesn't exist yet
           → `scope_not_synced`, waits
  mapping  unmapped, or its role was deleted → `unmapped_designation` (Skip)
  3-way    A = the mapped (role, program scope), B = `base`, H = the managed
           row (gone when an admin deleted it):
             no base       adopt the person's identical row of ANY source
                           (`assignment_adopted`), else insert
             A≠B, H=B      replace (`assignment_replaced`); an identical row
                           already held is adopted, the old sync row removed
             A=B, H≠B      keep the Hub (`hub_differs`)
             A≠B, H≠B      `assignment_conflict` (Accept Airtable / Keep
                           current); H=A just moves the base

Afterwards, every recorded pair not in this run whose sync row still exists,
for a person in Users who is linked, live and not held → `assignment_removed`
(Remove, through `delete_assignment` so the last-admin guard applies / Keep:
the row becomes `manual`). A pair whose row an admin already removed is
retired quietly (`pair_retired`), and so is one whose row another pair of the
person manages (`field` = `managed_by`): an admin moved the assignment to
another program and Airtable moved too, so the new pair adopted it. Such a
row is never the old pair's to replace, remove or keep (`taken_over`,
`other_manager`); while the old pair is still in Airtable it reads as removed
in the Hub.

Pair-level items hold only their pair (v2 §3.5). A remembered Skip holds; a
remembered Accept Airtable / Keep current / Remove / Keep is applied here.
Only `airtable_sync` rows are ever modified or removed; the only other write
is A4's adopt, which flips an identical row's `source`. The default (User,
Hub) pair is never touched: the mapping can't target the public role.

Preview computes everything and writes only log rows. People and scopes are
resolved through the earlier steps' overlays (`users_step.VIRTUAL_USERS`,
`scopes_step.VIRTUAL_SCOPES` / `PROGRAM_ALIASES`) first, then the DB.

2-way (AI Docs/plan_airtable_two_way_sync_2026-11-14.md §5.3, §5.7.1, §5.7.2,
phase 2W-7). Where `A=B, H≠B` logs `hub_differs` (the log row stays), a 2-way
run also raises, on the pair, holding nothing (Accept Hub + Keep in Hub
only):
  - `assignment_hub_changed`: the managed row is on the SAME scope with
    another role. Payload `designations`: the Designations mapped to the Hub
    role (role → Designation, read backwards; none → no Accept Hub, `reason`
    `no_designation_mapped`). Keep in Hub only is remembered by the pair +
    the Hub role (owner, 2026-11-23)
  - `assignment_hub_removed`: the managed row is gone and the person holds
    no row with the agreed (role, scope) again. Remembered by the pair
A different scope (a moved assignment, D13) is 2W-8: only counted
(`hub_assignments_moved`). Rule 2 on the pair's record: `hub_sent
["designation"]` is confirmed when Airtable shows it, pending while the Hub
still holds the role, superseded otherwise; `hub_sent["delete"]` is pending
while the row is still there and the Hub row still gone, confirmed once the
pair is gone from Program Roles (then the pair retires quietly). A `kept`
entry (Keep current on a 2-way `assignment_conflict`) stops the next run
asking about the same decision. A remembered Accept Hub on
`assignment_conflict` is read as Keep current (Rule 1); on the two new kinds
it is spent (asked again). A run never writes to Airtable. (2W-8, owner
2026-11-24: the two kinds' Keep in Hub only remembers Airtable's ROLE, not
its Designation text: another Designation of the same role stays quiet.)

2W-8 (§5.7.3, §5.7.5): an assignment made by hand in the Hub.
  - `assignment_hub_added` (`scan_added`, a 2-way run's last part): a manual
    row on a program (or a cluster with a C2 alias row), of a linked, live,
    not held person, whose role has a Designation, where Airtable has no row
    for the pair. The item is keyed by the PAIR, so two hand-made roles on
    one program are one item (`payload.assignments`). Keep in Hub only is
    remembered by the assignments' ids + roles. A pair that already has a
    sync record was in Airtable once (dropped, kept, removed): never listed
  - a row Accept Hub (or a run) creates is linked AT THE WRITE, by the id
    the create returns (two_way.py): the pair is an ordinary synced pair
    from then on, and nothing waits for a later run
  - put back (§5.7.4): Accept Hub on `assignment_removed` (reason `gone`)
    re-creates the row. Keep, in 2-way, leaves the
    `kept_after_airtable_delete` marker on the retired record
  - moved (§5.7.1, D13): `assignment_hub_moved`, when the managed row is on
    ANOTHER program Airtable has no row for yet and a Designation is mapped;
    else only counted. Offered on a conflict too, in 2-way (owner,
    2026-11-24). The click creates the new pair's row and deletes the old
    one

Rows sent WITHOUT getting linked (middleware plan §5.3, R21; sent_markers.py):
only a simulated create and one whose outcome is unknown leave a marker, on
the assignment's `hub:` record (entity `assignment_hub`), kinds `added`,
`put_back` and `move`. A marker never holds a row id: a row is matched by its
PAIR, with the ordinary 1-way matching. An entry without an `outcome` is old
data and is ignored.
  - `simulated` (D23): pending (`airtable_writes_pending`) while the Hub's
    row is still as it was sent: an added one is not listed again, a put
    back is neither asked about, retired nor removed, a move keeps its old
    pair quiet (`_move_in_transit`: the assignment is hand-made and the old
    pair keeps its base). Over when the Hub's row changed or Airtable got
    the pair by itself; an assignment that is gone drops its entry. With
    the switch on now it comes back as its item
  - `unknown`: pending (`airtable_writes_unknown`) until the first real run
    that STARTED after the send and ran this step. That run settles it
    (`_decide_unknown`): the pair is in its read → the row is there
    (`airtable_write_confirmed`), and the pair's first link adopts the
    assignment the row was sent FOR (`_adopt_seen`): one an admin changed or
    deleted meanwhile is asked about as a Hub-side change, never given back
    or doubled (a seen pair the run does not compare keeps waiting); not there →
    `airtable_write_not_created`, and the thing is asked about again, with
    Accept Hub. Either way a run never sends it by itself: the slim
    `sent_once` marker stays unless the pair's record took the assignment.
    The entry itself is changed only in the step's LAST commit
    (`_apply_unknown`), so a step that fails leaves it untouched

2W-9A (§5.17): an assignment made by hand after 2-way was switched on is
written by the run itself, after the step's normal work (additions.py), unless
something about it needs a decision (then it is its item, as above). Edits,
deletes, moves and put-backs are never written by a run. D23: a simulated
entry whose switch is on now comes back as its item.

R19: `latest_airtable["row_ids"]` of a pair's record lists the Airtable ids of
the pair's Program Roles rows as this run read them (several for a duplicate
pair). It is never a field of the row and nothing compares it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import (
    AirtableDesignationMappingV2,
    AirtableSyncItemV2,
    AirtableSyncRecordV2,
)
from app.db_v2.models.role import RoleV2
from app.db_v2.models.role_assignment import RoleAssignmentV2
from app.db_v2.models.scope import ScopeV2
from app.db_v2.models.user import UserV2
from app.services import rbac_assignment_service
from app.services.airtable_sync import sent_markers
from app.services.airtable_sync.designations import INDEX_STATE, DesignationIndex, fingerprint_forms
from app.services.airtable_sync.items import ItemBook
from app.services.airtable_sync.lock_sweep import ACCESS_REMOVED
from app.services.airtable_sync.scopes_step import PROGRAM_ALIASES, VIRTUAL_SCOPES
from app.services.airtable_sync.settings_service import normalize_designation
from app.services.airtable_sync.users_step import DELETED_PEOPLE, HELD_PEOPLE, SYNC_SOURCE, VIRTUAL_USERS
from app.services.rbac_graph_service import RbacGraphError

if TYPE_CHECKING:
    from app.services.airtable_sync.additions import Addition
    from app.services.airtable_sync.airtable_reader import SnapshotRecord
    from app.services.airtable_sync.runner import RunContext

ENTITY = "program_role"
CONFLICT = "assignment_conflict"
# 2-way only (2-way plan §5.7.1, §5.7.2; 2W-7): Hub-only changes of a synced
# pair. They hold nothing.
HUB_CHANGED = "assignment_hub_changed"
HUB_REMOVED = "assignment_hub_removed"
HUB_MOVED = "assignment_hub_moved"  # 2W-8 (D13): the row is on another program
HUB_KINDS = (HUB_CHANGED, HUB_REMOVED, HUB_MOVED)
REMOVED = "assignment_removed"
# 2-way only (§5.7.3; 2W-8): an assignment made by hand, not in Airtable.
HUB_ADDED = "assignment_hub_added"
# Pair-level kinds (v2 §3.5): each holds only its pair.
PAIR_KINDS = (
    CONFLICT,
    "assignment_removed",
    "unmapped_designation",
    "duplicate_program_role",
    "missing_program",
    *HUB_KINDS,
    HUB_ADDED,
)
TWO_WAY = "two_way"
ACCEPT_HUB = "accept_hub"
# hub_sent keys on the pair's record (Rule 2, §5.3).
SENT_DESIGNATION = "designation"
SENT_DELETE = "delete"
# A row the Hub sent without getting it linked: the marker on the
# assignment's `hub:` record (sent_markers.py).
SENT_ROW = sent_markers.ROW
# A SIMULATED move, on the OLD pair's record (§5.7.1): written by the click
# next to the marker (kind `move`, on the `hub:` record). The step reads the
# marker, never this entry; it only clears it when the marker is over.
SENT_MOVE = "move"
# The marker of a pair Airtable dropped and an admin kept (§5.7.3).
KEPT_AFTER_DELETE = "kept_after_airtable_delete"
# On an assignment's `hub:` record, when what was sent for it is over
# without getting linked: never sent by a run again, always asked about.
SENT_ONCE = sent_markers.SENT_ONCE
ASSIGNMENT_HUB = "assignment_hub"  # the `hub:` records' entity (HUB_RECORD_ENTITIES)
# What a run decides about an `unknown` marker (`_decide_unknown`).
UNKNOWN_SEEN = "seen"  # the pair is in the run's read: the row is there
UNKNOWN_NOT_CREATED = "not_created"  # it is not: asked about again
NO_DESIGNATION = "no_designation_mapped"
# ctx.state key (preview): employee Record IDs given at least one pair.
PAIRED_PEOPLE = "program_roles_paired"

LogFn = Callable[..., Any]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def pair_key(employee_record_id: str, program_record_id: str) -> str:
    return f"{employee_record_id}|{program_record_id}"


def split_key(key: str) -> tuple[str, str]:
    employee, _, program = key.partition("|")
    return employee, program


def held_people(db: Session) -> set[str]:
    """Users Record IDs with an open person-level item: their pairs wait.
    What the Users step leaves in `ctx.state[HELD_PEOPLE]`, read from the DB
    for a run (or a resolution) without that step."""
    return {
        rid
        for (rid,) in db.query(AirtableSyncItemV2.airtable_record_id).filter(
            AirtableSyncItemV2.entity == "user", AirtableSyncItemV2.status == "open"
        )
    }


def retire_person_pairs(db: Session, employee_record_id: str) -> None:
    """The person was unlinked (`user_deleted` Remove / Keep): their pairs
    stop being agreed, so a return links them afresh (A4: adopt or insert)
    instead of reading an admin removal into the old base."""
    prefix = pair_key(employee_record_id, "")
    for record in db.query(AirtableSyncRecordV2).filter(
        AirtableSyncRecordV2.entity == ENTITY, AirtableSyncRecordV2.airtable_record_id.startswith(prefix, autoescape=True)
    ):
        record.hub_id = None
        record.base = None
        record.managed_assignment_id = None


# ---------------------------------------------------------
# The pair's two sides
# ---------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """The Airtable side: the mapped role on the program's scope. In a
    preview the scope (or the person) may be one that doesn't exist yet
    (`scope_id` / user id None)."""

    role_id: int
    scope_id: int | None
    designation: str
    scope_name: str | None = None

    @property
    def pair(self) -> tuple[int, int | None]:
        return self.role_id, self.scope_id

    def as_base(self) -> dict:
        return {"role_id": self.role_id, "scope_id": self.scope_id, "designation": self.designation}

    @classmethod
    def from_dict(cls, raw: dict | None) -> Target | None:
        if not raw or raw.get("role_id") is None or raw.get("scope_id") is None:
            return None
        return cls(role_id=raw["role_id"], scope_id=raw["scope_id"], designation=raw.get("designation") or "")


@dataclass(frozen=True)
class Person:
    # ok / deleted / held / missing
    status: str
    user_id: int | None = None
    name: str | None = None


# ---------------------------------------------------------
# One assignment, several pairs
# ---------------------------------------------------------


@dataclass(frozen=True)
class Claim:
    """One pair's hold on an assignment: its record, or (preview) what this
    run would have saved."""

    key: str
    hub_id: int | None
    managed: int | None
    base: dict | None

    def manages(self, row: RoleAssignmentV2) -> bool:
        return self.managed == row.id and self.hub_id == row.user_id

    def agrees(self, row: RoleAssignmentV2) -> bool:
        """The row is what this pair agreed on with Airtable."""
        base = Target.from_dict(self.base)
        return base is not None and base.pair == (row.role_id, row.scope_id)


def claims_on(db: Session, row: RoleAssignmentV2, virtual: dict[str, Claim] | None = None) -> list[Claim]:
    """The pairs of the row's person that manage it, by key. Usually one:
    several when a later pair adopted a row an earlier pair still points at."""
    out = {
        r.airtable_record_id: Claim(r.airtable_record_id, r.hub_id, r.managed_assignment_id, r.base)
        for r in db.query(AirtableSyncRecordV2).filter(
            AirtableSyncRecordV2.entity == ENTITY, AirtableSyncRecordV2.managed_assignment_id == row.id
        )
    }
    out.update(virtual or {})
    return [out[k] for k in sorted(out) if out[k].manages(row)]


def other_claim(claims: list[Claim], key: str, row: RoleAssignmentV2) -> Claim | None:
    """Another pair that manages the row, so pair `key` may not remove or
    keep it. One that agrees on the row first; one that doesn't never takes
    it from a pair that does."""
    mine = any(c.agrees(row) for c in claims if c.key == key)
    others = [c for c in claims if c.key != key and (c.agrees(row) or not mine)]
    return next((c for c in others if c.agrees(row)), others[0] if others else None)


def taken_over(claims: list[Claim], key: str, row: RoleAssignmentV2) -> bool:
    """The row is another pair's, not `key`'s any more: an admin moved it and
    the other pair adopted it (the row is what THAT pair agreed on, and not
    what this one did). Two pairs that agree on one row share it."""
    return not any(c.agrees(row) for c in claims if c.key == key) and any(c.agrees(row) for c in claims if c.key != key)


class PairWriter:
    """The writes a pair makes — insert, adopt, replace, remove, keep, the
    sync record — for the step (`ctx.log`) and for resolutions (a log with
    `resolution_item_id`). In a preview only log rows are written."""

    _KEEP = object()

    def __init__(self, db: Session, log: LogFn, *, dry_run: bool, run_id: int | None) -> None:
        self.db = db
        self._log = log
        self.dry_run = dry_run
        self.run_id = run_id
        self.counts: Counter[str] = Counter()
        # Employee Record IDs given (created, adopted or replaced) at least
        # one pair: a preview hands them to the default check (MW7).
        self.given: set[str] = set()
        self.roles = {i: n for i, n in db.query(RoleV2.id, RoleV2.name)}
        self.scope_names = {i: n for i, n in db.query(ScopeV2.id, ScopeV2.name)}
        self._virtual: dict[str, Claim] = {}  # a preview's would-be records
        self.load_records()

    def load_records(self) -> None:
        self.records: dict[str, AirtableSyncRecordV2] = {
            r.airtable_record_id: r for r in self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity == ENTITY)
        }

    def log(self, action: str, **kw: Any) -> None:
        self._log(ENTITY, action, **kw)

    def describe(self, role_id: int | None, scope_id: int | None, scope_name: str | None = None) -> dict:
        return {
            "role_id": role_id,
            "role": self.roles.get(role_id),
            "scope_id": scope_id,
            "scope": scope_name or self.scope_names.get(scope_id),
        }

    def describe_row(self, row: RoleAssignmentV2 | None) -> dict | None:
        if row is None:
            return None
        return {"assignment_id": row.id, **self.describe(row.role_id, row.scope_id), "source": row.source}

    def describe_target(self, t: Target) -> dict:
        return {**self.describe(t.role_id, t.scope_id, t.scope_name), "designation": t.designation}

    # ── sync records ────────────────────────────────────────────────────

    def base_of(self, key: str, user_id: int | None) -> Target | None:
        """The agreed pair, or None on a first link (no record, a retired
        one, or one that belonged to another Hub user)."""
        record = self.records.get(key)
        if record is None or user_id is None or record.hub_id != user_id:
            return None
        return Target.from_dict(record.base)

    def managed_row(self, key: str, user_id: int | None) -> RoleAssignmentV2 | None:
        """The sync's row for this pair, if it still exists and is still the
        person's, and not taken over by another pair. None = "removed" on
        the Hub side."""
        row = self._pointed(key, user_id)
        if row is None:
            return None
        base = Target.from_dict(self.records[key].base)
        if base is not None and base.pair == (row.role_id, row.scope_id):
            return row  # the usual case: nothing to look up
        return None if taken_over(claims_on(self.db, row, self._virtual), key, row) else row

    def _pointed(self, key: str, user_id: int | None) -> RoleAssignmentV2 | None:
        record = self.records.get(key)
        if record is None or user_id is None or record.hub_id != user_id or record.managed_assignment_id is None:
            return None
        row = self.db.get(RoleAssignmentV2, record.managed_assignment_id)
        return row if row is not None and row.user_id == user_id else None

    def other_manager(self, key: str, user_id: int | None) -> str | None:
        """The pair, if any, that manages this pair's row too: the row is not
        this pair's to remove, keep or ask about."""
        row = self._pointed(key, user_id)
        return None if row is None else self._other_manager_of(key, row)

    def _other_manager_of(self, key: str, row: RoleAssignmentV2) -> str | None:
        claim = other_claim(claims_on(self.db, row, self._virtual), key, row)
        return claim.key if claim is not None else None

    def save_record(self, key: str, latest: dict, *, hub_id: int | None, base: Any = _KEEP, managed: Any = _KEEP) -> None:
        if self.dry_run:
            if base is not self._KEEP and managed is not self._KEEP:
                self._virtual[key] = Claim(key, hub_id, managed, base)
            return
        record = self.records.get(key)
        if record is None:
            record = AirtableSyncRecordV2(entity=ENTITY, airtable_record_id=key)
            self.db.add(record)
            self.records[key] = record
        record.hub_id = hub_id
        record.latest_airtable = dict(latest)
        if self.run_id is not None:
            record.last_seen_run_id = self.run_id
        if base is not self._KEEP:
            record.base = base
        if managed is not self._KEEP:
            record.managed_assignment_id = managed

    def retire(self, key: str, **log: Any) -> None:
        """The pair is no longer agreed (removed, kept as manual, or its row
        already gone): a return is a first link again."""
        record = self.records.get(key)
        if record is None:
            return
        self.counts["retired"] += 1
        self.log("pair_retired", airtable_record_id=key, old_value=record.base, **log)
        if self.dry_run:
            self._virtual[key] = Claim(key, record.hub_id, None, None)
        else:
            record.base = None
            record.managed_assignment_id = None

    # ── assignments ─────────────────────────────────────────────────────

    def holds(self, user_id: int | None, role_id: int | None, scope_id: int | None) -> bool:
        """Whether the person holds this (role, scope) in a row of any source."""
        if user_id is None or role_id is None or scope_id is None:
            return False
        return (
            self.db.query(RoleAssignmentV2.id).filter_by(user_id=user_id, role_id=role_id, scope_id=scope_id).first()
            is not None
        )

    def _held(self, user_id: int | None, t: Target) -> RoleAssignmentV2 | None:
        if user_id is None or t.scope_id is None:
            return None
        return (
            self.db.query(RoleAssignmentV2)
            .filter_by(user_id=user_id, role_id=t.role_id, scope_id=t.scope_id)
            .one_or_none()
        )

    def ensure(self, key: str, user_id: int | None, t: Target, *, log: dict, replaced: RoleAssignmentV2 | None = None) -> int | None:
        """Give the person the target pair: adopt their identical row of any
        source (A4), else insert one. Then remove `replaced` (the old sync
        row), through the service so the last-admin guard applies; a row
        another pair manages too is left to it. Returns the managed row's id
        (None in a preview)."""
        held = self._held(user_id, t)
        if held is not None and held is replaced:  # the old row already is the target
            replaced = None
        if replaced is not None and self._other_manager_of(key, replaced) is not None:
            replaced = None
        self.given.add(split_key(key)[0])
        new = self.describe_target(t)
        if held is not None:
            old_source = held.source
            if not self.dry_run and held.source != SYNC_SOURCE:
                held.source = SYNC_SOURCE
            row_id = held.id
            self._detach_others(key, held)
            if replaced is None:
                self.counts["adopted"] += 1
                self.log("assignment_adopted", **log, old_value=old_source, new_value={"assignment_id": held.id, **new})
        else:
            row_id = None
            if not self.dry_run:
                row = RoleAssignmentV2(user_id=user_id, role_id=t.role_id, scope_id=t.scope_id, source=SYNC_SOURCE, created_at=_utc_now())
                self.db.add(row)
                self.db.flush()
                row_id = row.id
            if replaced is None:
                self.counts["created"] += 1
                self.log("assignment_created", **log, new_value={"assignment_id": row_id, **new})
        if replaced is not None:
            old = self.describe_row(replaced)
            if replaced.source == SYNC_SOURCE and not self.dry_run:
                rbac_assignment_service.delete_assignment(self.db, replaced.id)  # last-admin guard
            self.counts["replaced"] += 1
            self.log(
                "assignment_replaced",
                **log,
                old_value=old,
                new_value={"assignment_id": row_id, **new, "adopted": held is not None},
            )
        return row_id

    def remove(self, key: str, row: RoleAssignmentV2, *, log: dict) -> None:
        old = self.describe_row(row)
        if not self.dry_run:
            rbac_assignment_service.delete_assignment(self.db, row.id)  # last-admin guard
        self.counts["removed"] += 1
        self.log("assignment_removed", **log, old_value=old)
        self.retire(key, **{k: v for k, v in log.items() if k != "airtable_record_id"})

    def keep_as_manual(self, key: str, row: RoleAssignmentV2, *, log: dict) -> None:
        if not self.dry_run:
            row.source = "manual"
        self.counts["kept_manual"] += 1
        self.log("assignment_kept_manual", **log, old_value=self.describe_row(row))
        self.retire(key, **{k: v for k, v in log.items() if k != "airtable_record_id"})

    def mark_kept(self, key: str, by: str | None = None) -> None:
        """2-way Keep on a pair Airtable dropped: the retired record says so
        (§5.7.3), so the scan (and 2W-9A) never sends it by itself."""
        record = self.records.get(key)
        if self.dry_run or record is None:
            return
        entry = {"kept": True, "at": _utc_now().isoformat(), "by": by}
        record.hub_sent = {**(record.hub_sent or {}), KEPT_AFTER_DELETE: entry}

    def apply_target(self, key: str, user_id: int | None, t: Target, latest: dict, *, log: dict, replaced: RoleAssignmentV2 | None) -> None:
        """Give `t` (replacing the old sync row if any) and agree on it."""
        row_id = self.ensure(key, user_id, t, log=log, replaced=replaced)
        self.save_record(key, latest, hub_id=user_id, base=t.as_base(), managed=row_id)

    def _detach_others(self, key: str, row: RoleAssignmentV2) -> None:
        """This pair adopts a row another pair still points at, but no
        longer agrees on (an admin moved it): it is this pair's now, so a
        later Hub edit of it is never read as the other pair's."""
        if self.dry_run:
            return
        for c in claims_on(self.db, row):
            if c.key != key and not c.agrees(row):
                self.records[c.key].managed_assignment_id = None


# ---------------------------------------------------------
# Lookups: people, scopes, the mapping
# ---------------------------------------------------------


class People:
    """Users Record ID → the Hub user the pair belongs to, as this run sees
    it: the Users step's held / M7 sets and (in a preview) its would-be
    users, else the DB (open person-level items hold; `users.airtable_record_id`)."""

    def __init__(self, ctx: RunContext) -> None:
        db, state = ctx.db, ctx.state
        self.in_users: dict[str, str | None] = {}
        for rec in ctx.snapshot.users:
            if rec.record_id and rec.record_id not in self.in_users:
                self.in_users[rec.record_id] = rec.fields.get("name")
        if HELD_PEOPLE in state:
            self.held = set(state[HELD_PEOPLE])
            self.deleted = set(state.get(DELETED_PEOPLE, ()))
        else:
            self.held = held_people(db)
            self.deleted = set()
        self.virtual = dict(state.get(VIRTUAL_USERS, {})) if ctx.dry_run else {}
        self.linked: dict[str, tuple[int, str, bool]] = {
            rid: (uid, name, bool(deleted))
            for uid, name, rid, deleted in db.query(UserV2.id, UserV2.name, UserV2.airtable_record_id, UserV2.is_deleted).filter(
                UserV2.airtable_record_id.isnot(None)
            )
        }

    def name(self, rid: str) -> str | None:
        return self.in_users.get(rid)

    def get(self, rid: str) -> Person:
        row = self.linked.get(rid)
        if rid in self.deleted or (row is not None and row[2]):
            return Person("deleted", row[0] if row else None)
        if rid in self.held:
            return Person("held")
        hu = self.virtual.get(rid)
        if hu is not None:
            return Person("ok", hu.id, hu.name)
        if row is not None:
            return Person("ok", row[0], row[1])
        return Person("missing")


class Scopes:
    """Program Record ID → its scope: the C2 alias's cluster scope, or the
    scope carrying the Record ID (plus a preview's would-be scopes)."""

    def __init__(self, ctx: RunContext) -> None:
        db = ctx.db
        self._by_scope: dict[int, list[str]] | None = None
        self.programs: dict[str, str | None] = {}
        for rec in ctx.snapshot.programs:
            if rec.record_id and rec.record_id not in self.programs:
                self.programs[rec.record_id] = rec.fields.get("name")
        self.by_record_id: dict[str, tuple[int | None, str]] = {
            rid: (sid, name)
            for sid, name, rid in db.query(ScopeV2.id, ScopeV2.name, ScopeV2.airtable_record_id).filter(
                ScopeV2.airtable_record_id.isnot(None)
            )
        }
        if ctx.dry_run:
            for hs in ctx.state.get(VIRTUAL_SCOPES, ()):
                if hs.record_id:
                    self.by_record_id[hs.record_id] = (hs.id, hs.name)
        if PROGRAM_ALIASES in ctx.state:  # the Programs step ran this run
            self.aliases = dict(ctx.state[PROGRAM_ALIASES])
        else:
            self.aliases = {
                rid: (base or {}).get("cluster_record_id")
                for rid, base in db.query(AirtableSyncRecordV2.airtable_record_id, AirtableSyncRecordV2.base).filter(
                    AirtableSyncRecordV2.entity == "program"
                )
                if (base or {}).get("is_cluster")
            }

    def resolve(self, program_rid: str) -> tuple[str, tuple[int | None, str] | None]:
        """('missing', None): not in the Public snapshot (A-1); ('waiting',
        None): known, its scope not synced yet; ('ok', (scope id, name))."""
        if program_rid not in self.programs:
            return "missing", None
        found = self.by_record_id.get(self.aliases.get(program_rid) or program_rid)
        return ("ok", found) if found is not None else ("waiting", None)

    def programs_of(self, scope_id: int | None) -> list[str]:
        """`resolve` read backwards (2W-8): the Record IDs of this run's
        programs that are this scope: a linked program's own, a cluster's C2
        alias rows, none for any other scope (Hub, Studio, an unlinked one)."""
        if self._by_scope is None:
            self._by_scope = {}
            for rid in sorted(self.programs):
                status, found = self.resolve(rid)
                if status == "ok" and found is not None and found[0] is not None:
                    self._by_scope.setdefault(found[0], []).append(rid)
        return self._by_scope.get(scope_id, []) if scope_id is not None else []


def load_mapping(db: Session) -> dict[str, tuple[str, int | None]]:
    """By name (before B). The step resolves through `designation_index`."""
    return {
        normalize_designation(m.designation): (m.action, m.role_id)
        for m in db.query(AirtableDesignationMappingV2)
    }


def designations_by_role(db: Session) -> dict[int, list[str]]:
    """Role → Designation (2-way plan §5.7): the mapping read BACKWARDS. Per
    role, the Designations mapped to it ("role" rows only, never "Don't
    sync"), as stored, one per normalized spelling, sorted. A role missing
    here (Admin, User, any unmapped role) has no Designation to send."""
    out: dict[int, dict[str, str]] = {}
    for designation, action, role_id in db.query(
        AirtableDesignationMappingV2.designation, AirtableDesignationMappingV2.action, AirtableDesignationMappingV2.role_id
    ).order_by(AirtableDesignationMappingV2.id):
        text = (designation or "").strip()
        if action != "role" or role_id is None or not text:
            continue
        out.setdefault(role_id, {}).setdefault(normalize_designation(text), text)
    return {r: sorted(d.values(), key=str.casefold) for r, d in out.items()}


def designations_for_role(db: Session, role_id: int | None) -> list[str]:
    return designations_by_role(db).get(role_id, []) if role_id is not None else []


# ---------------------------------------------------------
# Rows the Hub sent without getting them linked (sent_markers.py)
# ---------------------------------------------------------


@dataclass
class SentRow:
    """One marker: a Program Roles row that was simulated, or whose outcome
    is unknown. Always on the assignment's `hub:` record; never a row id."""

    record: AirtableSyncRecordV2
    entry: dict
    counted: bool = False  # counted as pending / unknown, once per run

    @property
    def kind(self) -> str | None:
        return self.entry.get("kind")

    @property
    def put_back(self) -> bool:
        return self.kind == sent_markers.KIND_PUT_BACK

    @property
    def from_key(self) -> str | None:
        """The old pair of a moved row."""
        value = self.entry.get("from_key") if self.kind == sent_markers.KIND_MOVE else None
        return value if isinstance(value, str) else None

    @property
    def key(self) -> str:
        return self.entry.get("key") or ""

    @property
    def simulated(self) -> bool:
        return sent_markers.is_simulated(self.entry)

    @property
    def unknown(self) -> bool:
        return sent_markers.is_unknown(self.entry)

    @property
    def assignment_id(self) -> int | None:
        return _int_or_none(self.entry.get("assignment_id"))

    @property
    def user_id(self) -> int | None:
        return _int_or_none(self.entry.get("user_id"))


def _int_or_none(value: Any) -> int | None:
    """A marker is stored JSON: an id of any other type (a list, a dict,
    text) is no id. It is put in sets and looked up, so it must never be an
    unhashable value."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def load_sent_rows(db: Session) -> list[SentRow]:
    """Every marker of a Program Roles row (`sent_markers.marker_of`): the
    `hub:` records of entity `assignment_hub` whose `hub_sent["row"]` has an
    outcome, a known kind and its pair. Anything else under "row" (old data
    of the bridge design, on a `hub:` record or on a pair's own record) is
    not read."""
    out: list[SentRow] = []
    for r in (
        db.query(AirtableSyncRecordV2)
        .filter(AirtableSyncRecordV2.entity == ASSIGNMENT_HUB, AirtableSyncRecordV2.hub_sent.isnot(None))
        .order_by(AirtableSyncRecordV2.id)
    ):
        entry = sent_markers.marker_of(r.hub_sent)
        kind = entry.get("kind") if entry is not None else None
        if not isinstance(kind, str) or kind not in sent_markers.KINDS or not isinstance(entry.get("key"), str) or not entry["key"]:
            continue
        out.append(SentRow(r, entry))
    return out


def designation_index(ctx: RunContext) -> DesignationIndex:
    """The run's index (options read: name → option id → mapping, plan
    §4.2 step 2), else by name from the stored mappings, as before B."""
    return ctx.state.get(INDEX_STATE) or DesignationIndex.from_db(ctx.db)


# ---------------------------------------------------------
# The step
# ---------------------------------------------------------


class _ProgramRolesStep:
    def __init__(self, ctx: RunContext) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self.book = ItemBook(ctx, ENTITY)
        self.writer = PairWriter(ctx.db, ctx.log, dry_run=ctx.dry_run, run_id=ctx.run_id)
        self.counts = self.writer.counts
        self.people = People(ctx)
        self.scopes = Scopes(ctx)
        self.designations = designations_by_role(ctx.db)
        self.two_way = getattr(ctx, "sync_mode", None) == TWO_WAY
        self.pair_keys: set[str] = set()  # the pairs in this run's Program Roles
        self.sent_rows = load_sent_rows(ctx.db)
        # `unknown` markers this run settles: `hub:` record id → (the entry's
        # `at`, UNKNOWN_SEEN / UNKNOWN_NOT_CREATED). Decided once the pairs
        # are known, applied in the step's last commit.
        self.settled: dict[int, tuple[Any, str]] = {}
        self.ended_once: set[int] = set()  # their assignments: never automatic
        # Pair key → the `unknown` marker whose row this run's read shows:
        # the pair's first link adopts THAT assignment (`_adopt_seen`).
        self.seen: dict[str, SentRow] = {}
        self.compared: set[str] = set()  # the pairs whose three-way ran, and was not undone
        self._counted: set[int] = set()  # `hub:` record ids counted this run
        # 2W-9A (§5.17): what this run may send by itself (None in 1-way).
        self.additions = getattr(ctx, "additions", None)
        self.to_send: list[Addition] = []
        self.index = designation_index(ctx)

    def commit(self) -> None:
        self.ctx.commit()
        self.book.committed()

    def refused(self, exc: Exception, key: str, subject: str, user_id: int | None) -> None:
        """A write the DB or a service refused (the last-admin guard, a
        concurrent edit): undo this pair only, log, carry on (R3)."""
        self.reload()
        self.counts["errors"] += 1
        code = getattr(exc, "code", type(exc).__name__)
        message = getattr(exc, "message", None) or str(getattr(exc, "orig", exc))
        self.writer.log("assignment_error", airtable_record_id=key, hub_id=user_id, subject=subject, old_value=code, new_value=message[:500])
        self.commit()

    def reload(self) -> None:
        """Roll back to the last commit and read the Hub's side again."""
        self.db.rollback()
        self.book.rolled_back()
        self.writer.load_records()
        self.sent_rows = [t for t in load_sent_rows(self.db) if not self._over(t)]
        for t in self.sent_rows:
            t.counted = t.record.id in self._counted

    # ── 2-way: simulated entries whose switch is on now (D23, 2W-9A) ────

    def _reopened(self, entry: Any) -> bool:
        return self.additions is not None and self.additions.reopened(entry, "program_roles")

    def _log_reopened(self, key: str, uid: int | None, subject: str, field: str) -> None:
        self.counts["simulated_writes_reopened"] += 1
        self.writer.log("simulated_write_reopened", airtable_record_id=key, hub_id=uid, subject=subject, field=field)

    def subject(self, employee: str, program: str) -> str:
        person = self.people.name(employee) or employee
        program_name = self.scopes.programs.get(program) or program
        return f"{person} · {program_name}"

    def _raise(
        self, key: str, kind: str, *, inputs: Any, payload: dict, subject: str, user_id: int | None, spent: tuple[str, ...] = (),
        legacy: Any = None,
    ) -> tuple[str, Any] | None:
        """Raise one pair item. Returns the remembered answer to apply, or
        None when the item holds the pair (opened, refreshed, superseded, or
        a remembered Skip). `spent`: answers that ask again (2W-7: a
        remembered Accept Hub on a Hub-only kind, logged `accept_hub_spent`). `legacy`: the name-based inputs when
        `inputs` hash the Designation's option id (ItemBook's alias)."""
        outcome = self.book.raise_item(key, kind, inputs=inputs, payload=payload, subject=subject, hub_id=user_id, spent=spent,
            legacy_inputs=legacy,
        )
        if self.book.last_spent is not None:
            self.writer.log("accept_hub_spent", airtable_record_id=key, hub_id=user_id, subject=subject, field=kind, old_value=self.book.last_spent[0])
        answer = self.book.answer(key, kind) if outcome == "remembered" else None
        return None if answer is None or answer[0] == "skip" else answer

    # ── one pair ────────────────────────────────────────────────────────

    def sync_pair(self, key: str, rows: list[SnapshotRecord]) -> None:
        book, writer = self.book, self.writer
        employee, program = split_key(key)
        subject = self.subject(employee, program)
        if employee not in self.people.in_users:
            self.counts["employee_not_in_users"] += len(rows)
            writer.log("employee_not_in_users", airtable_record_id=key, subject=subject, new_value=len(rows) if len(rows) > 1 else None)
            book.evaluate(key, PAIR_KINDS)  # nothing left to ask about
            self.commit()
            return
        person = self.people.get(employee)
        uid = person.user_id
        base_log = {"airtable_record_id": key, "hub_id": uid, "subject": subject}
        if person.status == "deleted":  # M7
            self.counts["skipped_deleted_in_hub"] += 1
            writer.log("skipped_deleted_in_hub", **base_log)
            book.evaluate(key, PAIR_KINDS)
            self.commit()
            return
        if person.status != "ok":  # held, or not a Hub user (yet): waits
            self.counts["user_not_synced"] += 1
            writer.log("user_not_synced", **base_log, field=person.status)
            self.commit()
            return

        designations = [r.fields.get("designation") or "" for r in rows]
        designation = designations[0].strip()
        norm = normalize_designation(designation)
        res = self.index.resolve(designation)
        latest = {
            "employee_record_id": employee,
            "program_record_id": program,
            "designation": designation,
            "target": None,
            # R19: the Airtable ids of the pair's rows (all of a duplicate
            # pair's), so a later write can name the row. From the read's row
            # id (`SnapshotRecord.api_id`) in both source modes; never a
            # field of the row, and nothing compares it.
            sent_markers.ROW_IDS: [r.api_id for r in rows if r.api_id],
        }
        book.evaluate(key, ("duplicate_program_role", "assignment_removed", HUB_ADDED))
        if len(rows) > 1:
            self.counts["held"] += 1
            option_ids = [self.index.resolve(d).option_id for d in designations]
            by_name = {"designations": sorted(normalize_designation(d) for d in designations)}
            if None in option_ids:  # a name no option has: today's inputs
                inputs, legacy = by_name, None
            else:
                inputs, legacy = {"designation_ids": sorted(option_ids)}, by_name
            self._raise(
                key,
                "duplicate_program_role",
                inputs=inputs,
                legacy=legacy,
                payload={
                    "employee_record_id": employee,
                    "program_record_id": program,
                    "program_name": self.scopes.programs.get(program),
                    "user_id": uid,
                    "designations": designations,
                },
                subject=subject,
                user_id=uid,
            )
            writer.log("held", **base_log, new_value=["duplicate_program_role"])
            writer.save_record(key, {**latest, "designation": None}, hub_id=uid)
            self.commit()
            return

        if self._move_in_transit(key, uid, subject):
            book.evaluate(key, PAIR_KINDS)
            writer.save_record(key, latest, hub_id=uid)
            self.commit()
            return

        action, role_id = res.action, res.role_id
        if action == "dont_sync":
            book.evaluate(key, PAIR_KINDS)
            self.counts["skipped_dont_sync"] += 1
            writer.log("skipped_dont_sync", **base_log, field="designation", new_value=designation)
            row = writer.managed_row(key, uid)
            manager = writer.other_manager(key, uid)
            try:
                if manager is not None:
                    # Another pair gives the row: nobody loses access.
                    writer.retire(key, hub_id=uid, subject=subject, field="managed_by", new_value=manager)
                elif row is not None and row.source == SYNC_SOURCE:
                    inputs, legacy = fingerprint_forms(
                        res.option_id,
                        {"reason": "dont_sync", "designation_id": res.option_id},
                        {"reason": "dont_sync", "designation": norm},
                    )
                    self._removal(key, row, uid, subject, reason="dont_sync", inputs=inputs, legacy=legacy, designation=designation)
                elif writer.base_of(key, uid) is not None:
                    writer.retire(key, hub_id=uid, subject=subject)
            except (IntegrityError, RbacGraphError) as exc:
                self.refused(exc, key, subject, uid)
                return
            writer.save_record(key, latest, hub_id=uid)
            self.commit()
            return

        book.evaluate(key, ("missing_program", "unmapped_designation"))
        hold: list[str] = []
        scope_status, scope = self.scopes.resolve(program)
        if scope_status == "missing":
            hold.append("missing_program")
            self._raise(
                key,
                "missing_program",
                inputs={"program_record_id": program},
                payload={"employee_record_id": employee, "program_record_id": program, "designation": designation, "user_id": uid},
                subject=subject,
                user_id=uid,
            )
        elif scope_status == "waiting":
            self.counts["scope_not_synced"] += 1
            writer.log("scope_not_synced", **base_log, field="program", new_value=program)
        if action != "role" or role_id is None:
            inputs, legacy = fingerprint_forms(res.option_id, {"designation_id": res.option_id}, {"designation": norm})
            if self._raise(
                key,
                "unmapped_designation",
                inputs=inputs,
                legacy=legacy,
                payload={
                    "employee_record_id": employee,
                    "program_record_id": program,
                    "program_name": self.scopes.programs.get(program),
                    "designation": designation,
                    # ambiguous: two Designation options share this name
                    # (ignoring case), so it can't be told which is meant.
                    "reason": "ambiguous" if res.ambiguous else "role_deleted" if action == "role" else "unmapped",
                    "user_id": uid,
                    "choices": ["skip"],
                },
                subject=subject,
                user_id=uid,
            ) is None:
                hold.append("unmapped_designation")
        if hold:
            self.counts["held"] += 1
            writer.log("held", **base_log, new_value=sorted(hold))
        if hold or scope is None:
            # Waiting or held: the record keeps what Airtable says (C4);
            # its conflict items are carried.
            writer.save_record(key, latest, hub_id=uid)
            self.commit()
            return

        target = Target(role_id=role_id, scope_id=scope[0], designation=designation, scope_name=scope[1])
        latest["target"] = target.as_base()
        book.evaluate(key, (CONFLICT, *HUB_KINDS))
        try:
            self._three_way(key, uid, target, latest, subject, res.option_id)
        except (IntegrityError, RbacGraphError) as exc:
            self.refused(exc, key, subject, uid)
            return
        self.compared.add(key)
        self.commit()

    def _three_way(
        self, key: str, uid: int | None, target: Target, latest: dict, subject: str, option_id: str | None = None,
    ) -> None:
        writer = self.writer
        log = {"airtable_record_id": key, "hub_id": uid, "subject": subject}
        base = writer.base_of(key, uid)
        seen = self.seen.get(key)
        if base is None and seen is not None and seen.user_id == uid:
            # The row of an `unknown` marker: the pair is adopted for THAT
            # assignment, ahead of the plain first link (which would insert
            # one). Then it is an ordinary pair.
            self._adopt_seen(seen, key, uid, target, latest, log)
            if self.ctx.dry_run:
                return
            base = writer.base_of(key, uid)
        row = writer.managed_row(key, uid)
        if base is None:  # first link (A4: adopt or insert)
            self._forget_marker(key)
            writer.apply_target(key, uid, target, latest, log=log, replaced=None)
            return
        sent = self._pair_sent(key, uid, target, base, row, subject)
        hub = (row.role_id, row.scope_id) if row is not None else None
        a_changed, h_changed = target.pair != base.pair, hub != base.pair
        if not a_changed and not h_changed:
            self.counts["unchanged"] += 1
            writer.save_record(key, latest, hub_id=uid)
            return
        if a_changed and not h_changed:
            writer.apply_target(key, uid, target, latest, log=log, replaced=row)
            return
        if not a_changed:  # the Hub changed: keep it (M1)
            self._hub_only(key, uid, target, base, row, latest, subject, sent)
            writer.save_record(key, latest, hub_id=uid)
            return
        if hub == target.pair:  # both changed, to the same pair
            self.counts["unchanged"] += 1
            writer.save_record(key, latest, hub_id=uid, base=target.as_base())
            return
        payload = {**self._pair_payload(latest, uid, base, target, row), "choices": ["accept_airtable", "keep_current"]}
        if row is not None and row.scope_id == target.scope_id:
            # 2-way (§5.7.1): Accept Hub sends the Designation of the Hub's
            # role.
            self._add_designations(payload, row.role_id)
        elif row is not None and self.two_way:
            # The Hub row is on another program: Accept Hub moves Airtable's
            # row there too (owner, 2026-11-24), when it can.
            payload.update(self._move_offer(key, uid, target, row) or {})
        inputs, legacy = fingerprint_forms(
            option_id,
            {"designation_id": option_id, "role_id": target.role_id, "scope_id": target.scope_id},
            {"designation": normalize_designation(target.designation), "role_id": target.role_id, "scope_id": target.scope_id},
        )
        answer = self._raise(
            key,
            CONFLICT,
            inputs=inputs,
            legacy=legacy,
            payload=payload,
            subject=subject,
            user_id=uid,
        )
        if answer is None:
            self.counts["held"] += 1
            writer.log("held", **log, new_value=[CONFLICT])
            writer.save_record(key, latest, hub_id=uid)
        elif answer[0] == "accept_airtable":
            writer.apply_target(key, uid, target, latest, log=log, replaced=row)
        elif answer[0] in ("keep_current", ACCEPT_HUB):
            # keep_current: the base moves forward (M3). A remembered Accept
            # Hub, explicitly (2-way plan §5.4, §9 "Remembered answers"): its
            # Hub side is Keep current's (Rule 1); a run never calls Airtable.
            if answer[0] == ACCEPT_HUB:
                writer.log("accept_hub_not_repeated", **log, field="assignment", old_value=writer.describe_target(target), new_value=writer.describe_row(row))
            self.counts["hub_differs"] += 1
            writer.log("hub_differs", **log, field="assignment", old_value=writer.describe_target(target), new_value=writer.describe_row(row))
            writer.save_record(key, latest, hub_id=uid, base=target.as_base())
        else:  # an answer this kind never offered: hold, never guess
            self.counts["held"] += 1
            writer.log("held", **log, new_value=[CONFLICT])
            writer.save_record(key, latest, hub_id=uid)

    # ── 2-way: Hub-only changes (2-way plan §5.3, §5.7.1, §5.7.2; 2W-7) ──

    def _pair_payload(self, latest: dict, uid: int | None, base: Target, target: Target, row: RoleAssignmentV2 | None) -> dict:
        writer = self.writer
        employee, program = latest["employee_record_id"], latest["program_record_id"]
        return {
            "employee_record_id": employee,
            "program_record_id": program,
            "user_id": uid,
            "person_name": self.people.name(employee),
            "program_name": self.scopes.programs.get(program),
            "base": writer.describe_target(base),
            "airtable": writer.describe_target(target),
            "hub": writer.describe_row(row),
        }

    def _add_designations(self, payload: dict, role_id: int) -> list[str]:
        """Role → Designation (§5.7): what Accept Hub may send for the Hub's
        role. None mapped → no Accept Hub, and the item says why."""
        designations = list(self.designations.get(role_id, []))
        payload["designations"] = designations
        if not designations:
            payload["reason"] = NO_DESIGNATION
        return designations

    def _pair_sent(self, key: str, uid: int | None, target: Target, base: Target, row: RoleAssignmentV2 | None, subject: str) -> dict[str, str]:
        """Rule 2 for this pair (§5.3): what an Accept Hub sent (or a 2-way
        Keep current kept), against this run's Airtable Designation and the
        Hub's row. Per key, "pending" (sent, the Hub still holds it, Airtable
        doesn't show it yet) or "kept" (the same decision still stands).
        Confirmed, superseded entries are cleared (real runs only: a preview
        changes nothing). Never calls Airtable."""
        record = self.writer.records.get(key)
        sent = record.hub_sent if record is not None and isinstance(record.hub_sent, dict) else {}
        out: dict[str, str] = {}
        drop: list[str] = []
        log = {"airtable_record_id": key, "hub_id": uid, "subject": subject}
        hub_pair = (row.role_id, row.scope_id) if row is not None else None

        entry = sent.get(SENT_DESIGNATION)
        if isinstance(entry, dict):
            if entry.get("kept"):
                kept = entry.get("value") if isinstance(entry.get("value"), dict) else {}
                kept_pair = (kept.get("role_id"), kept.get("scope_id"))
                if hub_pair == kept_pair and target.pair != hub_pair:
                    out[SENT_DESIGNATION] = "kept"
                else:
                    if hub_pair != kept_pair:  # asked again: the Hub changed since
                        self.writer.log("hub_kept_superseded", **log, field="designation", old_value=kept, new_value=self.writer.describe_row(row))
                    drop.append(SENT_DESIGNATION)
            elif normalize_designation(target.designation) == normalize_designation(entry.get("value") or ""):
                self.counts["airtable_writes_confirmed"] += 1
                self.writer.log("airtable_write_confirmed", **log, field="designation", old_value=entry.get("airtable_before"), new_value=entry.get("value"))
                drop.append(SENT_DESIGNATION)
            elif (
                hub_pair is not None
                and hub_pair == (entry.get("role_id"), entry.get("scope_id"))
                # 2W-8: not once the two sides agree. Airtable on ANOTHER
                # Designation of the same role is superseded, not confirmed:
                # what was sent is not what Airtable shows.
                and hub_pair != target.pair
            ):
                if self._reopened(entry):  # D23: asked again, as any Hub change
                    self._log_reopened(key, uid, subject, SENT_DESIGNATION)
                    drop.append(SENT_DESIGNATION)
                else:
                    out[SENT_DESIGNATION] = "pending"
            else:
                self.writer.log("airtable_write_superseded", **log, field="designation", old_value=entry.get("value"), new_value=target.designation)
                drop.append(SENT_DESIGNATION)

        entry = sent.get(SENT_DELETE)
        if isinstance(entry, dict):
            # The pair is in this run, so the row is still in Airtable.
            gone = row is None and not self.writer.holds(uid, base.role_id, base.scope_id)
            if gone and self._reopened(entry):  # D23
                self._log_reopened(key, uid, subject, SENT_DELETE)
                drop.append(SENT_DELETE)
            elif gone:
                out[SENT_DELETE] = "kept" if entry.get("kept") else "pending"
            else:
                action = "hub_kept_superseded" if entry.get("kept") else "airtable_write_superseded"
                self.writer.log(action, **log, field="row", old_value=entry.get("designation"), new_value=self.writer.describe_row(row))
                drop.append(SENT_DELETE)

        if drop and not self.ctx.dry_run and record is not None:
            remaining = {k: v for k, v in sent.items() if k not in drop}
            record.hub_sent = remaining or None
        return out

    def _hub_only(
        self, key: str, uid: int | None, target: Target, base: Target, row: RoleAssignmentV2 | None, latest: dict, subject: str, sent: dict[str, str]
    ) -> None:
        """`A=B, H≠B`: only the Hub changed. Always the `hub_differs` log row
        (unless an Accept Hub is still on its way: `airtable_write_pending`);
        in a 2-way run, also `assignment_hub_changed` (same scope, another
        role), `assignment_hub_removed` (the row gone), or
        `assignment_hub_moved` (another program, D13: only when Accept Hub
        can send it, else it is only counted)."""
        writer = self.writer
        log = {"airtable_record_id": key, "hub_id": uid, "subject": subject}
        moved = row is not None and row.scope_id != base.scope_id
        which = None if moved else (SENT_DELETE if row is None else SENT_DESIGNATION)
        state = sent.get(which) if which else None
        if state == "pending":
            self.counts["airtable_writes_pending"] += 1
            writer.log("airtable_write_pending", **log, field="row" if row is None else "designation", old_value=writer.describe_target(base), new_value=writer.describe_row(row))
            return
        self.counts["hub_differs"] += 1
        writer.log("hub_differs", **log, field="assignment", old_value=writer.describe_target(base), new_value=writer.describe_row(row))
        if moved:
            self.counts["hub_assignments_moved"] += 1
            if sent.get(SENT_DESIGNATION) == "kept":  # Keep current on a conflict
                self.counts["assignments_kept"] += 1
                return
            offer = self._move_offer(key, uid, target, row) if self.two_way and uid is not None else None
            if offer is None:
                return
            payload = {**self._pair_payload(latest, uid, base, target, row), **offer, "choices": [ACCEPT_HUB, "keep_hub"]}
            # Keep in Hub only: the pair + the new scope + the Hub role (owner, 2026-11-24).
            self._raise(
                key,
                HUB_MOVED,
                inputs={"scope_id": row.scope_id, "hub_role_id": row.role_id},
                payload=payload,
                subject=subject,
                user_id=uid,
                spent=(ACCEPT_HUB,),
            )
            return
        if state == "kept":
            self.counts["assignments_kept"] += 1
            return
        if not self.two_way or uid is None:
            return
        payload = {**self._pair_payload(latest, uid, base, target, row), "choices": [ACCEPT_HUB, "keep_hub"]}
        if row is None:
            if writer.holds(uid, base.role_id, base.scope_id):
                # Given back by hand (another row): not a removal to send.
                self.counts["hub_removed_still_held"] += 1
                return
            payload["designation"] = target.designation
            self.counts["hub_assignments_removed"] += 1
            # Keep in Hub only: remembered by the pair + Airtable's role
            # (owner, 2026-11-24).
            self._raise(key, HUB_REMOVED, inputs={"airtable_role_id": target.role_id}, payload=payload, subject=subject, user_id=uid, spent=(ACCEPT_HUB,))
            return
        self._add_designations(payload, row.role_id)
        self.counts["hub_assignments_changed"] += 1
        # Keep in Hub only: remembered by the pair + the Hub role + Airtable's
        # ROLE (owner, 2026-11-24), so a later role change on either side
        # asks again, another Designation of the same role doesn't.
        self._raise(
            key,
            HUB_CHANGED,
            inputs={"airtable_role_id": target.role_id, "hub_role_id": row.role_id},
            payload=payload,
            subject=subject,
            user_id=uid,
            spent=(ACCEPT_HUB,),
        )

    # ── 2-way: moved assignments (§5.7.1, D13; 2W-8) ────────────────────

    def _move_offer(self, key: str, uid: int | None, target: Target, row: RoleAssignmentV2) -> dict | None:
        """What a moved assignment's payload holds when Accept Hub can send
        the move, else None: the new scope is a linked program (or a cluster
        with a C2 alias row), a Designation is mapped to the Hub's role,
        Airtable has no row for the person there, no marker waits for that
        pair or for this assignment (a simulated or an unknown send), and no
        agreed pair is recorded there. `designations`: what may be sent, the
        row's own one when the role did not change."""
        employee, _old = split_key(key)
        programs = self.scopes.programs_of(row.scope_id)
        mapped = self.designations.get(row.role_id)
        if uid is None or not programs or not mapped:
            return None
        keys = [pair_key(employee, p) for p in programs]
        if key in keys or any(k in self.pair_keys for k in keys):
            return None
        if any(t.key in keys or t.assignment_id == row.id for t in self.sent_rows):
            return None
        if any(self.writer.records[k].base is not None for k in keys if k in self.writer.records):
            return None
        role_changed = row.role_id != target.role_id
        return {
            "move": {
                "program_record_id": programs[0],
                "program_name": self.scopes.programs.get(programs[0]),
                "scope_id": row.scope_id,
                "role_changed": role_changed,
            },
            "designations": list(mapped) if role_changed else [target.designation],
        }

    def _move_in_transit(self, key: str, uid: int | None, subject: str) -> bool:
        """The OLD pair of a SIMULATED move (D23) that Airtable still shows:
        pending, whatever its row says, so it is neither given back nor asked
        about. Read from the marker on the assignment's `hub:` record (kind
        `move`, `from_key` = this pair). Over when the Hub's row changed
        since (or its switch is on now): the row is the pair's again, and the
        pair is compared as usual. An `unknown` move is not handled here: its
        old pair is compared as usual, and no move is offered while it waits
        (`_move_offer`)."""
        writer = self.writer
        record = writer.records.get(key)
        sent = next((t for t in self.sent_rows if t.simulated and t.from_key == key and t.user_id == uid), None)
        if sent is None or record is None or record.hub_id != uid:
            return False
        log = {"airtable_record_id": key, "hub_id": uid, "subject": subject}
        moved = self._assignment_of(sent, uid)
        pending = moved is not None and self._still_as_sent(sent)
        if pending and self._reopened(sent.entry):
            # D23: the row is the old pair's again, so its item comes back.
            self._log_reopened(key, uid, subject, SENT_MOVE)
            pending = False
        if pending:
            self._count_pending(sent, key=key, field=SENT_MOVE)
            return True
        writer.log("airtable_write_superseded", **log, field=SENT_MOVE, old_value=key, new_value=sent.key)
        if self.ctx.dry_run:
            return True
        self._forget_row(sent)
        if moved is not None and moved.source == "manual":
            moved.source = SYNC_SOURCE
            record.managed_assignment_id = moved.id
        return False

    def _forget_keys(self, record: AirtableSyncRecordV2 | None, *keys: str) -> None:
        if self.ctx.dry_run or record is None or not record.hub_sent:
            return
        record.hub_sent = {k: v for k, v in record.hub_sent.items() if k not in keys} or None

    # ── 2-way: rows sent without getting linked (sent_markers.py) ───────

    def _assignment_of(self, sent: SentRow, uid: int | None = None) -> RoleAssignmentV2 | None:
        """The assignment a marker is for, if it still exists and is still
        the same person's."""
        row = self.db.get(RoleAssignmentV2, sent.assignment_id) if sent.assignment_id is not None else None
        if row is None or row.user_id != (uid if uid is not None else sent.user_id):
            return None
        return row

    def _still_as_sent(self, sent: SentRow) -> bool:
        """The Hub's row is what was sent: same role and scope, and still the
        sync's (a put back) or still hand-made (an added or moved one)."""
        row = self._assignment_of(sent)
        source = SYNC_SOURCE if sent.put_back else "manual"
        return row is not None and row.source == source and (row.role_id, row.scope_id) == (sent.entry.get("role_id"), sent.entry.get("scope_id"))

    def _forget_row(self, sent: SentRow, *, reason: str | None = None) -> None:
        """A SIMULATED marker is over. Real runs only (a preview keeps it,
        and forgets it in memory). `reason`: it is over WITHOUT the pair
        getting linked, so the slim "sent once" marker stays: a run never
        sends that assignment by itself, it is asked about. No reason, or
        the assignment is gone: the `hub:` record goes. A simulated move also
        clears its entry on the old pair's record."""
        self.sent_rows = [t for t in self.sent_rows if t is not sent]
        if self.ctx.dry_run:
            return
        if sent.from_key:
            old = self.writer.records.get(sent.from_key)
            entry = (old.hub_sent or {}).get(SENT_MOVE) if old is not None else None
            if isinstance(entry, dict) and entry.get("assignment_id") == sent.assignment_id:
                self._forget_keys(old, SENT_MOVE)
        if reason is not None and self._assignment_of(sent) is not None:
            sent_markers.end_marker(sent.record, reason)
            return
        self.db.delete(sent.record)
        self.db.flush()

    def _count_pending(self, sent: SentRow, *, key: str | None = None, field: str = SENT_ROW) -> None:
        """Rule 2: a marker that still waits is counted once per run, not
        asked about again and not skipped silently. A simulated one is
        `airtable_writes_pending`; an unknown one `airtable_writes_unknown`
        (the row may exist: a later run tells)."""
        if sent.counted:
            return
        sent.counted = True
        self._counted.add(sent.record.id)
        self.counts[sent_markers.COUNT_UNKNOWN if sent.unknown else "airtable_writes_pending"] += 1
        key = key or sent.key
        self.writer.log(
            "airtable_write_pending",
            airtable_record_id=key,
            hub_id=sent.user_id,
            subject=self.subject(*split_key(key)),
            field=field,
            old_value=sent.entry.get("outcome"),
            new_value=sent.key,
        )

    def _forget_marker(self, key: str) -> None:
        """The pair is back in Airtable: the "kept after Airtable dropped it"
        marker is over."""
        record = self.writer.records.get(key)
        if self.ctx.dry_run or record is None or KEPT_AFTER_DELETE not in (record.hub_sent or {}):
            return
        record.hub_sent = {k: v for k, v in record.hub_sent.items() if k != KEPT_AFTER_DELETE} or None

    # ── `unknown` markers: settled by the first run after the send ──────

    def _run_started_at(self) -> datetime | None:
        from app.db_v2.models.airtable_sync import AirtableSyncRunV2

        return self.db.query(AirtableSyncRunV2.started_at).filter(AirtableSyncRunV2.id == self.ctx.run_id).scalar()

    def _over(self, sent: SentRow) -> bool:
        """An `unknown` marker this run has settled (in memory)."""
        decided = self.settled.get(sent.record.id)
        return decided is not None and decided[0] == sent.entry.get("at")

    def _decide_unknown(self) -> None:
        """Once the run's pairs are known, before any pair is synced: every
        `unknown` marker sent BEFORE this run started is settled by this
        run's read (the first run that can tell). Its pair is in the read →
        the row exists (`UNKNOWN_SEEN`), and the pair is synced as any other.
        It is not → `UNKNOWN_NOT_CREATED`: the thing is asked about again in
        this very run. Both stop waiting now, in memory; the marker itself is
        changed only in the step's last commit (`_apply_unknown`).

        A seen one is kept by its pair (`self.seen`): the pair's first link
        adopts the marker's own assignment (`_adopt_seen`), never a new one.

        A marker sent after this run started (the run's own addition, a
        click's marker written late) whose pair is NOT in the read keeps
        waiting; one whose pair is in the read is seen whenever it was
        written (the row exists). Every marker waits in a preview: a preview settles nothing (it reads a seen pair as a
        real run would, and writes nothing)."""
        started_at = self._run_started_at()
        for t in self.sent_rows:
            if not t.unknown:
                continue
            seen = t.key in self.pair_keys
            # A row in the read proves it exists, whenever the marker was
            # written. Only "not created" needs a read that started later.
            if seen or sent_markers.sent_before(t.entry, started_at):
                if seen:
                    self.seen.setdefault(t.key, t)
                if self.ctx.dry_run:
                    continue
                self.settled[t.record.id] = (t.entry.get("at"), UNKNOWN_SEEN if seen else UNKNOWN_NOT_CREATED)
                if not seen and t.assignment_id is not None:
                    self.ended_once.add(t.assignment_id)
        self.sent_rows = [t for t in self.sent_rows if not self._over(t)]

    def _adopt_seen(self, sent: SentRow, key: str, uid: int | None, target: Target, latest: dict, log: dict) -> None:
        """The first link of a pair whose row an `unknown` marker stands for
        (kinds `added`, `put_back` and `move` alike): the marker's OWN
        assignment becomes the pair's, whatever happened to it since the
        send. The base is what Airtable shows (Rule 1), so in the three-way
        that follows an assignment an admin changed meanwhile reads as a
        Hub-only change, and one an admin deleted (the person not holding
        the pair otherwise) as removed in the Hub: asked about, never given
        back, never replaced. Nothing is inserted here."""
        writer = self.writer
        row = self._assignment_of(sent, uid)
        if (
            row is not None
            and (row.role_id, row.scope_id) != target.pair
            and any(c.key != key and c.agrees(row) for c in claims_on(self.db, row, writer._virtual))
        ):
            # Changed since the send, and another pair agrees on it as it is
            # now: it is that pair's. For this pair it is gone.
            row = None
        if row is None:
            row = writer._held(uid, target)  # A4: an identical row of any source
        if row is not None:
            self.counts["adopted"] += 1
            writer.log(
                "assignment_adopted",
                **log,
                old_value=row.source,
                new_value={"assignment_id": row.id, **writer.describe(row.role_id, row.scope_id), "designation": target.designation},
            )
        if not self.ctx.dry_run and row is not None:
            row.source = SYNC_SOURCE
            # A move: the old pair may still point at this row and no longer
            # agrees on it. It is the new pair's now, so the old pair reads
            # as removed in the Hub. A pair that agrees on it keeps it.
            writer._detach_others(key, row)
        writer.save_record(key, latest, hub_id=uid, base=target.as_base(), managed=row.id if row is not None else None)
        self._forget_marker(key)

    def _apply_unknown(self) -> None:
        """The step's last write, in its last commit: end the `unknown`
        markers this run settled, so a step that failed before left them
        untouched. The marker must still be the one that was decided on.

          seen         `airtable_write_confirmed`. The `hub:` record goes
                       when the pair's record took the assignment (linked);
                       otherwise the slim "sent once" marker stays. A seen
                       pair that was NOT compared this run (held, unmapped,
                       its person or program waiting, ...) keeps its marker
                       as it is and is counted as waiting: the run that
                       compares the pair adopts its assignment
          not created  `airtable_write_not_created`, the slim marker stays
        An assignment that is gone drops its record either way."""
        if self.ctx.dry_run or not self.settled:
            return
        for record in (
            self.db.query(AirtableSyncRecordV2)
            .filter(AirtableSyncRecordV2.entity == ASSIGNMENT_HUB, AirtableSyncRecordV2.id.in_(sorted(self.settled)))
            .order_by(AirtableSyncRecordV2.id)
        ):
            at, outcome = self.settled[record.id]
            entry = sent_markers.marker_of(record.hub_sent)
            if entry is None or not sent_markers.is_unknown(entry) or entry.get("at") != at:
                continue
            sent = SentRow(record, entry)
            key, uid = sent.key, sent.user_id
            if outcome == UNKNOWN_SEEN and key not in self.compared:
                self._count_pending(sent)
                continue
            log = {"airtable_record_id": key, "hub_id": uid, "subject": self.subject(*split_key(key)), "field": SENT_ROW}
            pair = self.writer.records.get(key)
            linked = (
                pair is not None
                and pair.base is not None
                and pair.hub_id == uid
                and pair.managed_assignment_id is not None
                and pair.managed_assignment_id == sent.assignment_id
            )
            if outcome == UNKNOWN_SEEN:
                self.counts["airtable_writes_confirmed"] += 1
                self.writer.log("airtable_write_confirmed", **log, old_value=entry.get("kind"), new_value=key)
                reason = None if linked else sent_markers.REASON_SEEN
            else:
                self.writer.log(sent_markers.ACTION_NOT_CREATED, **log, old_value=entry.get("kind"), new_value=entry.get("cause"))
                reason = sent_markers.REASON_NOT_CREATED
            if reason is not None and self._assignment_of(sent) is not None:
                sent_markers.end_marker(record, reason)
            else:
                self.db.delete(record)
        self.db.flush()

    def settle_sent(self) -> None:
        """Markers no pair settled this run (both modes). A SIMULATED one is
        over when the assignment changed (or is gone) or Airtable got the
        pair by itself; else it is pending, unless its switch is on now (D23:
        `scan_added` asks about it again). An `unknown` one that this run
        could not settle (`_decide_unknown`) is counted and waits."""
        for t in list(self.sent_rows):
            if t.unknown:
                self._count_pending(t)
                continue
            if t.key in self.pair_keys or not self._still_as_sent(t):
                self.writer.log(
                    "airtable_write_superseded",
                    airtable_record_id=t.key,
                    hub_id=t.user_id,
                    subject=self.subject(*split_key(t.key)),
                    field=SENT_ROW,
                    old_value="simulated",
                )
                self._forget_row(t, reason="superseded")
                continue
            if self._reopens_row(t):
                continue  # D23: `scan_added` asks about it again
            self._count_pending(t)
        self.commit()

    def _reopens_row(self, sent: SentRow) -> bool:
        """D23: a simulated create whose switch is on now. Not a put-back
        (`_put_back_pending`), nor a move whose old pair Airtable still has
        (`_move_in_transit`)."""
        return sent.simulated and not sent.put_back and sent.from_key not in self.pair_keys and self._reopened(sent.entry)

    # ── 2-way: assignments made by hand (§5.7.3; 2W-8) ──────────────────

    def scan_added(self) -> None:
        """`assignment_hub_added`: one item per (person, program) where an
        admin gave a role by hand and Airtable has no row (the module
        docstring has the rules). 2-way only; holds nothing. Everything else
        is only counted: `hub_assignments_not_listable`, or
        `hub_assignments_kept` for a pair kept after Airtable dropped it.

        2W-9A (§5.17): one that is automatic (`_automatic`) is handed to
        `Additions.send_all` instead. D23: a SIMULATED create whose switch is
        on now is asked about again; its entry stays, so it is never sent by
        a run."""
        if not self.two_way:
            return
        people, writer = self.people, self.writer
        employees = {uid: rid for rid, (uid, _name, deleted) in people.linked.items() if not deleted}
        reopened = {t.assignment_id for t in self.sent_rows if self._reopens_row(t)}
        sent_keys = {t.key for t in self.sent_rows if t.assignment_id not in reopened}
        sent_ids = {t.assignment_id for t in self.sent_rows} - reopened
        sent_once, asked = self._sent_once()
        listed: dict[str, list[RoleAssignmentV2]] = {}
        for row in self.db.query(RoleAssignmentV2).filter(RoleAssignmentV2.source != SYNC_SOURCE).order_by(RoleAssignmentV2.id):
            if row.id in sent_ids:
                continue  # sent already: pending (counted there)
            employee = employees.get(row.user_id)
            programs = self.scopes.programs_of(row.scope_id)
            if (
                row.source != "manual"  # the default (User, Hub) pair
                or employee is None
                or employee not in people.in_users
                or people.get(employee).status != "ok"
                or not programs
                or not self.designations.get(row.role_id)
            ):
                self.counts["hub_assignments_not_listable"] += 1
                continue
            keys = [pair_key(employee, p) for p in programs]
            if any(k in sent_keys for k in keys):
                continue  # another role of the pair was sent: pending
            if any(KEPT_AFTER_DELETE in (writer.records[k].hub_sent or {}) for k in keys if k in writer.records):
                self.counts["hub_assignments_kept"] += 1
                continue
            # In Airtable (the hand-made row is just extra Hub access), or it
            # was once: a record of a pair gone from Airtable (owner,
            # 2026-11-24: kept in 1-way, or removed, is not listed again).
            if any(k in self.pair_keys or k in writer.records for k in keys):
                self.counts["hub_assignments_not_listable"] += 1
                continue
            listed.setdefault(keys[0], []).append(row)
        for key, rows in listed.items():
            employee, program = split_key(key)
            assignments = [{**(writer.describe_row(r) or {}), "designations": list(self.designations[r.role_id])} for r in rows]
            payload = {
                "employee_record_id": employee,
                "program_record_id": program,
                "user_id": rows[0].user_id,
                "person_name": people.name(employee),
                "program_name": self.scopes.programs.get(program),
                "assignments": assignments,
                "choices": [ACCEPT_HUB, "keep_hub"],
            }
            if len(rows) == 1:
                payload["hub"] = writer.describe_row(rows[0])
                payload["designations"] = assignments[0]["designations"]
            # Keep in Hub only: until an assignment of the pair changes
            # (its id + its role; owner, 2026-11-24).
            inputs = {"assignments": sorted([r.id, r.role_id] for r in rows)}
            subject, uid = self.subject(employee, program), rows[0].user_id

            def ask(payload: dict, *, key: str = key, inputs: dict = inputs, subject: str = subject, uid: int = uid) -> str:
                answer = self._raise(
                    key, HUB_ADDED, inputs=inputs, payload=payload, subject=subject, user_id=uid, spent=(ACCEPT_HUB,)
                )
                if answer is None:
                    self.counts["hub_assignments_added"] += 1
                return self.book.last_outcome

            again = any(r.id in reopened for r in rows)
            if not again and self._automatic(key, rows, assignments, sent_once, asked):
                refused = self.additions.refusal(self.book, key, HUB_ADDED, inputs)
                if refused is None:
                    self._queue(key, rows[0], assignments[0], payload, subject, ask)
                    continue
                payload["refused"] = refused
            if ask(payload) == "opened" and again:
                self._log_reopened(key, uid, subject, SENT_ROW)
        self.commit()
        if self.additions is not None and self.to_send:
            self.additions.send_all(self, self.to_send)

    # ── 2-way: additions the run sends itself (§5.17, 2W-9A) ────────────

    def _sent_once(self) -> tuple[set[int], set[int]]:
        """Assignments sent once without arriving (`SENT_ONCE`), and those an
        admin ever answered about: neither is automatic again."""
        if self.additions is None or self.additions.since is None:
            return set(), set()
        from app.services.airtable_sync.additions import asked_assignments

        marked = {
            r.hub_id
            for r in self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity == ASSIGNMENT_HUB)
            if sent_markers.sent_once_of(r.hub_sent) is not None
        }
        # ... and those whose `unknown` marker this run ends (its slim marker
        # is written in the step's last commit).
        return marked | self.ended_once, asked_assignments(self.db, HUB_ADDED, REMOVED)

    def _automatic(self, key: str, rows: list[RoleAssignmentV2], assignments: list[dict], sent_once: set[int], asked: set[int]) -> bool:
        """Whether a run may create the pair's row by itself: ONE hand-made
        role with ONE Designation, given after 2-way was switched on, and
        nothing was ever decided about it. A grant by delegation counts like
        an admin's (owner, 2026-11-25)."""
        row = rows[0]
        return (
            self.additions is not None
            and len(rows) == 1
            and len(assignments[0]["designations"]) == 1
            and self.additions.is_new(row.created_at)
            and row.id not in sent_once
            and row.id not in asked
            and not self.book.ever_answered(key, HUB_ADDED)
        )

    def _queue(self, key: str, row: RoleAssignmentV2, shown: dict, payload: dict, subject: str, ask: Callable[[dict], Any]) -> None:
        from app.services.airtable_sync import two_way
        from app.services.airtable_sync.additions import Addition

        uid = row.user_id

        def send(get_writer, log, actor) -> dict:
            return two_way.send_assignment_added(
                self.db, key=key, user_id=uid, shown=shown, data={}, subject=subject, get_writer=get_writer,
                log=lambda action, **kw: log(ENTITY, action, **kw), actor=actor,
            )

        self.to_send.append(
            Addition(
                table="program_roles", created_at=row.created_at, order=row.id, entity=ENTITY, rid=key, kind=HUB_ADDED,
                field="", subject=subject, hub_id=uid, payload=payload, send=send, ask=ask,
            )
        )

    # ── removals ────────────────────────────────────────────────────────

    def _removal(
        self, key: str, row: RoleAssignmentV2, uid: int, subject: str, *, reason: str, inputs: dict,
        designation: str | None = None, legacy: dict | None = None,
    ) -> None:
        """`assignment_removed` for a sync row the sync no longer wants; a
        remembered Remove / Keep is applied. A remembered Accept Hub ("put it
        back") is spent: the row it created is settled or gone, so it is
        asked again; never a keep, never a remove, never a write."""
        writer = self.writer
        log = {"airtable_record_id": key, "hub_id": uid, "subject": subject}
        employee, program = split_key(key)
        payload = {
            "reason": reason,  # gone / dont_sync
            "employee_record_id": employee,
            "program_record_id": program,
            "designation": designation,
            "user_id": uid,
            "assignment": writer.describe_row(row),
            "choices": ["remove", "keep"],
        }
        if reason == "gone" and self.two_way:
            payload.update(self._put_back_offer(key, row))
        answer = self._raise(key, REMOVED, inputs=inputs, legacy=legacy, payload=payload, subject=subject, user_id=uid, spent=(ACCEPT_HUB,))
        if answer is None:
            self.counts["removals"] += 1
            self.counts["held"] += 1
        elif answer[0] == "remove":
            writer.remove(key, row, log=log)
        elif answer[0] == "keep":
            writer.keep_as_manual(key, row, log=log)
            if reason == "gone" and self.two_way:
                writer.mark_kept(key)
        else:  # an answer this kind never applies by itself: hold, never guess
            self.counts["held"] += 1

    def _put_back_offer(self, key: str, row: RoleAssignmentV2) -> dict:
        """What Accept Hub ("put it back", §5.7.4) may send for a pair gone
        from Airtable: the Designation the pair had, or the ones of the row's
        current role when an admin changed it since. Nothing when the program
        is not in this run's table, or the row is on another scope."""
        employee, program = split_key(key)
        base = self.writer.records[key].base or {}
        out: dict = {"person_name": self.people.name(employee), "program_name": self.scopes.programs.get(program)}
        if program not in self.scopes.programs or row.scope_id != base.get("scope_id"):
            return out
        if row.role_id == base.get("role_id") and base.get("designation"):
            out["designations"] = [base["designation"]]
        else:
            self._add_designations(out, row.role_id)
            if out.get("reason") == NO_DESIGNATION:  # `reason` is this kind's own key
                del out["reason"]
        return out

    def _put_back_pending(self, key: str, uid: int) -> bool:
        """A put back that still waits (its marker, kind `put_back`, on the
        assignment's `hub:` record): the pair is not in Airtable, and is
        neither asked about, retired nor removed. A simulated one is over
        once the Hub's row changed, or (D23) its switch is on now; an unknown
        one waits until a run settles it (`_decide_unknown`), which takes it
        out of `sent_rows`: then the removal is asked about again."""
        sent = next((t for t in self.sent_rows if t.put_back and t.key == key and t.user_id == uid), None)
        if sent is None:
            return False
        if sent.unknown:
            self._count_pending(sent)
            return True
        if not self._still_as_sent(sent):
            self.writer.log(
                "airtable_write_superseded",
                airtable_record_id=sent.key,
                hub_id=uid,
                subject=self.subject(*split_key(sent.key)),
                field=SENT_ROW,
                old_value="simulated",
            )
            self._forget_row(sent)
            return False
        if self._reopened(sent.entry):  # D23: "put it back" is asked again
            self._log_reopened(sent.key, uid, self.subject(*split_key(sent.key)), SENT_ROW)
            self._forget_row(sent)
            return False
        self._count_pending(sent)
        return True

    def _gone_sent(self, key: str, record: AirtableSyncRecordV2, uid: int, subject: str) -> None:
        """Rule 2 for a pair gone from Program Roles: a sent delete is
        confirmed (`airtable_write_confirmed`; the pair then retires quietly,
        its Hub row being gone already); a Designation sent or kept for the
        pair is over. Real runs only clear it. No other key is read."""
        sent = record.hub_sent if isinstance(record.hub_sent, dict) else {}
        keys = [k for k in (SENT_DESIGNATION, SENT_DELETE) if isinstance(sent.get(k), dict)]
        if not keys:
            return
        log = {"airtable_record_id": key, "hub_id": uid, "subject": subject}
        entry = sent.get(SENT_DELETE)
        if isinstance(entry, dict) and not entry.get("kept"):
            self.counts["airtable_writes_confirmed"] += 1
            self.writer.log("airtable_write_confirmed", **log, field="row", old_value=entry.get("designation"), new_value="deleted")
        entry = sent.get(SENT_DESIGNATION)
        if isinstance(entry, dict) and not entry.get("kept"):
            self.writer.log("airtable_write_superseded", **log, field="designation", old_value=entry.get("value"), new_value=None)
        if not self.ctx.dry_run:
            remaining = {k: v for k, v in sent.items() if k not in keys}
            record.hub_sent = remaining or None

    def detect_removed(self, seen: set[str]) -> None:
        """Recorded pairs (and pairs with open items) gone from Program
        Roles. People out of Users (`user_deleted`), soft-deleted or
        unlinked ones are never asked about; held people are carried."""
        writer, book = self.writer, self.book
        for key in sorted((set(writer.records) | book.open_record_ids()) - seen):
            employee, program = split_key(key)
            person = self.people.get(employee) if employee in self.people.in_users else Person("not_in_users")
            if person.status == "held":
                continue
            book.evaluate(key, PAIR_KINDS)
            record = writer.records.get(key)
            if person.status != "ok" or record is None or record.hub_id is None or record.hub_id != person.user_id:
                continue
            uid, subject = person.user_id, self.subject(employee, program)
            if self._put_back_pending(key, uid):
                self.commit()
                continue
            self._gone_sent(key, record, uid, subject)
            if record.base is None and record.managed_assignment_id is None:
                continue  # retired
            row = writer.managed_row(key, uid)
            manager = writer.other_manager(key, uid)
            try:
                if manager is not None:
                    # Another pair gives the row (the same move in the Hub
                    # and in Airtable): nothing to ask, the row is its.
                    writer.retire(key, hub_id=uid, subject=subject, field="managed_by", new_value=manager)
                elif row is None or row.source != SYNC_SOURCE:
                    # An admin removed it already: agreed.
                    writer.retire(key, hub_id=uid, subject=subject)
                else:
                    self._removal(key, row, uid, subject, reason="gone", inputs={"reason": "gone", "last_seen_run_id": record.last_seen_run_id}, designation=(record.base or {}).get("designation"))
            except (IntegrityError, RbacGraphError) as exc:
                self.refused(exc, key, subject, uid)
                continue
            self.commit()
        self.commit()

    def run(self) -> dict:
        pairs: dict[str, list[SnapshotRecord]] = {}
        for rec in self.ctx.snapshot.program_roles:
            self.counts["records"] += 1
            employee = (rec.fields.get("employee_record_id") or "").strip()
            program = (rec.fields.get("program_record_id") or "").strip()
            if not employee or not program:
                self.counts["skipped"] += 1
                self.writer.log("skipped_no_record_id", airtable_record_id=pair_key(employee, program) if employee or program else None, new_value=rec.api_id)
                continue
            multiple = [f for f, v in (("employee_record_id", employee), ("program_record_id", program)) if "," in v]
            if multiple:
                # An id field holding several ids (the middleware sends
                # arrays, MW17) reads as "recA, recB": a key that matches
                # nobody. Skipped and logged (plan §3.4). Record ids never
                # hold a comma.
                self.counts["skipped_multiple_record_ids"] += 1
                self.writer.log("skipped_multiple_record_ids", field=", ".join(multiple), new_value=rec.api_id)
                continue
            pairs.setdefault(pair_key(employee, program), []).append(rec)
        self.commit()
        self.pair_keys = set(pairs)
        self._decide_unknown()
        for key, rows in pairs.items():
            self.sync_pair(key, rows)
        self.detect_removed(set(pairs))
        self.settle_sent()
        self.scan_added()
        if not self.ctx.dry_run and (self.counts["replaced"] or self.counts["removed"]):
            self.ctx.state[ACCESS_REMOVED] = True  # the runner sweeps the locks once
        if self.ctx.dry_run:
            # The people this preview would give at least one pair: its
            # default check can't read their (would-be) assignments (MW7).
            self.ctx.state[PAIRED_PEOPLE] = set(self.writer.given)
        finished = self.book.finish()
        # Last, in the step's last commit: a step that failed before this
        # line leaves every `unknown` marker as it was.
        self._apply_unknown()
        out = dict(self.counts)
        out.update(finished)
        self.commit()
        return dict(sorted(out.items()))


def program_roles_step(ctx: RunContext) -> dict:
    return _ProgramRolesStep(ctx).run()
