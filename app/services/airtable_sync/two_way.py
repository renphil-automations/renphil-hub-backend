"""The 2-way sync's Hub side (AI Docs/plan_airtable_two_way_sync_2026-11-14.md;
on the middleware since AI Docs/plan_airtable_middleware_2026-12-10.md §5).

  - the MODE as a resolution reads it (`is_two_way`), and which open items
    offer `accept_hub` in 2-way (`offers_accept_hub`, added to an item's
    choices at read time, so items gain and lose it with the mode, §3.2)
  - every write to Airtable an Accept Hub click or a run's automatic
    addition makes: scope names, new clusters (and programs, while the
    sink's constant allows them), cluster links, Designations, deleted,
    new, put back and moved Program Roles rows, and the Users row of a
    person made in the Hub. All of them go through ONE
    writer (`make_writer`) on the middleware sink: this module sends nothing
    itself
  - HR fields are NOT written: the middleware has no update for Users, so
    Accept Hub on an HR item is refused (`accept_hub_hr`) and never offered
  - Rule 2's memory (§5.3): `hub_sent` on the sync record, and the `hub:`
    records for things with no Airtable record yet
  - Rule 1 (the Hub side of a CHANGE is exactly "Keep current": the base
    moves only when a run reads the value back) is kept by the caller for
    names, links, Designations and deletes

A CREATE is different since the middleware: the row is linked by the id the
create returns, in the same commit as the write (the scope gets its Record
ID and its sync record, the assignment becomes the sync's with its pair
record), but only when one read shows that row with a "Record ID" equal to
that id (`AirtableWriter.linkable_row_id`). Otherwise nothing is linked and a
later run links it by its name or pair. A create that was only simulated, or
whose answer never arrived (`outcome_unknown`), leaves a marker instead
(`sent_markers`); the unknown one is written in its own commit after the
rollback (`AirtableSyncError.after_rollback`) and is never sent again by
itself.

A click, in order (one transaction; the router commits, or rolls back on an
AirtableSyncError):
  1. the lock and the busy checks (resolutions.resolve_item); the item is
     open and offers `accept_hub`, which it only does in 2-way
  2. FRESH Hub state: what the item showed must still hold, else 409
     `item_stale` (`side: "hub"`)
  3. the Airtable row, found by reading its table through the sink; it must
     still hold what the item showed, else 409 `item_stale`
     (`side: "airtable"`). The sink reads the row once more just before it
     writes: its `airtable_changed` is reported as the same `item_stale`
  4. the write, or its simulation when the table is not live
  5. `hub_sent`, the log row, then the caller's Hub side
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import (
    DEFAULT_SYNC_MODE,
    HUB_RECORD_ENTITIES,
    AirtableSyncItemV2,
    AirtableSyncRecordV2,
    AirtableSyncSettingsV2,
)
from app.db_v2.models.role_assignment import RoleAssignmentV2
from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2
from app.db_v2.models.user import UserV2
from app.services.airtable_sync import airtable_reader, airtable_writer, middleware_sink, normalize, notifications
from app.services.airtable_sync import sent_markers
from app.services.airtable_sync.airtable_writer import (
    AIRTABLE_RECORD_AMBIGUOUS,
    AIRTABLE_RECORD_NOT_FOUND,
    SIMULATED,
    WRITTEN,
    AirtableWriter,
    LocatedRow,
    Sink,
    WriteResult,
)
from app.services.airtable_sync.scopes_step import (
    ADD,
    DROPPED_PREFIX,
    EDGE_REMOVED,
    HUB_ADDED,
    HUB_CHANGED,
    HUB_CREATED,
    HUB_EDGE_ADDED,
    HUB_EDGE_REMOVED,
    LINK_KINDS,
    REMOVE,
    ROW,
    SCOPE_HUB,
    SYNC_EDGE,
    contradicted_links,
    edge_mark,
    full_link_list,
    real_link_entries,
    link_entries,
    link_key,
    name_key,
)
from app.services.airtable_sync.program_roles_step import (
    ASSIGNMENT_HUB,
    CONFLICT as ASSIGNMENT_CONFLICT,
    ENTITY as PAIR_ENTITY,
    HUB_ADDED as ASSIGNMENT_HUB_ADDED,
    HUB_CHANGED as ASSIGNMENT_HUB_CHANGED,
    HUB_MOVED as ASSIGNMENT_HUB_MOVED,
    HUB_REMOVED as ASSIGNMENT_HUB_REMOVED,
    KEPT_AFTER_DELETE,
    NO_DESIGNATION,
    REMOVED as ASSIGNMENT_REMOVED,
    SENT_DELETE,
    SENT_DESIGNATION,
    SENT_MOVE,
    SENT_ROW,
    SYNC_SOURCE,
    designations_for_role,
    claims_on,
    taken_over,
    pair_key,
    split_key,
)
from app.services.airtable_sync.settings_service import SETTINGS_ROW_ID, AirtableSyncError, normalize_designation
from app.services.airtable_sync.users_step import ENTITY as USER_ENTITY
from app.services.airtable_sync.users_step import PERSON_VALUES, USER_HUB, USER_HUB_ADDED, USERS_TABLE
from app.services.airtable_sync.users_step import hub_key as user_hub_key

TWO_WAY = "two_way"
ACCEPT_HUB = "accept_hub"

FIELD_CONFLICT = "field_conflict"
EMAIL_CHANGE = "work_email_change_signed_in"

# Scope names (2W-4, §5.6.1): both kinds offer Accept Hub, for clusters and
# programs. `scope_name_hub_changed` is the first "Changed in the Hub" kind.
SCOPE_NAME_CONFLICT = "scope_name_conflict"
SCOPE_NAME_HUB_CHANGED = HUB_CHANGED
SCOPE_NAME_KINDS = frozenset({SCOPE_NAME_CONFLICT, SCOPE_NAME_HUB_CHANGED})
# A cluster or program made in the Hub (2W-5, §5.6.3): Accept Hub creates the row.
SCOPE_HUB_ADDED = HUB_ADDED
HUB_CHANGE_KINDS = notifications.HUB_CHANGE_KINDS  # one list (notes count them as "Hub changes")
SCOPE_ENTITIES = ("cluster", "program")
# Assignments (2W-7, §5.7.1, §5.7.2): on the pair. Accept Hub writes the
# row's Designation, or deletes the row when the Hub row is gone.
# 2W-8: or moves it, when the Hub row is on another program.
ASSIGNMENT_KINDS = frozenset({ASSIGNMENT_CONFLICT, ASSIGNMENT_HUB_CHANGED, ASSIGNMENT_HUB_REMOVED, ASSIGNMENT_HUB_MOVED})
OP_DESIGNATION = "designation"
OP_DELETE = "delete"
OP_CREATE = "create"  # 2W-8
OP_MOVE = "move"  # 2W-8

# HR fields Accept Hub never sent, even while it existed (§5.5). Kept for the
# readers of old items and log rows.
EXCLUDED_HR_FIELDS = frozenset({"headshot", "is_fellow", "name"})

# Accept Hub on an HR item is withdrawn: the middleware has no update for the
# Users table (owner, 2026-12-14).
HR_ACCEPT_HUB_WITHDRAWN = "The Hub can't change HR fields in Airtable. Use Accept Airtable, or change the field in Airtable."
# 2-way has no writer while the sync reads Airtable directly (owner,
# 2026-12-14). Raised with `airtable_reader.TWO_WAY_SOURCE_CODE`. Defined
# once, with the guard (`airtable_reader.two_way_source_problem`).
DIRECT_SOURCE_REFUSAL = airtable_reader.DIRECT_SOURCE_REFUSAL

# Production builds a MiddlewareSink from settings. Tests set this to return
# an in-memory sink (`SINK_FACTORY(settings, profile)`): nothing is ever sent
# from the test suite.
SINK_FACTORY: Callable[[Any, str], Sink] | None = None

LogFn = Callable[..., Any]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------
# Who sends (2W-9A, §5.17)
# ---------------------------------------------------------

SYNC_RUN = "sync run"


@dataclass(frozen=True)
class Actor:
    """Who a write is recorded as: the admin of a click (with its item), or
    the run itself."""

    by: str | None
    item_id: int | None = None
    run_id: int | None = None

    @classmethod
    def click(cls, item: AirtableSyncItemV2, actor_email: str | None) -> Actor:
        return cls(actor_email, item_id=item.id)

    @classmethod
    def run(cls, run_id: int) -> Actor:
        return cls(SYNC_RUN, run_id=run_id)

    @property
    def is_run(self) -> bool:
        return self.run_id is not None

    def stamp(self) -> dict:
        """The actor's part of a `hub_sent` entry."""
        out: dict[str, Any] = {"by": self.by, "item_id": self.item_id}
        return {**out, "run_id": self.run_id} if self.is_run else out


# ---------------------------------------------------------
# The mode, and what is offered
# ---------------------------------------------------------


def sync_mode(db: Session) -> str:
    """The stored mode, read without creating the settings row (a GET must
    not write)."""
    row = db.get(AirtableSyncSettingsV2, SETTINGS_ROW_ID)
    return (row.sync_mode if row is not None else None) or DEFAULT_SYNC_MODE


def is_two_way(db: Session) -> bool:
    return sync_mode(db) == TWO_WAY


def accept_hub_problem(settings: Any) -> str | None:
    """Why Accept Hub is not offered in 2-way with these settings, or None:
    exactly when `make_writer` would refuse (the direct source, or a source
    that can't be read; owner 2026-12-18). A test sink (`SINK_FACTORY`) lets
    the direct source through, as it does for `make_writer`."""
    problem = airtable_reader.two_way_source_problem(settings)
    if problem is None:
        return None
    try:
        airtable_reader.sync_source(settings)
    except airtable_reader.AirtableSyncConfigError:
        return problem
    return None if SINK_FACTORY is not None else problem


def hr_field_of(item: AirtableSyncItemV2) -> str | None:
    """The HR field an item is about: its `field` for a conflict, Work
    Email for E1; None for any other kind."""
    if item.kind == FIELD_CONFLICT:
        return item.field or None
    if item.kind == EMAIL_CHANGE:
        return "work_email"
    return None


def offers_accept_hub(item: AirtableSyncItemV2) -> bool:
    """Whether an open item offers Accept Hub in 2-way mode: scope names,
    Hub-made scopes, cluster links and assignments. Never an HR item (a
    field conflict, a Work Email change): the Hub can't write HR fields."""
    if item.kind in SCOPE_NAME_KINDS or item.kind == SCOPE_HUB_ADDED:
        return item.entity in SCOPE_ENTITIES and bool(((item.payload or {}).get("hub") or "").strip())
    if item.kind == USER_HUB_ADDED:  # a person made in the Hub (§5.9): needs both names and the address
        payload = item.payload or {}
        return (
            item.entity == USER_ENTITY
            and not payload.get("seen_in_airtable")  # the Hub once read this address in Airtable
            and all(isinstance(payload.get(key), str) and payload[key].strip() for key in ("first_name", "last_name", "work_email"))
        )
    if item.kind in LINK_KINDS:  # 2W-6, §5.6.4: on the program, field = the cluster
        payload = item.payload or {}
        return item.entity == "program" and bool(item.field) and payload.get("program_scope_id") is not None
    if item.kind == ASSIGNMENT_HUB_ADDED:  # 2W-8, §5.7.3: on the pair
        return item.entity == PAIR_ENTITY and bool((item.payload or {}).get("assignments"))
    if item.kind == ASSIGNMENT_REMOVED:  # 2W-8, §5.7.4: "put it back", never for Don't sync
        payload = item.payload or {}
        return item.entity == PAIR_ENTITY and payload.get("reason") == "gone" and bool(payload.get("designations"))
    if item.kind in ASSIGNMENT_KINDS:  # 2W-7, §5.7: on the pair
        return item.entity == PAIR_ENTITY and assignment_op(item) is not None
    return False


def assignment_op(item: AirtableSyncItemV2) -> str | None:
    """What Accept Hub does for an assignment item (§5.7), or None when it
    isn't offered: `delete` the Airtable row when the Hub row is gone
    (`assignment_hub_removed`, an `assignment_conflict` with no Hub row);
    `designation` (write the Hub role's Designation) when the Hub row is on
    the pair's scope and a Designation is mapped to its role;
    `move` (2W-8, D13) when the step found the Hub row on another program
    the row can be moved to (`payload.move`). Any other Hub row on another
    scope: not offered."""
    payload = item.payload or {}
    airtable = payload.get("airtable")
    if item.kind not in ASSIGNMENT_KINDS or not isinstance(airtable, dict):
        return None
    hub = payload.get("hub")
    if item.kind == ASSIGNMENT_HUB_REMOVED or (item.kind == ASSIGNMENT_CONFLICT and hub is None):
        return OP_DELETE
    if not isinstance(hub, dict) or hub.get("scope_id") is None:
        return None
    if hub["scope_id"] != airtable.get("scope_id"):
        return OP_MOVE if isinstance(payload.get("move"), dict) and payload.get("designations") else None
    return OP_DESIGNATION if payload.get("designations") else None


# ---------------------------------------------------------
# Rule 2: what the Hub sent (§5.3)
# ---------------------------------------------------------


def hub_record_id(hub_id: int) -> str:
    """The key of a `hub:` sync record (§5.3): `hub:<hub id>`."""
    return f"hub:{int(hub_id)}"


def hub_record(db: Session, entity: str, hub_id: int, *, create: bool = False) -> AirtableSyncRecordV2 | None:
    """The `hub:` record of something the Hub made that has no Airtable
    record yet (a new scope, person or assignment). Its own entity
    (`scope_hub` / `user_hub` / `assignment_hub`), so no step's "deleted from
    Airtable" check ever reads it. Deleted once the thing is linked
    (`drop_hub_record`)."""
    if entity not in HUB_RECORD_ENTITIES:
        raise ValueError(f"{entity!r} is not a hub record entity")
    rid = hub_record_id(hub_id)
    record = db.query(AirtableSyncRecordV2).filter_by(entity=entity, airtable_record_id=rid).one_or_none()
    if record is None and create:
        record = AirtableSyncRecordV2(entity=entity, airtable_record_id=rid, hub_id=int(hub_id))
        db.add(record)
        db.flush()
    return record


def drop_hub_record(db: Session, entity: str, hub_id: int) -> bool:
    """Delete the `hub:` record once the thing is linked (its normal record
    takes over). True when there was one."""
    record = hub_record(db, entity, hub_id)
    if record is None:
        return False
    db.delete(record)
    db.flush()
    return True


def remember_sent(record: AirtableSyncRecordV2, key: str, entry: dict) -> None:
    """Store one `hub_sent` entry (a new dict, so the JSON column is seen as
    changed)."""
    record.hub_sent = {**(record.hub_sent or {}), key: entry}


def forget_sent(record: AirtableSyncRecordV2, *keys: str) -> None:
    remaining = {k: v for k, v in (record.hub_sent or {}).items() if k not in keys}
    record.hub_sent = remaining or None


def remember_kept(record: AirtableSyncRecordV2, key: str, value: Any, *, item_id: int | None, actor_email: str | None) -> None:
    """"Keep current is remembered" (§5.3): Keep current on a 2-way item
    that offered Accept Hub. Nothing was sent; the entry only stops the next
    run asking again ("Changed in the Hub") about the same decision, and
    goes once the Hub value changes or the two sides agree."""
    remember_sent(
        record,
        key,
        {"value": value, "kept": True, "simulated": False, "at": _utc_now().isoformat(), "by": actor_email, "item_id": item_id},
    )


# ---------------------------------------------------------
# The writer
# ---------------------------------------------------------


def make_writer(settings: Any, *, profile: str = middleware_sink.PROFILE_CLICK) -> AirtableWriter:
    """One writer per click (`profile="click"`) or per run (`"run"`):
    settings are read once, here (`get_settings()` is not cached).

    Refused before anything is built (`airtable_reader.two_way_source_problem`):
      - a source setting that can't be read (fail closed), always
      - the direct source: 2-way has no writer there. (Tests inject an
        in-memory sink through `SINK_FACTORY`, which is the only way past.)
    Both refusals carry `airtable_reader.TWO_WAY_SOURCE_CODE`; a run's
    additions stop at the first one (additions.py).

    The middleware source builds the real sink. Its writes are live only
    with AIRTABLE_MIDDLEWARE_WRITES=on and the table's switch
    (`airtable_writer.simulated_reason`); otherwise it reads, checks and
    returns a simulated result."""
    try:
        source = airtable_reader.sync_source(settings)
    except airtable_reader.AirtableSyncConfigError as exc:
        raise AirtableSyncError(airtable_reader.TWO_WAY_SOURCE_CODE, str(exc)) from None
    if source != airtable_reader.SOURCE_MIDDLEWARE and SINK_FACTORY is None:
        raise AirtableSyncError(airtable_reader.TWO_WAY_SOURCE_CODE, DIRECT_SOURCE_REFUSAL)
    if SINK_FACTORY is not None:
        return AirtableWriter(SINK_FACTORY(settings, profile))
    return AirtableWriter(middleware_sink.MiddlewareSink(middleware_sink.build_sink_config(settings), profile=profile))


def _stale(what: str, **details: Any) -> AirtableSyncError:
    # `side` (2W-4): which check refused it, "hub" or "airtable".
    return AirtableSyncError(
        "item_stale",
        f"The {what} changed since this item was raised. The next run refreshes or closes it.",
        **details,
    )


@contextmanager
def _stale_if_changed(what: str, **details: Any) -> Iterator[None]:
    """The sink read the row again just before writing and found it changed
    (`airtable_changed`): for a click or an addition that is today's
    `item_stale` on the Airtable side. Nothing was written."""
    try:
        yield
    except AirtableSyncError as exc:
        if exc.code != middleware_sink.AIRTABLE_CHANGED:
            raise
        raise _stale(what, side="airtable", **details, changed=exc.details.get("fields")) from exc


# ---------------------------------------------------------
# Before any call: the item still shows the last run's read (phase C-3)
# ---------------------------------------------------------
#
# A run refreshes an open item's payload every time it raises it again, and
# supersedes it when Airtable's side changed, so the item's Airtable side
# equals the record's `latest_airtable` (the same run wrote both). A click
# checks that first, before any call: a value that differs, is missing on
# either side, or has a shape that can't be compared is `item_stale`
# (`side: "airtable"`), which the next run raises again. Never an error,
# never a pass (owner, 2026-12-18). Only the fields the click writes from
# are compared, normalised as the steps compare them; they are the Hub's
# own logical names, which no key switch changed.


def _stale_vs_latest(what: str, field: str, shown: Any, now: Any) -> AirtableSyncError:
    return _stale(what, field=field, shown=shown, now=now, side="airtable", reason="not_latest_read")


def _check_latest_name(record: AirtableSyncRecordV2, shown: Any) -> None:
    """A scope name item: what it showed as Airtable's name, against the
    record's last read."""
    latest = record.latest_airtable if isinstance(record.latest_airtable, Mapping) else None
    now = latest.get("name") if latest is not None else None
    if not isinstance(shown, str) or not isinstance(now, str) or normalize.text(shown) != normalize.text(now):
        raise _stale_vs_latest("Airtable name", "name", shown, now)


def _check_latest_clusters(record: AirtableSyncRecordV2 | None, shown: Any) -> None:
    """A cluster link item: the program's cluster list it showed, against
    the program record's last read (as sets: the order is Airtable's)."""
    latest = record.latest_airtable if record is not None and isinstance(record.latest_airtable, Mapping) else None
    now = latest.get("cluster_record_ids") if latest is not None else None

    def ids(value: Any) -> frozenset[str] | None:
        if not isinstance(value, (list, tuple)) or not all(isinstance(c, str) for c in value):
            return None
        return frozenset(value)

    a, b = ids(shown), ids(now)
    if a is None or b is None or a != b:
        raise _stale_vs_latest("Airtable cluster list", "cluster", shown, now)


def _check_latest_pair(record: AirtableSyncRecordV2, key: str, shown: Any) -> None:
    """A Program Roles item: the pair and the Designation it showed
    (`payload["airtable"]`), against the pair record's last read."""
    latest = record.latest_airtable if isinstance(record.latest_airtable, Mapping) else None
    employee, program = split_key(key)
    shown_designation = shown.get("designation") if isinstance(shown, Mapping) else None
    now = latest.get("designation") if latest is not None else None
    if (
        latest is None
        or latest.get("employee_record_id") != employee
        or latest.get("program_record_id") != program
        or not isinstance(shown_designation, str)
        or not isinstance(now, str)
        or normalize_designation(shown_designation) != normalize_designation(now)
    ):
        raise _stale_vs_latest("Airtable Designation", "designation", shown_designation, now)


def _check_row_id(record: AirtableSyncRecordV2, row_id: str | None) -> None:
    """R19, Q7 (owner 2026-12-18): the pair's row found now must be one the
    last run read for the pair (`latest_airtable["row_ids"]`), else the row
    was replaced since: `item_stale` (`side: "airtable"`, reason
    `row_replaced`). SKIPPED, never refused, when the record has no usable
    `row_ids` (read before R19, or not a non-empty list of ids)."""
    latest = record.latest_airtable if isinstance(record.latest_airtable, Mapping) else None
    known = latest.get(sent_markers.ROW_IDS) if latest is not None else None
    if not isinstance(known, list) or not known or not all(isinstance(r, str) for r in known):
        return
    if row_id not in known:
        raise _stale("Airtable row", field="row", side="airtable", reason="row_replaced", now=row_id)


def _seen_run(db: Session, entity: str, actor: Actor) -> int | None:
    """`last_seen_run_id` of a record made at a write: the run that wrote
    it, or for a click the last run that saw the entity (so the record
    counts among "what the last run read", `_latest_records`)."""
    if actor.is_run:
        return actor.run_id
    return db.query(func.max(AirtableSyncRecordV2.last_seen_run_id)).filter(AirtableSyncRecordV2.entity == entity).scalar()


def _label(entity: str) -> str:
    return airtable_writer.LABELS[entity]


def _keep_unknown(
    exc: AirtableSyncError, *, hub_entity: str, hub_id: int, entry_of: Callable[[str | None], dict], log: Callable[[dict], Any]
) -> None:
    """A create whose answer never arrived (`outcome_unknown`): the row may
    exist. The caller's transaction is rolled back, so the marker and its
    log row are written by `exc.after_rollback`, in their own commit (the
    router for a click, `Additions._failed` for a run). Any other error is
    left alone (`write_unconfirmed` leaves no marker)."""
    if exc.code != middleware_sink.OUTCOME_UNKNOWN:
        return
    cause = exc.details.get("cause")

    def keep(session: Session) -> None:
        entry = entry_of(cause if isinstance(cause, str) else None)
        sent_markers.set_marker(hub_record(session, hub_entity, hub_id, create=True), entry)
        log(entry)

    exc.after_rollback = keep


def log_after_rollback(exc: AirtableSyncError, log: Callable[..., Any], *what: str, **kw: Any) -> None:
    """Keep ONE log row of a click that fails although Airtable changed, or
    may have: the click's transaction is rolled back, its log rows with it,
    so this one is written by `exc.after_rollback`, in its own commit (the
    router). Only for the answer history (plan_airtable_answer_history §5):
    the item stays open and a retry works as before. `what`: the log's own
    positional arguments (the entity where it takes one, then the action).

      ACTION_PARTIAL      one row changed for real, the next one failed
                          (`alias_write_failed`, `move_delete_failed`);
                          `unclear`: that next one may be applied too
      ACTION_UNCONFIRMED  a change or delete with no clear reply"""

    def keep(_session: Session) -> None:
        log(*what, **kw)

    exc.after_rollback = keep


def unconfirmed_value(exc: AirtableSyncError) -> dict | None:
    """A change or delete that failed but may be in Airtable, for its log
    row: the table and row it was sent to, and why the reply was not clear.
    A `write_unconfirmed`, or a server error or lost connection the writer
    marked (`may_be_applied`). None for any other error: nothing changed."""
    said = exc.details if exc.code == middleware_sink.WRITE_UNCONFIRMED else exc.may_be_applied
    return None if said is None else {k: said[k] for k in ("target", "row_id", "cause", "status") if k in said}


def keep_unconfirmed(exc: AirtableSyncError, log: Callable[..., Any], **kw: Any) -> None:
    """A refused click whose rename, cluster list, Designation or delete may
    be in Airtable (`unconfirmed_value`): one log row is kept
    (`log_after_rollback`). Any other refusal is left alone."""
    value = unconfirmed_value(exc)
    if value is not None and exc.after_rollback is None:
        log_after_rollback(exc, log, sent_markers.ACTION_UNCONFIRMED, **kw, new_value=value)


# ---------------------------------------------------------
# HR fields: withdrawn
# ---------------------------------------------------------


def accept_hub_hr(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: LogFn,
    actor_email: str | None,
) -> dict:
    """Accept Hub on `field_conflict` / E1: refused, always, before anything
    is read. The middleware has no update for the Users table, so the Hub
    can't change an HR field in Airtable. (`offers_accept_hub` no longer
    offers it; this is the backstop for a stale screen or a direct call.)"""
    raise AirtableSyncError("invalid_choice", HR_ACCEPT_HUB_WITHDRAWN, field=hr_field_of(item))


# ---------------------------------------------------------
# Scope names (2W-4, §5.6.1)
# ---------------------------------------------------------

_TABLE_LABELS = {"cluster": "Clusters", "program": "Programs"}


class _ScopeRow:
    """One Airtable row a scope-name click renames: the scope's own row, or
    a cluster's C2 alias row in the programs table."""

    def __init__(self, entity: str, rid: str, record: AirtableSyncRecordV2, expected: Any, *, alias_of: str | None = None):
        self.entity = entity
        self.rid = rid
        self.record = record
        self.expected = expected  # the name the item showed / last read
        self.alias_of = alias_of
        self.table = airtable_writer.SCOPE_ENTITIES[entity]  # the sink's entity
        self.located: LocatedRow | None = None
        self.before: Any = None
        self.write: str | None = None

    def out(self) -> dict:
        return {
            "entity": self.entity,
            "airtable_record_id": self.rid,
            "row_id": self.located.row_id if self.located is not None else None,
            "airtable_before": self.before,
            "write": self.write,
            "alias": self.alias_of is not None,
        }


def _latest_records(db: Session, entity: str) -> list[AirtableSyncRecordV2]:
    """The records the last run of that entity saw (rows since gone from
    Airtable are left out)."""
    latest = (
        db.query(func.max(AirtableSyncRecordV2.last_seen_run_id)).filter(AirtableSyncRecordV2.entity == entity).scalar()
    )
    if latest is None:
        return []
    return (
        db.query(AirtableSyncRecordV2)
        .filter(AirtableSyncRecordV2.entity == entity, AirtableSyncRecordV2.last_seen_run_id == latest)
        .order_by(AirtableSyncRecordV2.id)
        .all()
    )


def alias_records(db: Session, cluster_rid: str) -> list[AirtableSyncRecordV2]:
    """The C2 alias rows of a cluster: program records whose base says they
    ARE that cluster (scopes_step._alias), as the last Programs run saw them."""
    return [
        r
        for r in _latest_records(db, "program")
        if isinstance(r.base, dict) and r.base.get("is_cluster") and r.base.get("cluster_record_id") == cluster_rid
    ]


def _refuse_name_clash(db: Session, name: str, own: set[str]) -> None:
    """A name another Airtable row already has (as the last run read it)
    would make that row the cluster's alias, or be held as taken (A-2, K3):
    409 `name_in_use_in_airtable`. No Airtable call."""
    key = name_key(name)
    for entity in SCOPE_ENTITIES:
        for r in _latest_records(db, entity):
            other = (r.latest_airtable or {}).get("name")
            if r.airtable_record_id not in own and isinstance(other, str) and name_key(other) == key:
                raise AirtableSyncError(
                    "name_in_use_in_airtable",
                    f"{name!r} is already the name of another row in the Airtable {_TABLE_LABELS[entity]} table "
                    f"({other!r}). Sending it would mix the two rows up.",
                    name=name,
                    table=entity,
                    airtable_record_id=r.airtable_record_id,
                )


def accept_hub_scope_name(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: Callable[..., Any],
    actor_email: str | None,
) -> dict:
    """Accept Hub on `scope_name_conflict` / `scope_name_hub_changed` (§5.4,
    §5.6.1): the Hub's name goes to the row's Name.

    `log(entity, action, **kw)` (the resolution log: a cluster's alias row is
    logged under `program`). Raises AirtableSyncError (409, the router rolls
    back) for every refusal and writer error. Returns what was done, for
    `resolution_data`; the caller applies the Hub side (Rule 1).

      2. fresh Hub state: the scope (the cluster, for an alias item) is still
         linked to the record, and its name is still what the item showed
      3. the name is not another Airtable row's (`name_in_use_in_airtable`)
      4. every row read FIRST, by its Record ID (the scope's row, then for a
         cluster its C2 alias rows): already the Hub's name → that row is
         skipped (`airtable_already_equal`); otherwise it must still hold
         what the item showed, else `item_stale` (`side: "airtable"`)
      5. write (or simulate): the cluster first, then its alias rows. A
         failure after a row was written fails the click with
         `alias_write_failed`; the next click finds the cluster equal and
         retries only the alias row
      6. `hub_sent["name"]` on each row's record, the log rows
    """
    if item.kind not in SCOPE_NAME_KINDS or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    payload = item.payload or {}
    rid, entity = item.airtable_record_id, item.entity
    alias_of = payload.get("alias_of") if item.kind == SCOPE_NAME_HUB_CHANGED else None

    # ── 2. fresh Hub state ───────────────────────────────────────────────
    scope = db.get(ScopeV2, item.hub_id) if item.hub_id is not None else None
    if scope is None or scope.airtable_record_id != (alias_of or rid):
        raise _stale("scope")
    hub = scope.name
    if hub != payload.get("hub"):
        raise _stale("Hub name", field="name", shown=payload.get("hub"), now=hub, side="hub")
    if not (hub or "").strip():  # the Hub never allows it (§5.9)
        raise AirtableSyncError("invalid_value", "A scope name is never sent empty.", field="name")
    record = db.query(AirtableSyncRecordV2).filter_by(entity=entity, airtable_record_id=rid).one_or_none()
    if record is None:
        raise _stale("sync record")
    _check_latest_name(record, payload.get("airtable"))

    rows = [_ScopeRow(entity, rid, record, payload.get("airtable"), alias_of=alias_of)]
    own = {rid}
    if alias_of is not None:
        own |= {alias_of} | {r.airtable_record_id for r in alias_records(db, alias_of)}
    elif entity == "cluster":
        for ar in alias_records(db, rid):
            rows.append(_ScopeRow("program", ar.airtable_record_id, ar, (ar.latest_airtable or {}).get("name"), alias_of=rid))
            own.add(ar.airtable_record_id)

    # ── 3. no other Airtable row has the name ────────────────────────────
    _refuse_name_clash(db, hub, own)

    # ── 4. every row read first ──────────────────────────────────────────
    writer = make_writer(settings)
    for row in rows:
        row.located = writer.locate(row.table, row.rid, ["name"])
        row.before = normalize.text(row.located.value("name"))
        if row.before == hub:
            row.write = "already_equal"
        elif row.before != row.expected:
            raise _stale(
                "Airtable name", field="name", shown=row.expected, now=row.before, side="airtable", airtable_record_id=row.rid
            )

    # ── 5. write (cluster first) and 6. remember ─────────────────────────
    done: list[_ScopeRow] = []
    for row in rows:
        common = {"airtable_record_id": row.rid, "hub_id": scope.id, "subject": item.subject, "field": "name"}
        if row.write == "already_equal":
            log(row.entity, "airtable_already_equal", **common, old_value=row.before, new_value=hub)
            continue
        try:
            with _stale_if_changed("Airtable name", field="name", shown=row.expected, airtable_record_id=row.rid):
                result = writer.update_located(row.located, {"name": hub})
        except AirtableSyncError as exc:
            if not done:
                raise
            first = done[0]
            how = "renamed in Airtable" if first.write == WRITTEN else "simulated (test mode)"
            failed = AirtableSyncError(
                "alias_write_failed",
                f"The cluster's row was {how}, but renaming its alias row in the Programs table failed: {exc.message} "
                "Nothing was saved in the Hub. Answer again to retry: a row that already has the Hub's name is not "
                "written again.",
                cause=exc.code,
                airtable_record_id=row.rid,
                written=[r.rid for r in done],
                first_write=first.write,
                **{k: v for k, v in exc.details.items() if k == "status"},
            )
            if first.write == WRITTEN:
                log_after_rollback(
                    failed, log, first.entity, sent_markers.ACTION_PARTIAL, airtable_record_id=first.rid, hub_id=scope.id, subject=item.subject,
                    field="name", old_value=first.before,
                    new_value={
                        "table": _label(first.table), "row_id": first.located.row_id, "name": hub,
                        "written": [r.rid for r in done], "failed": row.rid, "cause": exc.code,
                        "unclear": unconfirmed_value(exc) is not None,
                    },
                )
            raise failed from exc
        row.write = result.status
        done.append(row)
        entry = {
            "value": hub,
            "sent": dict(result.sent),
            "airtable_before": row.before,
            "simulated": result.simulated,
            "at": _utc_now().isoformat(),
            "by": actor_email,
            "item_id": item.id,
            "table": row.table,
            "row_id": row.located.row_id,
        }
        if row.alias_of is not None:
            entry["alias_of"] = row.alias_of
        remember_sent(row.record, "name", entry)
        log(
            row.entity,
            "airtable_written" if result.written else "airtable_write_simulated",
            **common,
            old_value=row.before,
            new_value={"table": _label(row.table), "row_id": row.located.row_id, "sent": dict(result.sent)},
        )

    writes = [r.write for r in rows]
    if all(w == "already_equal" for w in writes):
        overall = "already_equal"
    elif SIMULATED in writes:
        overall = SIMULATED
    else:
        overall = WRITTEN
    return {
        "field": "name",
        "sent": hub,
        "airtable_before": rows[0].before,
        "write": overall,
        "row_id": rows[0].located.row_id,
        "rows": [r.out() for r in rows],
    }


# ---------------------------------------------------------
# A cluster or program made in the Hub (2W-5, §5.6.3, §5.8)
# ---------------------------------------------------------


def accept_hub_scope_added(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: Callable[..., Any],
    actor_email: str | None,
) -> dict:
    """Accept Hub on `scope_hub_added`: create the scope's row. `log(entity,
    action, **kw)` (the resolution log). Raises AirtableSyncError (409, the
    router rolls back) for every refusal and writer error. Returns what was
    done, for `resolution_data`. The steps are `send_scope_added`'s."""
    if item.kind != SCOPE_HUB_ADDED or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    return send_scope_added(
        db,
        entity=item.entity,
        scope_id=item.hub_id,
        shown_name=(item.payload or {}).get("hub"),
        key=item.airtable_record_id,
        subject=item.subject,
        get_writer=lambda: make_writer(settings),
        log=log,
        actor=Actor.click(item, actor_email),
    )


def send_scope_added(
    db: Session,
    *,
    entity: str,
    scope_id: int | None,
    shown_name: Any,
    key: str,
    subject: str | None,
    get_writer: Callable[[], AirtableWriter],
    log: Callable[..., Any],
    actor: Actor,
) -> dict:
    """Create a Hub-made scope's row, for the click and for a run's automatic
    addition (2W-9A). `shown_name`: the Hub name the item showed, or the run
    read.

      2. fresh Hub state: the scope still exists, is still unlinked, has the
         item's type and name, else `item_stale` (`side: "hub"`). A marker
         on its `hub:` record refuses it too: an `unknown` one always (never
         sent again by itself), a `simulated` one unless the table is live
         now (D23: its item came back)
      3. the name is not another Airtable row's, as the last runs read them
         (`name_in_use_in_airtable`)
      4. a program is refused while the sink's constant keeps program
         creates off (`program_create_off`), before any read. Then the
         create, after one read shows no row of the table has the name
         (`airtable_record_exists`): Name, Origin `Hub`, and for a program
         the ids of the clusters it is already linked to
      5. written and linkable: the scope gets the row's id as its Record ID
         and its sync record, in this very commit; the `hub:` record goes.
         Written but not linkable (the Record ID safety rule): an `unknown`
         marker, a later run links it by name. Simulated: a `simulated`
         marker. The log row
    An `outcome_unknown` create rolls everything back and leaves its marker
    through `after_rollback`."""
    # ── 2. fresh Hub state ───────────────────────────────────────────────
    scope = db.get(ScopeV2, scope_id) if scope_id is not None else None
    if (
        scope is None
        or scope.type != entity
        or scope.is_universal
        or scope.is_public
        or scope.is_system
        or scope.airtable_record_id is not None
    ):
        raise _stale("scope", side="hub")
    hub = scope.name
    if hub != shown_name:
        raise _stale("Hub name", field="name", shown=shown_name, now=hub, side="hub")
    if not (hub or "").strip():  # the Hub never allows it (§5.9)
        raise AirtableSyncError("invalid_value", "A scope name is never sent empty.", field="name")
    record = hub_record(db, SCOPE_HUB, scope.id)
    marker = sent_markers.marker_of(record.hub_sent) if record is not None else None  # an old entry is ignored
    if sent_markers.is_unknown(marker):
        raise _stale("scope", side="hub", reason="already_sent")  # it may exist: the next run tells

    # ── 3. no other Airtable row has the name ────────────────────────────
    _refuse_name_clash(db, hub, set())

    # ── 4. create (or simulate) ──────────────────────────────────────────
    writer = get_writer()
    table = airtable_writer.SCOPE_ENTITIES[entity]
    writer.refuse_program_create(table)
    if marker is not None and not writer.is_live(table):
        raise _stale("scope", side="hub", reason="already_sent")  # already simulated, and it would be again
    # A program is created with the ids of the clusters it is already LINKED
    # to (D29). None linked yet → none sent.
    clusters = linked_clusters_of(db, scope.id) if entity == "program" else []
    cells = writer.cells(table, writer.scope_values(table, hub, clusters))
    stamp = actor.stamp()
    scope_pk = scope.id
    common = {"airtable_record_id": key, "hub_id": scope_pk, "subject": subject, "field": ROW}

    def marker_entry(outcome: str, cause: str | None = None) -> dict:
        return sent_markers.scope_marker(
            outcome, table=table, scope_type=entity, name=hub, scope_id=scope_pk, clusters=clusters, sent=cells,
            stamp=stamp, cause=cause,
        )

    try:
        result = writer.create_scope(table, hub, clusters)
    except AirtableSyncError as exc:
        _keep_unknown(
            exc,
            hub_entity=SCOPE_HUB,
            hub_id=scope_pk,
            entry_of=lambda cause: marker_entry(sent_markers.UNKNOWN, cause),
            log=lambda entry: log(
                entity, sent_markers.ACTION_OUTCOME_UNKNOWN, **common, old_value=None,
                new_value={"table": _label(table), "sent": dict(cells), "cause": entry.get("cause"), "clusters": clusters},
            ),
        )
        raise

    # ── 5. link it, or remember it (Rule 2), and log (§5.12) ─────────────
    row_id = writer.linkable_row_id(result)
    linked = row_id is not None and _link_created_scope(db, scope, entity, row_id, hub, clusters, actor)
    if linked:
        drop_hub_record(db, SCOPE_HUB, scope.id)
    else:
        outcome = sent_markers.SIMULATED if result.simulated else sent_markers.UNKNOWN
        cause = None if result.simulated else sent_markers.CAUSE_NOT_LINKED
        sent_markers.set_marker(hub_record(db, SCOPE_HUB, scope.id, create=True), marker_entry(outcome, cause))
    log(
        entity,
        "airtable_written" if result.written else "airtable_write_simulated",
        **common,
        old_value=None,
        new_value={
            "table": _label(table), "row_id": result.row_id, "sent": dict(result.sent), "created": True,
            "clusters": clusters, "linked": linked,
        },
    )
    if linked:
        log(entity, "linked", airtable_record_id=row_id, hub_id=scope.id, subject=subject, old_value=hub, new_value=row_id)
    return {
        "field": ROW,
        "sent": hub,
        "write": result.status,
        "row_id": result.row_id,
        "created": True,
        "linked": linked,
        "type": entity,
        "table": _label(table),
        "origin": airtable_writer.ORIGIN_HUB_VALUE,
        "fields": dict(result.sent),
        "clusters": clusters,
    }


def _link_created_scope(
    db: Session, scope: ScopeV2, entity: str, row_id: str, name: str, clusters: list[str], actor: Actor
) -> bool:
    """Link a scope to the row a create just made: the row's id is its
    Record ID. The sync record is made with it (base and latest), so the
    next run reads the scope as linked and agreed on its name. False, and
    nothing changed, when that id is somehow known to the Hub already (never
    link twice: a later run sorts it out by name)."""
    taken = db.query(ScopeV2.id).filter(ScopeV2.airtable_record_id == row_id).first()
    known = db.query(AirtableSyncRecordV2.id).filter_by(entity=entity, airtable_record_id=row_id).first()
    if taken is not None or known is not None:
        return False
    latest: dict[str, Any] = {"record_id": row_id, "name": name}
    base: dict[str, Any] = {"name": name}
    if entity == "program":
        latest["cluster_record_ids"] = list(clusters)
        base[HUB_CREATED] = True  # a program the Hub created is never a C2 alias (scopes_step)
    db.add(
        AirtableSyncRecordV2(
            entity=entity,
            airtable_record_id=row_id,
            hub_id=scope.id,
            base=base,
            latest_airtable=latest,
            last_seen_run_id=_seen_run(db, entity, actor),
        )
    )
    scope.airtable_record_id = row_id  # Origin stays "Hub"
    scope.updated_at = _utc_now()
    db.flush()
    return True


# ---------------------------------------------------------
# A person made in the Hub (middleware plan §5.9; 2-way plan §5.18)
# ---------------------------------------------------------

NAMES_MISSING = "names_missing"
EMAIL_IN_USE_IN_AIRTABLE = "email_in_use_in_airtable"
# The four values a Users row is created with, as the item shows them.
_PERSON_FIELDS = PERSON_VALUES


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _person_values(user: UserV2) -> dict[str, str | None]:
    return {
        "first_name": _text(user.first_name),
        "last_name": _text(user.last_name),
        "work_email": (_text(user.work_email) or "").lower() or None,
        "alias_email": (_text(user.alias_email) or "").lower() or None,
    }


def _refuse_address_clash(db: Session, addresses: list[str]) -> None:
    """A person is never created with an address an Airtable Users row
    holds, or once held, as Work Email or Alias Email: every `user` sync
    record counts, also the one of a row the Hub no longer reads (it may
    still be in Airtable, hidden from the Hub; owner, 2026-12-20). No call
    is made. The scan does not offer Accept Hub for such a person
    (`seen_in_airtable`); this is the backstop. The writer checks the table
    again just before it creates."""
    wanted = {a.casefold() for a in addresses}
    for record in db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity == USER_ENTITY).order_by(AirtableSyncRecordV2.id):
        latest = record.latest_airtable or {}
        held = {v.strip().casefold() for v in (latest.get("work_email"), latest.get("alias_email")) if isinstance(v, str) and v.strip()}
        if held & wanted:
            raise AirtableSyncError(
                EMAIL_IN_USE_IN_AIRTABLE,
                "The Hub has seen this address in the Airtable Users table before. Check Airtable: this person may already be there.",
                airtable_record_id=record.airtable_record_id,
            )


# What counts as "Airtable refused this person" (owner, 2026-12-28): an answer
# of the middleware about them (its HTTP status), or the writer's duplicate
# check. Never a stale item, missing names, a general failure or an unclear
# reply.
_REFUSED_STATUSES = frozenset({403, 405, 422})
_REFUSED_CODES = frozenset(
    {
        middleware_sink.FIELD_NOT_WRITABLE,
        middleware_sink.MIDDLEWARE_REFUSED,
        middleware_sink.OPERATION_NOT_ALLOWED,
        airtable_writer.INVALID_VALUE,
    }
)


def _refuses_person(exc: AirtableSyncError) -> bool:
    if exc.code == airtable_writer.AIRTABLE_RECORD_EXISTS:
        return True
    return exc.code in _REFUSED_CODES and exc.details.get("status") in _REFUSED_STATUSES


def person_refusal(refused: Mapping[str, Any], values: Mapping[str, Any], *, live: bool) -> dict:
    """`payload.refused` of a person's item, for a click and a run alike: the
    reason, the four values that were refused (a change of any of them clears
    it) and whether the attempt was live (a simulated one never blocks a live
    run)."""
    return {**refused, "live": live, "values": {field: values.get(field) for field in _PERSON_FIELDS}}


def _keep_person_refusal(exc: AirtableSyncError, item: AirtableSyncItemV2, *, live: bool, actor_email: str | None) -> None:
    """A click Airtable refused leaves the reason on its item, so a run knows
    of it and leaves the person to an admin. Written after the click's
    rollback, in its own commit, only while the item is still open."""
    item_id = item.id
    refused = person_refusal(
        {"code": exc.code, "message": exc.message, "by": actor_email}, item.payload or {}, live=live
    )

    def keep(session: Session) -> None:
        row = session.get(AirtableSyncItemV2, item_id, with_for_update=True, populate_existing=True)
        if row is not None and row.status == "open":
            row.payload = {**(row.payload or {}), "refused": refused}

    exc.after_rollback = keep


def accept_hub_user_added(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: Callable[..., Any],
    actor_email: str | None,
) -> dict:
    """Accept Hub on `user_hub_added`: create the person's Users row.
    `log(entity, action, **kw)` (the resolution log). Raises
    AirtableSyncError (409, the router rolls back) for every refusal and
    writer error. Returns what was done, for `resolution_data`. The steps
    are `send_user_added`'s. A refusal about this person is kept on the item
    (`_keep_person_refusal`)."""
    if item.kind != USER_HUB_ADDED or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    payload = item.payload or {}
    try:
        return send_user_added(
            db,
            user_id=item.hub_id,
            shown={"name": payload.get("hub"), **{key: payload.get(key) for key in _PERSON_FIELDS}},
            key=item.airtable_record_id,
            subject=item.subject,
            get_writer=lambda: make_writer(settings),
            log=log,
            actor=Actor.click(item, actor_email),
        )
    except AirtableSyncError as exc:
        if _refuses_person(exc):
            live = airtable_writer.is_live(settings, airtable_writer.SWITCH_USERS)
            _keep_person_refusal(exc, item, live=live, actor_email=actor_email)
        raise


def send_user_added(
    db: Session,
    *,
    user_id: int | None,
    shown: Mapping[str, Any],
    key: str,
    subject: str | None,
    get_writer: Callable[[], AirtableWriter],
    log: Callable[..., Any],
    actor: Actor,
) -> dict:
    """Create the Users row of a person made in the Hub, for the click and
    for a run (a person whose "Sync to Airtable" is on). `shown`: the four
    values the item showed, or the run read (First Name, Last Name, Work
    Email, Alias Email), and the person's `name` with them.

      2. fresh Hub state: the person still exists, is live, has no Airtable
         record, their "Sync to Airtable" is not off (for a run: it is
         still on), and their name and the four values are the ones shown,
         else `item_stale` (`side: "hub"`). Without both
         names nothing can be created (`names_missing`: the Hub never splits
         a full name). A marker on their `hub:` record refuses it too: an
         `unknown` one always (never sent again by itself), a `simulated`
         one unless the table is live now (its item came back, or the
         person is on and the run sends them, MW56)
      3. no Airtable Users row holds one of the addresses, as the last runs
         read them (`email_in_use_in_airtable`), before any call
      4. the create, after one read shows no row with one of the addresses
         (`airtable_record_exists`): First Name, Last Name, Work Email, and
         Alias Email when there is one. Never "Name" (a formula), never
         another field. NOTHING in the Users table can be changed or deleted
         from the Hub afterwards
      5. written and linkable: the person gets the row's id as their Record
         ID and their sync record (base = what was sent, plus the Hub's
         name: Airtable builds "Name" from the two names, and a different
         result is applied to the Hub by the next run), in this very commit;
         the `hub:` record goes. Written but not linkable: an `unknown`
         marker, a later run links the person by their address. Written,
         linked or not: "Sync to Airtable" is set to on (the admin's decision). Simulated: a
         `simulated` marker, and NOTHING about the person changes (MW56).
         The log row
    An `outcome_unknown` create rolls everything back and leaves its marker
    through `after_rollback`."""
    # ── 2. fresh Hub state ───────────────────────────────────────────────
    user = db.get(UserV2, user_id) if user_id is not None else None
    if user is None or user.is_deleted or user.airtable_record_id is not None:
        raise _stale("person", side="hub")
    if user.send_to_airtable is False:
        raise _stale("person", side="hub", reason="switched_off")
    if actor.is_run and user.send_to_airtable is not True:
        raise _stale("person", side="hub", reason="not_on")  # changed under the run: only "on" lets it send
    now = _person_values(user)
    for field in _PERSON_FIELDS:
        was = _text(shown.get(field))
        if field.endswith("_email") and was is not None:
            was = was.lower()
        if was != now[field]:
            raise _stale("person", field=field, shown=shown.get(field), now=now[field], side="hub")
    # The name the item showed, when it showed one (a click always does):
    # the agreed base takes the Hub's name, so it must be the one the admin saw.
    if "name" in shown and _text(shown.get("name")) != _text(user.name):
        raise _stale("person", field="name", shown=shown.get("name"), now=user.name, side="hub")
    if now["work_email"] is None:
        raise AirtableSyncError("invalid_value", "A person is never created without a Work Email.", field="work_email")
    if now["first_name"] is None or now["last_name"] is None:
        raise AirtableSyncError(
            NAMES_MISSING,
            "This person needs a First Name and a Last Name before they can be created in Airtable.",
            missing=[f for f in ("first_name", "last_name") if now[f] is None],
        )
    record = hub_record(db, USER_HUB, user.id)
    marker = sent_markers.marker_of(record.hub_sent) if record is not None else None
    if sent_markers.is_unknown(marker):
        raise _stale("person", side="hub", reason="already_sent")  # the row may exist: the next run tells

    # ── 3. no other Airtable row has one of the addresses ────────────────
    addresses = [a for a in (now["work_email"], now["alias_email"]) if a]
    _refuse_address_clash(db, addresses)

    # ── 4. create (or simulate) ──────────────────────────────────────────
    writer = get_writer()
    if marker is not None and not writer.is_live(USERS_TABLE):
        raise _stale("person", side="hub", reason="already_sent")  # already simulated, and it would be again
    first, last, work, alias = (now[f] for f in _PERSON_FIELDS)
    cells = writer.cells(USERS_TABLE, writer.user_values(first, last, work, alias))
    stamp = actor.stamp()
    user_pk, name = user.id, user.name
    common = {"airtable_record_id": key, "hub_id": user_pk, "subject": subject, "field": ROW}

    def marker_entry(outcome: str, cause: str | None = None) -> dict:
        return sent_markers.user_marker(
            outcome, name=name, user_id=user_pk, work_email=work, alias_email=alias, sent=cells, stamp=stamp, cause=cause
        )

    try:
        result = writer.create_user(first, last, work, alias)
    except AirtableSyncError as exc:
        _keep_unknown(
            exc,
            hub_entity=USER_HUB,
            hub_id=user_pk,
            entry_of=lambda cause: marker_entry(sent_markers.UNKNOWN, cause),
            log=lambda entry: log(
                USER_ENTITY, sent_markers.ACTION_OUTCOME_UNKNOWN, **common, old_value=None,
                new_value={"table": _label(USERS_TABLE), "sent": dict(cells), "cause": entry.get("cause")},
            ),
        )
        raise

    # ── 5. link the person, or remember the send (Rule 2), and log ───────
    row_id = writer.linkable_row_id(result)
    linked = row_id is not None and _link_created_user(db, user, row_id, now, actor)
    if linked:
        drop_hub_record(db, USER_HUB, user.id)
    else:
        outcome = sent_markers.SIMULATED if result.simulated else sent_markers.UNKNOWN
        cause = None if result.simulated else sent_markers.CAUSE_NOT_LINKED
        sent_markers.set_marker(hub_record(db, USER_HUB, user.id, create=True), marker_entry(outcome, cause))
    if result.written:  # a simulated write changes nothing about the person (MW56)
        user.send_to_airtable = True
        user.updated_at = _utc_now()
    log(
        USER_ENTITY,
        "airtable_written" if result.written else "airtable_write_simulated",
        **common,
        old_value=None,
        new_value={"table": _label(USERS_TABLE), "row_id": result.row_id, "sent": dict(result.sent), "created": True, "linked": linked},
    )
    if linked:
        log(USER_ENTITY, "linked", airtable_record_id=row_id, hub_id=user.id, subject=subject, field="created", new_value=row_id)
    return {
        "field": ROW,
        "sent": name,
        "write": result.status,
        "row_id": result.row_id,
        "created": True,
        "linked": linked,
        "table": _label(USERS_TABLE),
        "fields": dict(result.sent),
    }


def _link_created_user(db: Session, user: UserV2, row_id: str, sent: Mapping[str, str | None], actor: Actor) -> bool:
    """Link a person to the row a create just made: the row's id is its
    Record ID. The sync record is made with what was sent as the agreed base
    (hr_fields' canonical form: trimmed text, lower-cased addresses, None
    for a blank), plus the Hub's own name for "Name", which Airtable builds
    by itself. False, and nothing changed, when that id is somehow known to
    the Hub already (never link twice: a later run links by the address)."""
    taken = db.query(UserV2.id).filter(UserV2.airtable_record_id == row_id).first()
    known = db.query(AirtableSyncRecordV2.id).filter_by(entity=USER_ENTITY, airtable_record_id=row_id).first()
    if taken is not None or known is not None:
        return False
    name = _text(user.name)
    agreed = {"name": name, **{field: sent[field] for field in _PERSON_FIELDS}}
    db.add(
        AirtableSyncRecordV2(
            entity=USER_ENTITY,
            airtable_record_id=row_id,
            hub_id=user.id,
            base=dict(agreed),
            latest_airtable={"record_id": row_id, **{k: v for k, v in agreed.items() if v is not None}},
            last_seen_run_id=_seen_run(db, USER_ENTITY, actor),
        )
    )
    user.airtable_record_id = row_id
    db.flush()
    return True


def linked_clusters_of(db: Session, program_id: int) -> list[str]:
    """The Record IDs (`scopes.airtable_record_id`) of the LINKED Cluster
    scopes a program is under, in edge order. Nothing is looked up."""
    rows = (
        db.query(ScopeV2.airtable_record_id)
        .join(ScopeEdgeV2, ScopeEdgeV2.parent_scope_id == ScopeV2.id)
        .filter(ScopeEdgeV2.child_scope_id == program_id, ScopeV2.type == "cluster", ScopeV2.airtable_record_id.isnot(None))
        .order_by(ScopeEdgeV2.id)
        .all()
    )
    return list(dict.fromkeys(r[0] for r in rows))


# ---------------------------------------------------------
# Cluster links (2W-6, §5.6.4, D18, D27)
# ---------------------------------------------------------

_LINK_LABELS = {
    HUB_EDGE_ADDED: "the cluster link",
    HUB_EDGE_REMOVED: "the removed cluster link",
    EDGE_REMOVED: "the cluster link",
}


def accept_hub_cluster_link(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: Callable[..., Any],
    actor_email: str | None,
) -> dict:
    """Accept Hub on `cluster_edge_hub_added`, `cluster_edge_hub_removed` and
    `cluster_edge_removed` ("put it back"): ONE update of the program's row,
    holding the program's FULL intended list of cluster Record IDs (the
    update replaces the whole list). `log(entity, action, **kw)` (the
    resolution log). Raises AirtableSyncError (409, the router rolls back)
    for every refusal and writer error. Returns what was done, for
    `resolution_data`; the caller applies the Hub side (Rule 1). The steps
    are `send_cluster_link`'s."""
    if item.kind not in LINK_KINDS or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    payload = item.payload or {}
    return send_cluster_link(
        db,
        kind=item.kind,
        rid=item.airtable_record_id,
        crid=item.field,
        program_id=payload.get("program_scope_id") or item.hub_id,
        shown_clusters=payload.get("cluster_record_ids"),
        subject=item.subject,
        get_writer=lambda: make_writer(settings),
        log=log,
        actor=Actor.click(item, actor_email),
        check_latest=True,
    )


def send_cluster_link(
    db: Session,
    *,
    kind: str,
    rid: str,
    crid: str,
    program_id: int,
    shown_clusters: Any,
    subject: str | None,
    get_writer: Callable[[], AirtableWriter],
    log: Callable[..., Any],
    actor: Actor,
    check_latest: bool = False,
) -> dict:
    """Send one cluster link, for the click and for a run's automatic
    addition (2W-9A). `check_latest` (a click): the list the item showed
    must be the program record's last read (`_check_latest_clusters`),
    checked after the Hub state and before any call.

      2. fresh Hub state: the program and the cluster are still linked to
         the item's records, the cluster is a Cluster scope, and the edge is
         still there (an add, a put-back: a SYNC edge) or still gone (a
         removal), else `item_stale` (`side: "hub"`)
      3. the program's row read by its Record ID: its cluster list must
         equal what the item showed (`side: "airtable"`). Several links of
         one program may be sent between two runs, so a list that differs
         from what the item showed only by what the Hub itself sent since
         (`hub_sent`) is not stale. (For a run the very change being sent
         may be there already.) A WRITTEN add / remove of ANOTHER cluster
         that the live list no longer shows was changed in Airtable since
         (a written change is in Airtable at once): `item_stale` too
         (`reason: "sent_link_changed"`), never folded back in. For a click
         that entry is then dropped, in its own commit after the rollback,
         so the next run asks about that link again
      4. the full list: the live list + pending adds − pending removes
         (`hub_sent` on the program's record) ± this change; already equal
         to the live list → `airtable_already_equal`, no write. Once the
         scopes switch is on, SIMULATED entries are part of no list (D23);
         a written entry the live list agrees with changes nothing, so only
         a simulated entry ever adds to (or takes from) a simulated list
      5. ONE update of the list (an empty list empties it), or its
         simulation. The sink checks the list once more just before
      6. `hub_sent["cluster:<id>"]` on the program's `program` record, the
         log row with the full list sent"""
    op = REMOVE if kind == HUB_EDGE_REMOVED else ADD

    # ── 2. fresh Hub state ───────────────────────────────────────────────
    program = db.get(ScopeV2, program_id)
    if program is None or program.airtable_record_id != rid or program.type != "program":
        raise _stale("program", side="hub")
    cluster = db.query(ScopeV2).filter(ScopeV2.airtable_record_id == crid).one_or_none()
    if cluster is None or cluster.type != "cluster":
        raise _stale("cluster", side="hub")
    edge = db.query(ScopeEdgeV2).filter_by(parent_scope_id=cluster.id, child_scope_id=program.id).one_or_none()
    if kind == HUB_EDGE_REMOVED:
        fresh = edge is None
    elif kind == EDGE_REMOVED:
        fresh = edge is not None and edge.source == SYNC_EDGE
    else:
        fresh = edge is not None
    if not fresh:
        raise _stale(_LINK_LABELS[kind], side="hub", cluster_record_id=crid)
    record = db.query(AirtableSyncRecordV2).filter_by(entity="program", airtable_record_id=rid).one_or_none()
    if record is None or record.hub_id != program.id:
        raise _stale("sync record")
    if check_latest:
        _check_latest_clusters(record, shown_clusters)
    entries = link_entries(record.hub_sent)

    # ── 3. the program's row, read now ───────────────────────────────────
    writer = get_writer()
    table = "programs"
    if writer.is_live(table):
        entries = real_link_entries(entries)
    row = writer.locate(table, rid, ["cluster_record_ids"])
    live = airtable_writer.record_ids(row.value("cluster_record_ids"))
    shown = [c for c in shown_clusters or [] if isinstance(c, str)]
    sent = {c: e.get("op") for c, e in entries.items() if not e.get("kept")}
    if actor.is_run:
        sent.setdefault(crid, op)  # the very change being sent is there already
    ours = {c for c in set(live) - set(shown) if sent.get(c) == ADD} | {c for c in set(shown) - set(live) if sent.get(c) == REMOVE}
    if set(live) ^ set(shown) != ours:
        raise _stale("Airtable cluster list", field="cluster", shown=shown, now=live, side="airtable")
    changed = contradicted_links(live, {c: e for c, e in entries.items() if c != crid})
    if changed:
        exc = _stale(
            "Airtable cluster list", field="cluster", shown=shown, now=live, side="airtable", reason="sent_link_changed",
            clusters=changed,
        )
        exc.after_rollback = _forget_changed_links(rid, {c: entries[c] for c in changed}, live, program.id, subject, log)
        raise exc

    # ── 4. the full list ─────────────────────────────────────────────────
    others = {c: e for c, e in entries.items() if c != crid}  # this change replaces its own entry
    intended = full_link_list(live, others, **({"add": crid} if op == ADD else {"remove": crid}))
    common = {"airtable_record_id": rid, "hub_id": program.id, "subject": subject, "field": "cluster"}
    if intended == live:
        log("program", "airtable_already_equal", **common, old_value=live, new_value=intended)
        return {"field": "cluster", "cluster": crid, "op": op, "sent": intended, "airtable_before": live,
                "write": "already_equal", "row_id": row.row_id}

    # ── 5. write (or simulate) ───────────────────────────────────────────
    with _stale_if_changed("Airtable cluster list", field="cluster", shown=shown):
        result = writer.update_located(row, {"cluster_record_ids": intended})

    # ── 6. remember it (Rule 2) and log (§5.12; F19: the full list) ──────
    remember_sent(record, link_key(crid), {
        "op": op, "list": intended, "airtable_before": live, "simulated": result.simulated, "at": _utc_now().isoformat(),
        **actor.stamp(), "table": table, "row_id": row.row_id,
        "cluster_scope_id": cluster.id,
    })
    log(
        "program",
        "airtable_written" if result.written else "airtable_write_simulated",
        **common,
        old_value={"cluster_record_ids": live},
        new_value={
            "table": _label(table), "row_id": row.row_id, "sent": dict(result.sent), "list": intended,
            "cluster": crid, "op": op,
        },
    )
    return {
        "field": "cluster",
        "cluster": crid,
        "op": op,
        "sent": intended,
        "airtable_before": live,
        "write": result.status,  # written / simulated
        "row_id": row.row_id,
    }


def _forget_changed_links(
    rid: str, changed: dict[str, dict], live: list[str], program_id: int, subject: str | None, log: Callable[..., Any]
) -> Callable[[Session], None]:
    """What a refused click still keeps (`AirtableSyncError.after_rollback`,
    its own commit): the WRITTEN link entries the live list contradicts are
    over, because Airtable changed them since. Dropped
    (`airtable_write_superseded`), so the next run compares those links
    afresh and asks about them, instead of counting them as pending for
    ever. A dropped ADD leaves the "Airtable dropped this link" mark, so a
    run never sends that link back by itself. Only an entry that is still the very one that was read."""

    def forget(session: Session) -> None:
        record = session.query(AirtableSyncRecordV2).filter_by(entity="program", airtable_record_id=rid).one_or_none()
        if record is None:
            return
        now = link_entries(record.hub_sent)
        for crid, entry in changed.items():
            if now.get(crid) != entry:
                continue
            forget_sent(record, link_key(crid))
            if entry.get("op") == ADD:
                # A hand-made link Airtable took off again: asked about,
                # never sent by a run (the mark of a link Airtable dropped).
                cluster = session.query(ScopeV2).filter(ScopeV2.airtable_record_id == crid).one_or_none()
                edge = (
                    session.query(ScopeEdgeV2).filter_by(parent_scope_id=cluster.id, child_scope_id=program_id).one_or_none()
                    if cluster is not None
                    else None
                )
                if edge is not None and edge.source != SYNC_EDGE:
                    remember_sent(record, DROPPED_PREFIX + crid, edge_mark(edge.id, edge.created_at))
            log(
                "program", "airtable_write_superseded", airtable_record_id=rid, hub_id=program_id, subject=subject, field="cluster",
                old_value={"cluster": crid, "op": entry.get("op")}, new_value={"cluster_record_ids": live},
            )

    return forget


# ---------------------------------------------------------
# Assignments (2W-7, §5.7.1, §5.7.2, D30)
# ---------------------------------------------------------


def mapped_designation(designations: list[str], data: Mapping[str, Any] | None = None) -> str:
    """Role → Designation (§5.7). A role is mapped to at most ONE
    Designation (MW28), so there is nothing to pick: none → 409
    `no_designation_mapped`; more than one (data from before that rule) is
    refused too, never guessed. A caller that still names one
    (`data.designation`) must name THAT one, else `invalid_data`: the Hub
    never sends another value than the one the admin asked for."""
    if not designations:
        raise AirtableSyncError(
            NO_DESIGNATION,
            "No Designation is mapped to this role, so there is nothing to send to Airtable.",
        )
    if len(designations) > 1:
        raise AirtableSyncError(
            NO_DESIGNATION,
            "Several Designations are mapped to this role, so the Hub can't tell which one to send to Airtable. "
            "Map the role to one Designation.",
            designations=list(designations),
        )
    asked = (data or {}).get("designation")
    if asked is not None and not (
        isinstance(asked, str) and normalize_designation(asked) == normalize_designation(designations[0])
    ):
        raise AirtableSyncError(
            "invalid_data", "Pick one of the Designations mapped to this role (data.designation).", designations=list(designations)
        )
    return designations[0]


def _designation_text(raw: Any) -> str:
    """A live Designation cell (a single select: text) as the snapshot reads it."""
    if isinstance(raw, list):  # defensive: a multi-select or lookup
        raw = raw[0] if raw else None
    return (normalize.text(raw) or "") if raw is not None else ""


def accept_hub_assignment(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: Callable[..., Any],
    actor_email: str | None,
) -> dict:
    """Accept Hub on `assignment_conflict`, `assignment_hub_changed` and
    `assignment_hub_removed` (§5.4, §5.7.1, §5.7.2): ONE call on the ONE
    Program Roles row of the pair, found by reading the table. `log(action,
    **kw)` (the resolution log). Raises AirtableSyncError (409, the router
    rolls back) for every refusal and writer error. Returns what was done,
    for `resolution_data`; the caller applies the Hub side (Rule 1).

    Write the Designation (the Hub row is on the pair's scope):
      2. fresh Hub state: the person linked and live, the pair's record
         theirs, the managed row still the item's (id, role, scope), else
         `item_stale` (`side: "hub"`); the Designation mapped to its role
         (`mapped_designation`)
      3. the row read now: already the Hub's Designation →
         `airtable_already_equal`, no write; otherwise it must still be the
         item's (`side: "airtable"`)
      4. one update of Designation, written or simulated
    Delete the row (the Hub row is gone, D30):
      2. fresh Hub state as above, and the Hub row still gone (no managed
         row, the person holding neither the agreed nor Airtable's pair
         again), else `item_stale` (`side: "hub"`); `data.confirm_delete`
         needed (409 `confirm_needed`), before any Airtable call
      3. the row read now: none left → `airtable_already_equal`; it must be
         the only match (`airtable_record_ambiguous`) and its Designation
         still the item's (`side: "airtable"`)
      4. the delete (Program Roles only), written or simulated
    5. `hub_sent["designation"]` / `hub_sent["delete"]` on the pair's
       record, the log row (a delete logs the row's fields before)."""
    if item.kind not in ASSIGNMENT_KINDS or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    op = assignment_op(item)
    if op == OP_MOVE:
        return accept_hub_assignment_move(db, item, data, settings=settings, log=log, actor_email=actor_email)
    payload = item.payload or {}
    rid = item.airtable_record_id
    employee, program = split_key(rid)
    shown_raw = payload.get("airtable")
    shown = shown_raw if isinstance(shown_raw, Mapping) else {}
    shown_designation = shown.get("designation") or ""

    # ── 2. fresh Hub state ───────────────────────────────────────────────
    record = db.query(AirtableSyncRecordV2).filter_by(entity=PAIR_ENTITY, airtable_record_id=rid).one_or_none()
    if record is None:
        raise _stale("sync record", side="hub")
    user = db.query(UserV2).filter(UserV2.airtable_record_id == employee).one_or_none()
    if (
        user is None
        or user.is_deleted
        or record.hub_id != user.id
        or (item.hub_id is not None and item.hub_id != user.id)
    ):
        raise _stale("Hub user", side="hub")
    managed = db.get(RoleAssignmentV2, record.managed_assignment_id) if record.managed_assignment_id is not None else None
    if managed is not None and (managed.user_id != user.id or taken_over(claims_on(db, managed), rid, managed)):
        managed = None
    now_hub = (
        {"assignment_id": managed.id, "role_id": managed.role_id, "scope_id": managed.scope_id} if managed is not None else None
    )
    designation: str | None = None
    if op == OP_DESIGNATION:
        hub = payload.get("hub") or {}
        if managed is None or (managed.id, managed.role_id, managed.scope_id) != (
            hub.get("assignment_id"), hub.get("role_id"), hub.get("scope_id")
        ):
            raise _stale("Hub assignment", side="hub", field="assignment", now=now_hub)
        designation = mapped_designation(designations_for_role(db, managed.role_id), data)
    else:
        base = payload.get("base") or {}
        pairs = {(base.get("role_id"), base.get("scope_id")), (shown.get("role_id"), shown.get("scope_id"))}
        back = managed is not None or any(
            db.query(RoleAssignmentV2.id).filter_by(user_id=user.id, role_id=r, scope_id=s).first() is not None
            for r, s in pairs
            if r is not None and s is not None
        )
        if back:  # the Hub row is back (or another row gives the pair again)
            raise _stale("Hub assignment", side="hub", field="assignment", now=now_hub)
    # The item still shows the last run's read (before the confirmation).
    _check_latest_pair(record, rid, shown_raw)
    if op == OP_DELETE:
        if not data.get("confirm_delete"):
            raise AirtableSyncError(
                "confirm_needed",
                "Accept Hub deletes this row from Airtable's Program Roles table. Confirm to delete it.",
                op=OP_DELETE,
            )

    # ── 3. the row, read now ─────────────────────────────────────────────
    writer = make_writer(settings)
    table = PAIR_TABLE
    label = _label(table)
    common = {"airtable_record_id": rid, "hub_id": user.id, "subject": item.subject, "field": op if op == OP_DESIGNATION else ROW}
    try:
        row = writer.locate_pair(employee, program)
    except AirtableSyncError as exc:
        if op != OP_DELETE or exc.code != AIRTABLE_RECORD_NOT_FOUND:
            raise
        log("airtable_already_equal", **common, old_value=None, new_value="deleted")
        return {"field": ROW, "op": op, "sent": None, "airtable_before": None, "write": "already_equal",
                "row_id": None, "table": label, "deleted": False}
    _check_row_id(record, row.row_id)
    before = _designation_text(row.value("designation"))
    if op == OP_DESIGNATION and normalize_designation(before) == normalize_designation(designation or ""):
        log("airtable_already_equal", **common, old_value=before, new_value=designation)
        return {"field": op, "op": op, "sent": designation, "airtable_before": before, "write": "already_equal",
                "row_id": row.row_id, "table": label}
    if normalize_designation(before) != normalize_designation(shown_designation):
        raise _stale("Airtable Designation", field="designation", shown=shown_designation, now=before, side="airtable")

    # ── 4. write (or simulate) ───────────────────────────────────────────
    at = _utc_now().isoformat()
    with _stale_if_changed("Airtable row", field="designation", shown=shown_designation):
        if op == OP_DESIGNATION:
            result = writer.update_located(row, {"designation": designation})
            entry = {
                "op": op, "value": designation, "role_id": managed.role_id, "scope_id": managed.scope_id,
                "assignment_id": managed.id, "airtable_before": before, "sent": dict(result.sent),
            }
        else:
            result = writer.delete_located(row)
            entry = {"op": op, "designation": before, "airtable_before": dict(row.fields)}
    entry.update({"simulated": result.simulated, "at": at, "by": actor_email, "item_id": item.id,
                  "table": table, "row_id": row.row_id})

    # ── 5. remember it (Rule 2) and log (§5.12) ──────────────────────────
    forget_sent(record, SENT_DELETE if op == OP_DESIGNATION else SENT_DESIGNATION)
    remember_sent(record, SENT_DESIGNATION if op == OP_DESIGNATION else SENT_DELETE, entry)
    log(
        "airtable_written" if result.written else "airtable_write_simulated",
        **common,
        old_value=before if op == OP_DESIGNATION else dict(row.fields),
        new_value={"table": label, "row_id": row.row_id, "sent": dict(result.sent), "deleted": op == OP_DELETE},
    )
    out = {"field": common["field"], "op": op, "sent": designation, "airtable_before": before, "write": result.status,
           "row_id": row.row_id, "table": label}
    if op == OP_DELETE:
        out.update({"deleted": True, "confirm_delete": True})
    return out


# ---------------------------------------------------------
# New Program Roles rows (2W-8, §5.7.3, §5.7.5)
# ---------------------------------------------------------

PAIR_TABLE = "program_roles"  # the sink's entity of the pair's table


def program_scope_id(db: Session, program_rid: str) -> int | None:
    """The scope a program Record ID stands for now: its C2 alias's cluster
    scope, else the scope linked to it (program_roles_step.Scopes.resolve,
    read from the database)."""
    record = db.query(AirtableSyncRecordV2).filter_by(entity="program", airtable_record_id=program_rid).one_or_none()
    base = record.base if record is not None and isinstance(record.base, dict) else {}
    rid = (base.get("cluster_record_id") if base.get("is_cluster") else None) or program_rid
    found = db.query(ScopeV2.id).filter(ScopeV2.airtable_record_id == rid).one_or_none()
    return found[0] if found is not None else None


def _pair_user(db: Session, employee: str, user_id: int | None) -> UserV2:
    """The pair's person: linked, live, the item's own; else `item_stale`."""
    user = db.query(UserV2).filter(UserV2.airtable_record_id == employee).one_or_none()
    if user is None or user.is_deleted or (user_id is not None and user_id != user.id):
        raise _stale("Hub user", side="hub")
    return user


def sent_row_markers(db: Session) -> list[dict]:
    """Every Program Roles row marker (`sent_markers`): the `hub_sent["row"]`
    entries with an outcome on the `assignment_hub` records. Old entries (no
    outcome) are ignored."""
    out = []
    for r in (
        db.query(AirtableSyncRecordV2)
        .filter(AirtableSyncRecordV2.entity == ASSIGNMENT_HUB, AirtableSyncRecordV2.hub_sent.isnot(None))
        .order_by(AirtableSyncRecordV2.id)
    ):
        marker = sent_markers.marker_of(r.hub_sent)
        if marker is not None:
            out.append(marker)
    return out


def _refuse_if_pair_taken(db: Session, key: str, user_id: int, assignment_id: int) -> None:
    """The pair this assignment is being sent to must not be agreed with
    something else already (another person's record, or one that manages
    another assignment): `item_stale` (`side: "hub"`), a run sorts it out.
    For a new row and for a move's new pair alike."""
    pair = db.query(AirtableSyncRecordV2).filter_by(entity=PAIR_ENTITY, airtable_record_id=key).one_or_none()
    if pair is not None and isinstance(pair.base, dict) and (
        pair.hub_id != user_id or pair.managed_assignment_id not in (None, assignment_id)
    ):
        raise _stale("sync record", side="hub")


def _refuse_if_sent(db: Session, key: str, assignment_id: int | None, *, live: bool = False) -> None:
    """A row for the pair, or for this assignment, was already sent and is
    not settled: `item_stale` (the next run reads it). An `unknown` one
    always refuses (it may exist; never sent again by itself). With the
    table live (`live`) a SIMULATED one does not (D23: it was never sent)."""
    for marker in sent_row_markers(db):
        if live and sent_markers.is_simulated(marker):
            continue
        if marker.get("key") == key or (assignment_id is not None and marker.get("assignment_id") == assignment_id):
            raise _stale("Hub assignment", side="hub", field="assignment", reason="already_sent")


def pick_assignment(assignments: list[dict], data: dict) -> dict:
    """The hand-made assignment to send: the only one, else
    `data.assignment_id` (409 `pick_needed` without it, `invalid_data` for
    any other value)."""
    asked = data.get("assignment_id")
    if asked is not None:
        for a in assignments:
            if not isinstance(asked, bool) and a.get("assignment_id") == asked:
                return a
        raise AirtableSyncError(
            "invalid_data", "Pick one of the listed assignments (data.assignment_id).",
            assignments=[a.get("assignment_id") for a in assignments],
        )
    if len(assignments) == 1:
        return assignments[0]
    raise AirtableSyncError(
        "pick_needed",
        "The person holds several hand-made roles on this program, and Airtable holds one Designation per person and "
        "program: pick the one to send (data.assignment_id).",
        assignments=[a.get("assignment_id") for a in assignments],
    )


def _role_marker(
    outcome: str, *, kind: str, key: str, user_id: int, assignment_id: int, role_id: int, scope_id: int, designation: str,
    cells: dict, actor: Actor, from_key: str | None = None, cause: str | None = None,
) -> dict:
    return sent_markers.assignment_marker(
        outcome, kind=kind, key=key, designation=designation, user_id=user_id, assignment_id=assignment_id,
        role_id=role_id, scope_id=scope_id, sent=cells, stamp=actor.stamp(), from_key=from_key, cause=cause,
    )


def _log_created(log: LogFn, result: Any, common: dict, **extra: Any) -> None:
    log(
        "airtable_written" if result.written else "airtable_write_simulated",
        **common,
        old_value=None,
        new_value={"table": _label(PAIR_TABLE), "row_id": result.row_id, "sent": dict(result.sent), "created": True, **extra},
    )


def _create_role_row(
    db: Session,
    writer: AirtableWriter,
    *,
    kind: str,
    key: str,
    user_id: int,
    assignment: RoleAssignmentV2,
    designation: str,
    actor: Actor,
    log: LogFn,
    common: dict,
    from_key: str | None = None,
) -> tuple[WriteResult, str | None, Callable[[str, str | None], dict]]:
    """Create the pair's Program Roles row (after one read shows the pair
    has none). Returns the result, the id to LINK it by (None: simulated, or
    the Record ID safety rule says no) and the marker builder. An
    `outcome_unknown` create gets its marker hook (`_keep_unknown`) and is
    raised on."""
    employee, program = split_key(key)
    cells = writer.cells(PAIR_TABLE, writer.role_values(employee, program, designation))
    ids = (assignment.id, assignment.role_id, assignment.scope_id)

    def marker(outcome: str, cause: str | None = None) -> dict:
        return _role_marker(
            outcome, kind=kind, key=key, user_id=user_id, assignment_id=ids[0], role_id=ids[1], scope_id=ids[2],
            designation=designation, cells=cells, actor=actor, from_key=from_key, cause=cause,
        )

    try:
        result = writer.create_program_role(employee, program, designation)
    except AirtableSyncError as exc:
        _keep_unknown(
            exc,
            hub_entity=ASSIGNMENT_HUB,
            hub_id=ids[0],
            entry_of=lambda cause: marker(sent_markers.UNKNOWN, cause),
            log=lambda entry: log(
                sent_markers.ACTION_OUTCOME_UNKNOWN, **common, old_value=None,
                new_value={"table": _label(PAIR_TABLE), "sent": dict(cells), "cause": entry.get("cause"), "to": key},
            ),
        )
        raise
    return result, writer.linkable_row_id(result), marker


def _link_created_role(
    db: Session, *, key: str, user: UserV2, assignment: RoleAssignmentV2, designation: str, row_id: str, actor: Actor,
    log: LogFn, subject: str | None,
) -> None:
    """Link an assignment to the Program Roles row a create just made: the
    assignment becomes the sync's, and the pair's record is made (or taken
    over) with the base, the assignment and the row's id, so the next run
    reads the pair as agreed. Another pair still pointing at the assignment
    lets go of it. The assignment's `hub:` record goes."""
    employee, program = split_key(key)
    record = db.query(AirtableSyncRecordV2).filter_by(entity=PAIR_ENTITY, airtable_record_id=key).one_or_none()
    if record is None:
        record = AirtableSyncRecordV2(entity=PAIR_ENTITY, airtable_record_id=key)
        db.add(record)
    base = {"role_id": assignment.role_id, "scope_id": assignment.scope_id, "designation": designation}
    record.hub_id = user.id
    record.base = base
    record.managed_assignment_id = assignment.id
    record.latest_airtable = {
        "employee_record_id": employee,
        "program_record_id": program,
        "designation": designation,
        "target": dict(base),
        sent_markers.ROW_IDS: [row_id],
    }
    seen = _seen_run(db, PAIR_ENTITY, actor)
    if seen is not None:
        record.last_seen_run_id = seen
    spent = (KEPT_AFTER_DELETE, SENT_DESIGNATION, SENT_DELETE, SENT_MOVE, SENT_ROW)
    record.hub_sent = {k: v for k, v in (record.hub_sent or {}).items() if k not in spent} or None
    old_source = assignment.source
    assignment.source = SYNC_SOURCE
    for other in db.query(AirtableSyncRecordV2).filter(
        AirtableSyncRecordV2.entity == PAIR_ENTITY,
        AirtableSyncRecordV2.managed_assignment_id == assignment.id,
        AirtableSyncRecordV2.airtable_record_id != key,
    ):
        other.managed_assignment_id = None
    drop_hub_record(db, ASSIGNMENT_HUB, assignment.id)
    if old_source != SYNC_SOURCE:
        log(
            "assignment_adopted", airtable_record_id=key, hub_id=user.id, subject=subject, old_value=old_source,
            new_value={"assignment_id": assignment.id, **base},
        )
    db.flush()


def _remember_unlinked(db: Session, assignment_id: int, simulated: bool, marker: Callable[[str, str | None], dict]) -> None:
    """A create that was simulated, or written but not linkable: its marker
    on the assignment's `hub:` record."""
    if simulated:
        entry = marker(sent_markers.SIMULATED, None)
    else:
        entry = marker(sent_markers.UNKNOWN, sent_markers.CAUSE_NOT_LINKED)
    sent_markers.set_marker(hub_record(db, ASSIGNMENT_HUB, assignment_id, create=True), entry)


def accept_hub_assignment_added(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: LogFn,
    actor_email: str | None,
) -> dict:
    """Accept Hub on `assignment_hub_added` (§5.7.3, §5.7.5): create the
    pair's Program Roles row. Raises AirtableSyncError (409, the router rolls
    back) for every refusal and writer error. The assignment is picked
    before any Airtable call (`pick_assignment`); the rest is
    `send_assignment_added`'s."""
    if item.kind != ASSIGNMENT_HUB_ADDED or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    return send_assignment_added(
        db,
        key=item.airtable_record_id,
        user_id=item.hub_id,
        shown=pick_assignment((item.payload or {})["assignments"], data),
        data=data,
        subject=item.subject,
        get_writer=lambda: make_writer(settings),
        log=log,
        actor=Actor.click(item, actor_email),
    )


def send_assignment_added(
    db: Session,
    *,
    key: str,
    user_id: int | None,
    shown: dict,
    data: dict,
    subject: str | None,
    get_writer: Callable[[], AirtableWriter],
    log: LogFn,
    actor: Actor,
) -> dict:
    """Create the Program Roles row of a hand-made assignment, for the click
    and for a run's automatic addition (2W-9A). `shown`: the assignment (id,
    role, scope) the item showed, or the run read.

      2. fresh Hub state: the person linked and live; the assignment still
         theirs, hand-made, with the item's role and scope; its scope still
         the program's; the pair not agreed with another assignment; nothing
         sent for it that is not settled, else `item_stale`
      3. the Designation mapped to its role (`mapped_designation`)
      4. the create: the employee, the program and the Designation, after
         one read shows the pair has no row (`airtable_record_exists`)
      5. written and linkable: the assignment becomes the sync's and the
         pair's record is made with the base, the assignment and the row's
         id, in this very commit. Written but not linkable: an `unknown`
         marker on the assignment's `hub:` record, and the assignment stays
         hand-made until a run links it by its pair. Simulated: a
         `simulated` marker. The log row"""
    rid = key
    employee, program = split_key(rid)
    user = _pair_user(db, employee, user_id)
    row = db.get(RoleAssignmentV2, shown.get("assignment_id"))
    if (
        row is None
        or row.user_id != user.id
        or row.source != "manual"
        or (row.role_id, row.scope_id) != (shown.get("role_id"), shown.get("scope_id"))
    ):
        raise _stale("Hub assignment", side="hub", field="assignment")
    if program_scope_id(db, program) != row.scope_id:
        raise _stale("program", side="hub")
    _refuse_if_pair_taken(db, rid, user.id, row.id)
    writer = get_writer()
    _refuse_if_sent(db, rid, row.id, live=writer.is_live(PAIR_TABLE))
    designation = mapped_designation(designations_for_role(db, row.role_id), data)
    common = {"airtable_record_id": rid, "hub_id": user.id, "subject": subject, "field": SENT_ROW}

    result, row_id, marker = _create_role_row(
        db, writer, kind=sent_markers.KIND_ADDED, key=rid, user_id=user.id, assignment=row, designation=designation,
        actor=actor, log=log, common=common,
    )

    linked = row_id is not None
    _log_created(log, result, common, linked=linked)
    if linked:
        _link_created_role(
            db, key=rid, user=user, assignment=row, designation=designation, row_id=row_id, actor=actor, log=log,
            subject=subject,
        )
    else:
        _remember_unlinked(db, row.id, result.simulated, marker)
    return {
        "field": SENT_ROW, "op": OP_CREATE, "sent": designation, "write": result.status, "row_id": result.row_id,
        "created": True, "linked": linked, "assignment_id": row.id, "table": _label(PAIR_TABLE),
        "fields": dict(result.sent),
    }


def _pair_record(db: Session, key: str, user: UserV2) -> AirtableSyncRecordV2:
    """The pair's own record, still the person's and still agreed."""
    record = db.query(AirtableSyncRecordV2).filter_by(entity=PAIR_ENTITY, airtable_record_id=key).one_or_none()
    if record is None or record.hub_id != user.id or not isinstance(record.base, dict):
        raise _stale("sync record", side="hub")
    return record


def _managed(db: Session, record: AirtableSyncRecordV2, shown: Any) -> RoleAssignmentV2:
    """The pair's managed row, still the sync's and still what the item
    showed (id, role, scope)."""
    row = db.get(RoleAssignmentV2, record.managed_assignment_id) if record.managed_assignment_id is not None else None
    shown = shown if isinstance(shown, dict) else {}
    if row is None or row.user_id != record.hub_id or (row.id, row.role_id, row.scope_id) != (
        shown.get("assignment_id"), shown.get("role_id"), shown.get("scope_id")
    ):
        raise _stale("Hub assignment", side="hub", field="assignment")
    if taken_over(claims_on(db, row), record.airtable_record_id, row):  # another pair adopted it
        raise _stale("Hub assignment", side="hub", field="assignment")
    return row


def accept_hub_put_back(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: LogFn,
    actor_email: str | None,
) -> dict:
    """Accept Hub on `assignment_removed`, reason `gone` (§5.7.4): the row is
    created again, with the Designation the pair had, or the one mapped to
    the row's current role when an admin changed it (`mapped_designation`).

    Fresh Hub state: the person linked and live, the pair's record theirs
    and agreed, the managed row still the sync's and the item's, still on the
    program, nothing sent for it that is not settled, else `item_stale`.
    Written and linkable: the pair's record takes the row's id and the
    Designation sent, in this very commit (the assignment is the sync's
    already). Otherwise the marker goes on the assignment's `hub:` record
    (`kind: "put_back"`) and the pair's record is left as it is."""
    if item.kind != ASSIGNMENT_REMOVED or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    rid = item.airtable_record_id
    employee, program = split_key(rid)
    user = _pair_user(db, employee, item.hub_id)
    record = _pair_record(db, rid, user)
    row = _managed(db, record, (item.payload or {}).get("assignment"))
    if row.source != SYNC_SOURCE or row.scope_id != record.base.get("scope_id") or program_scope_id(db, program) != row.scope_id:
        raise _stale("Hub assignment", side="hub", field="assignment")
    _refuse_if_sent(db, rid, row.id)
    if row.role_id == record.base.get("role_id") and record.base.get("designation"):
        designation = mapped_designation([record.base["designation"]], data)
    else:
        designation = mapped_designation(designations_for_role(db, row.role_id), data)
    actor = Actor.click(item, actor_email)
    common = {"airtable_record_id": rid, "hub_id": user.id, "subject": item.subject, "field": SENT_ROW}

    writer = make_writer(settings)
    result, row_id, marker = _create_role_row(
        db, writer, kind=sent_markers.KIND_PUT_BACK, key=rid, user_id=user.id, assignment=row, designation=designation,
        actor=actor, log=log, common=common,
    )

    linked = row_id is not None
    _log_created(log, result, common, linked=linked)
    if linked:
        _link_created_role(
            db, key=rid, user=user, assignment=row, designation=designation, row_id=row_id, actor=actor, log=log,
            subject=item.subject,
        )
    else:
        forget_sent(record, SENT_DESIGNATION, SENT_DELETE)
        _remember_unlinked(db, row.id, result.simulated, marker)
    return {
        "field": SENT_ROW, "op": OP_CREATE, "sent": designation, "write": result.status, "row_id": result.row_id,
        "created": True, "linked": linked, "put_back": True, "assignment_id": row.id, "table": _label(PAIR_TABLE),
        "fields": dict(result.sent),
    }


# ---------------------------------------------------------
# A moved assignment (2W-8, §5.7.1, D13)
# ---------------------------------------------------------


def accept_hub_assignment_move(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: LogFn,
    actor_email: str | None,
) -> dict:
    """Accept Hub on a moved assignment (`assignment_hub_moved`, or an
    `assignment_conflict` whose Hub row is on another program): one confirmed
    click (`data.confirm_move`, else 409 `confirm_needed` naming both
    programs). The middleware can't change a row's program, so a move is a
    create and a delete, in that order.

      1. the Designation (the item's, or the one mapped to the new role when
         the role changed too) and the confirmation, before any Airtable
         call
      2. fresh Hub state: person, record, the managed row (id, role, scope),
         its scope still the new program's, nothing sent for it or for the
         new pair that is not settled, else `item_stale` (`side: "hub"`)
      3. every check first: the old pair's row (at most one; its Designation
         the item's) and the new pair's (at most one: one that is there
         already, after an earlier click whose delete failed, must hold the
         very Designation this click sends, and is not created again). THEN
         create the new row, THEN delete the old one. A failed delete fails
         the click with `move_delete_failed` and rolls the answer back: the
         new row stays in Airtable, and answering again finds it by its pair
      4. Hub side. Both written and the new row linkable: the new pair's
         record is made with the assignment (which stays the sync's) and the
         row's id, and the old pair's record is retired, in this very
         commit. Written but not linkable: the old pair is retired, the
         assignment becomes hand-made and an `unknown` marker waits for a
         run to link the new pair. Simulated: as before the middleware, the
         assignment becomes hand-made, the old pair's record keeps its base
         and gets `hub_sent["move"]`, and a `simulated` marker
         (`kind: "move"`, with `from_key`) goes on the `hub:` record"""
    if assignment_op(item) != OP_MOVE or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    payload = item.payload or {}
    old_key = item.airtable_record_id
    employee, old_program = split_key(old_key)
    shown_raw = payload.get("airtable")
    shown = shown_raw if isinstance(shown_raw, Mapping) else {}
    shown_designation = shown.get("designation") or ""
    new_program = payload["move"].get("program_record_id") or ""
    new_key = pair_key(employee, new_program)

    # ── 2. fresh Hub state ───────────────────────────────────────────────
    user = _pair_user(db, employee, item.hub_id)
    record = _pair_record(db, old_key, user)
    row = _managed(db, record, payload.get("hub"))
    if row.source != SYNC_SOURCE or program_scope_id(db, new_program) != row.scope_id:
        raise _stale("Hub assignment", side="hub", field="assignment")
    _refuse_if_pair_taken(db, new_key, user.id, row.id)
    _refuse_if_sent(db, new_key, row.id)
    # The item still shows the last run's read of the old pair.
    _check_latest_pair(record, old_key, shown_raw)

    # ── 1. the Designation and the confirmation ──────────────────────────
    mapped = designations_for_role(db, row.role_id)
    role_changed = row.role_id != shown.get("role_id")
    designation = mapped_designation(mapped if role_changed or not mapped else [shown_designation], data)
    if not data.get("confirm_move"):
        raise AirtableSyncError(
            "confirm_needed",
            "Accept Hub moves this row to another program in Airtable's Program Roles table. Confirm to move it.",
            op=OP_MOVE,
            from_program=payload.get("program_name"),
            to_program=payload["move"].get("program_name"),
        )

    # ── 3. Airtable: every check, then create, then delete ───────────────
    writer = make_writer(settings)
    table, label = PAIR_TABLE, _label(PAIR_TABLE)
    actor = Actor.click(item, actor_email)
    common = {"airtable_record_id": old_key, "hub_id": user.id, "subject": item.subject, "field": SENT_MOVE}

    old_rows = writer.find_pair(employee, old_program)
    if len(old_rows) > 1:
        writer.locate_pair(employee, old_program)  # raises airtable_record_ambiguous
    old_row = old_rows[0] if old_rows else None
    if old_row is not None:
        _check_row_id(record, old_row.row_id)
        live = _designation_text(old_row.value("designation"))
        if normalize_designation(live) != normalize_designation(shown_designation):
            raise _stale("Airtable Designation", field="designation", shown=shown_designation, now=live, side="airtable")
    there = writer.find_pair(employee, new_program)
    if len(there) > 1:
        raise AirtableSyncError(
            AIRTABLE_RECORD_AMBIGUOUS,
            f"{len(there)} rows in the Airtable {label} table are this person on the new program.",
            target=table, row_ids=sorted(r.row_id for r in there),
        )
    if old_row is None and not there:
        writer.locate_pair(employee, old_program)  # raises airtable_record_not_found
    if there:
        found = _designation_text(there[0].value("designation"))
        if normalize_designation(found) != normalize_designation(designation):
            # Not provably the row an earlier click made: never taken over.
            raise _stale(
                "Airtable row", field="designation", shown=designation, now=found, side="airtable", reason="new_row_differs",
            )

    created = not there
    cells = writer.cells(table, writer.role_values(employee, new_program, designation))

    def marker(outcome: str, cause: str | None = None) -> dict:
        return _role_marker(
            outcome, kind=sent_markers.KIND_MOVE, key=new_key, user_id=user.id, assignment_id=row.id, role_id=row.role_id,
            scope_id=row.scope_id, designation=designation, cells=cells, actor=actor, from_key=old_key, cause=cause,
        )

    simulated = not writer.is_live(table)
    if created:
        result, new_row_id, _marker = _create_role_row(
            db, writer, kind=sent_markers.KIND_MOVE, key=new_key, user_id=user.id, assignment=row, designation=designation,
            actor=actor, log=log, common=common, from_key=old_key,
        )
        _log_created(log, result, common, to=new_key, linked=new_row_id is not None)
        simulated = result.simulated
        shown_row_id = result.row_id
    else:
        # Read from the table just now: linked by its id only when its own
        # "Record ID" is empty or that very id (the Record ID safety rule).
        found_row = there[0]
        own = airtable_writer.record_ids(found_row.fields.get(middleware_sink.RECORD_ID_FIELD))
        new_row_id = found_row.row_id if not simulated and own in ([], [found_row.row_id]) else None
        shown_row_id = found_row.row_id
    deleted = old_row is not None
    if old_row is not None:
        try:
            with _stale_if_changed("Airtable row", field="designation", shown=shown_designation):
                gone = writer.delete_located(old_row)
        except AirtableSyncError as exc:
            if simulated:
                raise
            failed = AirtableSyncError(
                "move_delete_failed",
                f"The new row is in Airtable, but deleting the old one failed: {exc.message} Answer again to "
                "retry: the new row is not created again.",
                cause=exc.code, row_id=shown_row_id,
                **{k: v for k, v in exc.details.items() if k == "status"},
            )
            if created:  # by THIS click: a retry that finds the row made nothing
                log_after_rollback(
                    failed, log, sent_markers.ACTION_PARTIAL, **common, old_value={"row_id": old_row.row_id},
                    new_value={
                        "table": label, "row_id": shown_row_id, "created": True, "to": new_key,
                        "to_program": payload["move"].get("program_name"), "cause": exc.code,
                        "unclear": unconfirmed_value(exc) is not None,
                    },
                )
            elif (value := unconfirmed_value(exc)) is not None:  # a retry, whose one change was this delete
                log_after_rollback(failed, log, sent_markers.ACTION_UNCONFIRMED, **common, new_value=value)
            raise failed from exc
        log(
            "airtable_written" if gone.written else "airtable_write_simulated",
            **common,
            old_value=dict(old_row.fields),
            new_value={"table": label, "row_id": old_row.row_id, "sent": {}, "deleted": True},
        )
    write = SIMULATED if simulated else WRITTEN

    # ── 4. Hub side and Rule 2 ───────────────────────────────────────────
    at = _utc_now().isoformat()
    forget_sent(record, SENT_DESIGNATION, SENT_DELETE)
    linked = new_row_id is not None
    if simulated:
        # Nothing was sent. As before the middleware (Rule 1): the row is
        # hand-made until a run links the new pair; the old pair keeps its
        # base, so a run that still shows the old row doesn't give the old
        # assignment back.
        row.source = "manual"
        record.managed_assignment_id = None
        remember_sent(record, SENT_MOVE, {
            "to_key": new_key, "assignment_id": row.id, "role_id": row.role_id, "scope_id": row.scope_id,
            "simulated": True, "at": at, "by": actor_email, "item_id": item.id,
        })
        entry = marker(sent_markers.SIMULATED, None)
        sent_markers.set_marker(hub_record(db, ASSIGNMENT_HUB, row.id, create=True), entry)
    else:
        # The old row is gone from Airtable (deleted just now, or by an
        # earlier click): its pair is no longer agreed.
        log("pair_retired", airtable_record_id=old_key, hub_id=user.id, subject=item.subject, old_value=record.base)
        record.base = None
        record.managed_assignment_id = None
        forget_sent(record, SENT_MOVE)
        if linked:
            _link_created_role(
                db, key=new_key, user=user, assignment=row, designation=designation, row_id=new_row_id, actor=actor,
                log=log, subject=item.subject,
            )
        else:
            row.source = "manual"
            _remember_unlinked(db, row.id, False, marker)
    return {
        "field": SENT_MOVE, "op": OP_MOVE, "sent": designation if (role_changed or created) else None, "write": write,
        "row_id": shown_row_id, "table": label, "created": created, "deleted": deleted, "linked": linked,
        "to_program": payload["move"].get("program_name"), "assignment_id": row.id, "confirm_move": True,
    }


__all__ = [
    "ACCEPT_HUB",
    "ASSIGNMENT_KINDS",
    "Actor",
    "DIRECT_SOURCE_REFUSAL",
    "HR_ACCEPT_HUB_WITHDRAWN",
    "SYNC_RUN",
    "send_assignment_added",
    "send_cluster_link",
    "send_scope_added",
    "sent_row_markers",
    "accept_hub_assignment_added",
    "accept_hub_assignment_move",
    "accept_hub_put_back",
    "pick_assignment",
    "program_scope_id",
    "accept_hub_assignment",
    "assignment_op",
    "mapped_designation",
    "accept_hub_cluster_link",
    "accept_hub_scope_added",
    "linked_clusters_of",
    "EXCLUDED_HR_FIELDS",
    "HUB_CHANGE_KINDS",
    "SCOPE_NAME_KINDS",
    "SINK_FACTORY",
    "accept_hub_hr",
    "accept_hub_scope_name",
    "alias_records",
    "remember_kept",
    "drop_hub_record",
    "forget_sent",
    "hr_field_of",
    "hub_record",
    "hub_record_id",
    "is_two_way",
    "make_writer",
    "offers_accept_hub",
    "remember_sent",
    "sync_mode",
]
