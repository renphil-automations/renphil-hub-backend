"""The 2-way sync's Hub side (AI Docs/plan_airtable_two_way_sync_2026-11-14.md),
phase 2W-3: Accept Hub on HR fields; phase 2W-4: Accept Hub on scope names
(`accept_hub_scope_name`, at the end of this module).

  - the MODE as a resolution reads it (`is_two_way`), and which open items
    offer `accept_hub` in 2-way (`offers_accept_hub`, added to an item's
    choices at read time, so items gain and lose it with the mode, §3.2)
  - ONE Accept Hub click on an HR item (§5.4, §5.5): `accept_hub_hr`
  - Rule 2's memory (§5.3): `hub_sent` on the sync record, and the `hub:`
    records for things with no Airtable record yet
  - Rule 1 is kept by the CALLER: after the write, the item's Hub-side answer
    is exactly "Keep current" (the base moves to Airtable's OLD value), and a
    remembered `accept_hub` is read as `keep_current` by every later run
    (users_step.UserWriter.merge). A run never writes to Airtable here.

The click, in order (one transaction; the router commits):
  1. the lock and the busy checks (resolutions.resolve_item, as for every
     answer); the item is open and offers `accept_hub`, which it only does in
     2-way, else 409 `invalid_choice`
  2. FRESH Hub state: the person's value now must equal what the item showed
     (`payload.hub`), else 409 `item_stale`; a blank value needs
     `data.confirm_clear` (409 `hub_value_blank`); a blank Work Email is
     never sent (409 `work_email_blank`)
  3. the Airtable row, found by a filtered list call and read live; its cell
     must equal what the item showed (`payload.airtable`), else 409
     `item_stale`. Already the Hub's value → no write (`airtable_already_equal`)
  4. Work Email only: no OTHER Airtable Users row may hold the address (a live
     filtered read), else 409 `email_in_use_in_airtable`
  5. convert by the field's live type (writer, §5.9) and write, or simulate
     when the Users switch is off (D4)
  6. `hub_sent` on the person's record, the log row, then the caller runs the
     Hub-side answer. Airtable first, commit second: a failure anywhere
     rolls the whole answer back.
"""

from __future__ import annotations

from collections.abc import Callable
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
from app.services.airtable_sync import airtable_reader, hr_fields, normalize, notifications
from app.services.airtable_sync.airtable_writer import (
    AIRTABLE_RECORD_NOT_FOUND,
    SIMULATED,
    WRITTEN,
    AirtableSink,
    AirtableWriter,
    LocatedRow,
    Locator,
    WriteConfig,
    WriteResult,
    WriteTarget,
    build_write_config,
)
from app.services.airtable_sync.scopes_step import (
    ADD,
    BRIDGE_SENT,
    EDGE_REMOVED,
    HUB_ADDED,
    HUB_CHANGED,
    HUB_EDGE_ADDED,
    HUB_EDGE_REMOVED,
    LINK_KINDS,
    REMOVE,
    ROW,
    SCOPE_HUB,
    SYNC_EDGE,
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
    NO_DESIGNATION,
    REMOVED as ASSIGNMENT_REMOVED,
    SENT_BRIDGE,
    SENT_DELETE,
    SENT_DESIGNATION,
    SENT_MOVE,
    SENT_ROW,
    designations_for_role,
    claims_on,
    load_sent_rows,
    taken_over,
    pair_key,
    split_key,
)
from app.services.airtable_sync.settings_service import SETTINGS_ROW_ID, AirtableSyncError, normalize_designation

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

# HR fields Accept Hub never sends (§5.5): the headshot is compared by
# attachment id (an upload makes a new one), `is_fellow` is derived and has no
# Airtable field, and "Name" is a formula in the original Users table
# (excluded by rule, not by the writer's type check: in the copy it looks
# like plain text).
EXCLUDED_HR_FIELDS = frozenset({"headshot", "is_fellow", "name"})

# The reader's normalizer for each Users field, so a live cell is put in the
# same canonical form as the run's snapshot (and the item's payload).
_USERS_KINDS: dict[str, str] = {f.name: f.kind for f in (*airtable_reader.USERS.required, *airtable_reader.USERS.optional)}

# Production makes a PyairtableSink from the write token. Tests set this to
# return a fake (Airtable is never called from the test suite).
SINK_FACTORY: Callable[[WriteConfig], AirtableSink] | None = None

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


def hr_field_of(item: AirtableSyncItemV2) -> str | None:
    """The HR field an item is about: its `field` for a conflict, Work
    Email for E1; None for any other kind."""
    if item.kind == FIELD_CONFLICT:
        return item.field or None
    if item.kind == EMAIL_CHANGE:
        return "work_email"
    return None


def offers_accept_hub(item: AirtableSyncItemV2) -> bool:
    """Whether an open item offers Accept Hub in 2-way mode: HR fields (2W-3)
    and scope names (2W-4). A conflict on an excluded field never does;
    neither does a Work Email item whose Hub side is blank (it could never be
    sent, §5.5)."""
    if item.kind in SCOPE_NAME_KINDS or item.kind == SCOPE_HUB_ADDED:
        return item.entity in SCOPE_ENTITIES and bool(((item.payload or {}).get("hub") or "").strip())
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
    field = hr_field_of(item)
    if field is None or field in EXCLUDED_HR_FIELDS or field not in hr_fields.BY_NAME:
        return False
    if field == "work_email" and (item.payload or {}).get("hub") is None:
        return False
    return True


def assignment_op(item: AirtableSyncItemV2) -> str | None:
    """What Accept Hub does for an assignment item (§5.7), or None when it
    isn't offered: `delete` the Airtable row when the Hub row is gone
    (`assignment_hub_removed`, an `assignment_conflict` with no Hub row);
    `designation` (write the Hub role's Designation) when the Hub row is on
    the pair's scope and at least one Designation is mapped to its role;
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


def make_writer(settings: Any) -> AirtableWriter:
    """One writer per click: the switches and targets are read once, here,
    from settings (`get_settings()` is not cached). Refused before anything
    is built when the sync reads through the middleware: this writer calls
    Airtable directly, even with every write switch off."""
    problem = airtable_reader.two_way_source_problem(settings)
    if problem is not None:
        raise AirtableSyncError(airtable_reader.TWO_WAY_SOURCE_CODE, problem)
    config = build_write_config(settings)
    return AirtableWriter(config, SINK_FACTORY(config) if SINK_FACTORY is not None else None)


def _is_blank(value: Any) -> bool:
    return value is None or value == []


def _live_value(f: hr_fields.HrField, raw: Any) -> Any:
    """A live Airtable cell in the snapshot's canonical form."""
    normalized = normalize.normalize(_USERS_KINDS.get(f.read_from, "text"), raw)
    return hr_fields.airtable_value(f, {f.read_from: normalized})


def _value_to_send(f: hr_fields.HrField, row: UserV2, canonical: Any) -> Any:
    """What the writer converts (§5.9): a multi-select keeps the Hub's own
    order (its stored text); every other kind is the canonical value."""
    if f.kind == "multi":
        return getattr(row, f.name)
    return canonical


def _stale(what: str, **details: Any) -> AirtableSyncError:
    # `side` (2W-4): which check refused it, "hub" or "airtable".
    return AirtableSyncError(
        "item_stale",
        f"The {what} changed since this item was raised. The next run refreshes or closes it.",
        **details,
    )


def accept_hub_hr(
    db: Session,
    item: AirtableSyncItemV2,
    data: dict,
    *,
    settings: Any,
    log: LogFn,
    actor_email: str | None,
) -> dict:
    """Steps 2 to 6 of the click for `field_conflict` and E1 (module
    docstring). Raises AirtableSyncError (409, the router rolls back) for
    every refusal and every writer error. Returns what the click did, for
    `resolution_data` and the outcome; the caller then applies the Hub-side
    answer (as Keep current)."""
    field = hr_field_of(item)
    if field is None or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    f = hr_fields.BY_NAME[field]
    payload = item.payload or {}
    rid = item.airtable_record_id

    # ── 2. fresh Hub state ───────────────────────────────────────────────
    user = db.get(UserV2, item.hub_id) if item.hub_id is not None else None
    if user is None or user.is_deleted or user.airtable_record_id not in (None, rid):
        raise _stale("Hub user")
    other = db.query(UserV2.id).filter(UserV2.airtable_record_id == rid, UserV2.id != user.id).first()
    if other is not None:
        raise _stale("Hub user")
    hub = hr_fields.hub_value(f, user, None)  # the headshot is excluded: no R2 needed
    if hub != payload.get("hub"):
        raise _stale("Hub value", field=field, shown=payload.get("hub"), now=hub, side="hub")
    if _is_blank(hub):
        if field == "work_email":
            raise AirtableSyncError(
                "work_email_blank", "The Hub's Work Email is empty. Airtable's Work Email is never cleared.", field=field
            )
        if not data.get("confirm_clear"):
            raise AirtableSyncError(
                "hub_value_blank",
                f"The Hub's {field} is empty: sending it clears the Airtable cell. Confirm to clear it.",
                field=field,
            )
    record = db.query(AirtableSyncRecordV2).filter_by(entity="user", airtable_record_id=rid).one_or_none()
    if record is None:
        raise _stale("sync record")

    # ── 3. the Airtable row, read live ───────────────────────────────────
    writer = make_writer(settings)
    target = writer.config.users
    target.require("record_id", field)
    row = writer.locate(target, Locator.record_id(rid))
    before = _live_value(f, row.fields.get(target.field_name(field)))
    common = {"airtable_record_id": rid, "hub_id": user.id, "subject": item.subject, "field": field}
    if before == hub:
        log("airtable_already_equal", **common, old_value=before, new_value=hub)
        return {"field": field, "sent": hub, "airtable_before": before, "write": "already_equal", "row_id": row.row_id}
    if before != payload.get("airtable"):
        raise _stale("Airtable value", field=field, shown=payload.get("airtable"), now=before, side="airtable")

    # ── 4. Work Email: no other Airtable row holds the address ───────────
    if field == "work_email":
        others = [r.row_id for r in writer.find(target, Locator.email(hub)) if r.row_id != row.row_id]
        if others:
            raise AirtableSyncError(
                "email_in_use_in_airtable",
                f"{hub} is already the email of another row in the Airtable Users table. Two records with one "
                "address would hold both people.",
                field=field,
                email=hub,
            )

    # ── 5. convert (validate) and write, or simulate ─────────────────────
    result = writer.update_located(target, row, {field: _value_to_send(f, user, hub)})

    # ── 6. remember it (Rule 2) and log (§5.12) ──────────────────────────
    status = result.status
    remember_sent(
        record,
        field,
        {
            "value": hub,
            "sent": dict(result.sent),
            "airtable_before": before,
            "simulated": result.simulated,
            "at": _utc_now().isoformat(),
            "by": actor_email,
            "item_id": item.id,
            "table": target.name,
            "row_id": row.row_id,
        },
    )
    log(
        "airtable_written" if result.written else "airtable_write_simulated",
        **common,
        old_value=before,
        new_value={"table": target.label, "row_id": row.row_id, "sent": dict(result.sent)},
    )
    out = {"field": field, "sent": hub, "airtable_before": before, "write": status, "row_id": row.row_id}
    if _is_blank(hub):
        out["confirm_clear"] = True
    return out


# ---------------------------------------------------------
# Scope names (2W-4, §5.6.1)
# ---------------------------------------------------------

_TABLE_LABELS = {"cluster": "Cluster", "program": "programs"}


class _ScopeRow:
    """One Airtable row a scope-name click renames: the scope's own row, or
    a cluster's C2 alias row in the programs copy."""

    def __init__(self, entity: str, rid: str, record: AirtableSyncRecordV2, expected: Any, *, alias_of: str | None = None):
        self.entity = entity
        self.rid = rid
        self.record = record
        self.expected = expected  # the name the item showed / last read
        self.alias_of = alias_of
        self.target: WriteTarget | None = None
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
    §5.6.1): the Hub's name goes to "Name" in the copy the sync reads.

    `log(entity, action, **kw)` (the resolution log: a cluster's alias row is
    logged under `program`). Raises AirtableSyncError (409, the router rolls
    back) for every refusal and writer error. Returns what was done, for
    `resolution_data`; the caller applies the Hub side (Rule 1).

      2. fresh Hub state: the scope (the cluster, for an alias item) is still
         linked to the record, and its name is still what the item showed
      3. the name is not another Airtable row's (`name_in_use_in_airtable`)
      4. every row read live FIRST (the scope's row, then for a cluster its
         C2 alias rows): already the Hub's name → that row is skipped
         (`airtable_already_equal`); otherwise it must still hold what the
         item showed, else `item_stale` (`side: "airtable"`)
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

    # ── 4. every row read live first ─────────────────────────────────────
    writer = make_writer(settings)
    for row in rows:
        target = writer.config.clusters if row.entity == "cluster" else writer.config.programs
        target.require("record_id", "name")
        row.target = target
        row.located = writer.locate(target, Locator.record_id(row.rid))
        row.before = normalize.text(row.located.fields.get(target.field_name("name")))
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
            result = writer.update_located(row.target, row.located, {"name": hub})
        except AirtableSyncError as exc:
            if not done:
                raise
            first = done[0]
            how = "renamed in Airtable" if first.write == WRITTEN else "simulated (test mode)"
            raise AirtableSyncError(
                "alias_write_failed",
                f"The cluster's row was {how}, but renaming its alias row in the programs table failed: {exc.message} "
                "Nothing was saved in the Hub. Answer again to retry: a row that already has the Hub's name is not "
                "written again.",
                cause=exc.code,
                airtable_record_id=row.rid,
                written=[r.rid for r in done],
                first_write=first.write,
                **{k: v for k, v in exc.details.items() if k == "status"},
            ) from exc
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
            "table": row.target.name,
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
            new_value={"table": row.target.label, "row_id": row.located.row_id, "sent": dict(result.sent)},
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
# A cluster or program made in the Hub (2W-5, §5.6.3, §5.8, §5.19)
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
    """Accept Hub on `scope_hub_added`: create the scope's row in the copy
    the sync reads. `log(entity, action, **kw)` (the resolution log). Raises
    AirtableSyncError (409, the router rolls back) for every refusal and
    writer error. Returns what was done, for `resolution_data`.

      2. fresh Hub state: the scope still exists, is still unlinked, has the
         item's type and name, and nothing was sent for it yet, else
         `item_stale` (`side: "hub"`)
      3. the name is not another Airtable row's, as the last runs read them
         (`name_in_use_in_airtable`, 2W-4's guard)
      4. the create, after the live check that no row of the copy has the
         name (`airtable_record_exists`): a cluster gets Name (+ Origin only
         when its Origin field is set), a program Name + Origin (the
         configured field and value; a value that is not one of the field's
         choices is `invalid_option`, never typecast; the field unset is
         `writeback_not_configured`). Written, or simulated (switch off)
      5. `hub_sent["row"]` on the scope's `hub:` record, holding the copy row
         id Airtable returned (none when simulated), the log row

    The scope is NOT linked here (Rule 1): a later run links it by the copy
    row id once Airtable fills the row's "Record ID" (§5.19)."""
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
    """Steps 2 to 5 of `accept_hub_scope_added`, for the click and for a
    run's automatic addition (2W-9A). `shown_name`: the Hub name the item
    showed, or the run read. A SIMULATED entry doesn't block once the switch
    is on (D23: its item came back)."""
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
    sent = (record.hub_sent or {}).get(ROW) if record is not None else None
    if isinstance(sent, dict) and not sent.get("simulated"):
        raise _stale("scope", side="hub")  # already sent: the next run links it

    # ── 3. no other Airtable row has the name ────────────────────────────
    _refuse_name_clash(db, hub, set())

    # ── 4. create (or simulate) ──────────────────────────────────────────
    writer = get_writer()
    target = writer.config.clusters if entity == "cluster" else writer.config.programs
    if isinstance(sent, dict) and not target.live:
        raise _stale("scope", side="hub")  # already simulated, and it would be again
    values: dict[str, Any] = {"name": hub}
    if entity == "program":
        target.require("name", "origin")  # never a program without Origin (§5.6.3)
    else:
        target.require("name")
    origin = writer.config.origin_hub_value if "origin" in target.fields else None
    if origin is not None:
        values["origin"] = origin
    # D29 (2W-6, F15 assumed): a program is created with its already LINKED
    # clusters' original ids in the bridge, so the automation sets them on
    # the new row. None linked yet → no bridge (never the clear word).
    clusters = linked_clusters_of(db, scope.id) if entity == "program" else []
    extra: dict[str, Any] = {}
    bridge_text = None
    if clusters:
        bridge_name, bridge_text = writer.bridge_cell(target, "cluster_bridge", clusters)
        extra[bridge_name] = bridge_text
    result = writer.create(target, values, absent=Locator.name(hub), extra_fields=extra or None)

    # ── 5. remember it (Rule 2) and log (§5.12) ──────────────────────────
    record = hub_record(db, SCOPE_HUB, scope.id, create=True)
    remember_sent(
        record,
        ROW,
        {
            "value": hub,
            "type": entity,
            "sent": dict(result.sent),
            "simulated": result.simulated,
            "at": _utc_now().isoformat(),
            **actor.stamp(),
            "table": target.name,
            "row_id": result.row_id,
            # D29: the clusters the create carried (pending once linked).
            "clusters": clusters,
            "bridge_text": bridge_text,
        },
    )
    log(
        entity,
        "airtable_written" if result.written else "airtable_write_simulated",
        airtable_record_id=key,
        hub_id=scope.id,
        subject=subject,
        field=ROW,
        old_value=None,
        new_value={
            "table": target.label, "row_id": result.row_id, "sent": dict(result.sent), "created": True,
            "clusters": clusters,
        },
    )
    return {
        "field": ROW,
        "sent": hub,
        "write": result.status,
        "row_id": result.row_id,
        "created": True,
        "type": entity,
        "table": target.label,
        "origin": origin,
        "fields": dict(result.sent),
        "clusters": clusters,
    }


def linked_clusters_of(db: Session, program_id: int) -> list[str]:
    """The original ids (`scopes.airtable_record_id`) of the LINKED Cluster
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
# Cluster links (2W-6, §5.6.4, §5.8 "The bridge", D18, D27)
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
    `cluster_edge_removed` ("put it back"): ONE bridge `update` on the
    program's row in the programs copy, holding the program's FULL intended
    list of original cluster ids (the automation replaces the link with it,
    D27). `log(entity, action, **kw)` (the resolution log). Raises
    AirtableSyncError (409, the router rolls back) for every refusal and
    writer error. Returns what was done, for `resolution_data`; the caller
    applies the Hub side (Rule 1).

      2. fresh Hub state: the program and the cluster are still linked to the
         item's records, the cluster is a Cluster scope, and the edge is
         still there (an add, a put-back: a SYNC edge) or still gone (a
         removal), else `item_stale` (`side: "hub"`)
      3. the program's row read live: "Cluster Record Id" must equal what the
         item showed (`side: "airtable"`), and the bridge must be empty or
         exactly the text the Hub last sent for that program (a list, or the
         clear word), else `item_stale` (`reason: "bridge_in_use"`)
      4. the full list: live "Cluster Record Id" + pending adds − pending
         removes (`hub_sent` on the program's record) ± this change; already
         equal to the live ids → `airtable_already_equal`, no write
      5. write or simulate through `set_id_list` (an empty list is the clear
         word); "Program Cluster" is never written; only the program side
      6. `hub_sent["cluster:<id>"]` + `hub_sent["cluster_bridge"]` on the
         program's `program` record, the log row with the full list sent"""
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
) -> dict:
    """Steps 2 to 6 of `accept_hub_cluster_link`, for the click and for a
    run's automatic addition (2W-9A). A run may send several links of one
    program: the automation may set an earlier one before the next is sent,
    so for a run a live list that differs from the snapshot only by what the
    Hub itself sent is not stale. Once the scopes switch is on, SIMULATED
    entries are part of no list (D23: they were never really sent)."""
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
    entries = link_entries(record.hub_sent)

    # ── 3. the program's row, read live ──────────────────────────────────
    writer = get_writer()
    target = writer.config.programs
    target.require("record_id", "cluster_record_ids", "cluster_bridge")
    if target.live:
        entries = real_link_entries(entries)
    row = writer.locate(target, Locator.record_id(rid))
    live = normalize.id_list(row.fields.get(target.field_name("cluster_record_ids")))
    shown = [c for c in shown_clusters or [] if isinstance(c, str)]
    ours: set[str] = set()
    if actor.is_run:
        sent = {c: e.get("op") for c, e in entries.items() if not e.get("kept")}
        sent.setdefault(crid, op)  # the very change being sent is there already
        ours = {c for c in set(live) - set(shown) if sent.get(c) == ADD} | {c for c in set(shown) - set(live) if sent.get(c) == REMOVE}
    if set(live) ^ set(shown) != ours:
        raise _stale("Airtable cluster list", field="cluster", shown=shown, now=live, side="airtable")
    bridge_now = normalize.text(row.fields.get(target.field_name("cluster_bridge")))
    last_sent = ((record.hub_sent or {}).get(BRIDGE_SENT) or {}).get("text")
    if bridge_now is not None and bridge_now != last_sent:
        raise AirtableSyncError(
            "item_stale",
            "The program's bridge field in Airtable holds something the Hub did not send last: an earlier write "
            "is still on its way, or someone else wrote it. The next run re-checks.",
            side="airtable",
            reason="bridge_in_use",
            field="cluster",
            now=bridge_now,
        )

    # ── 4. the full list ─────────────────────────────────────────────────
    others = {c: e for c, e in entries.items() if c != crid}  # this change replaces its own entry
    intended = full_link_list(live, others, **({"add": crid} if op == ADD else {"remove": crid}))
    common = {"airtable_record_id": rid, "hub_id": program.id, "subject": subject, "field": "cluster"}
    if intended == live:
        log("program", "airtable_already_equal", **common, old_value=live, new_value=intended)
        return {"field": "cluster", "cluster": crid, "op": op, "sent": intended, "airtable_before": live,
                "write": "already_equal", "row_id": row.row_id}

    # ── 5. write (or simulate) ───────────────────────────────────────────
    result = writer.set_id_list_located(target, row, "cluster_bridge", intended)
    text = next(iter(result.sent.values()))

    # ── 6. remember it (Rule 2) and log (§5.12; F19: the full list) ──────
    at = _utc_now().isoformat()
    simulated = result.simulated
    remember_sent(record, link_key(crid), {
        "op": op, "list": intended, "text": text, "airtable_before": live, "simulated": simulated, "at": at,
        **actor.stamp(), "table": target.name, "row_id": row.row_id,
        "cluster_scope_id": cluster.id,
    })
    remember_sent(record, BRIDGE_SENT, {
        "text": text, "ids": intended, "simulated": simulated, "at": at, **actor.stamp(),
    })
    action = {WRITTEN: "airtable_written", SIMULATED: "airtable_write_simulated"}.get(
        result.status, "airtable_bridge_unchanged"  # the bridge already holds exactly this list
    )
    log(
        "program",
        action,
        **common,
        old_value={"cluster_record_ids": live, "bridge": bridge_now},
        new_value={
            "table": target.label, "row_id": row.row_id, "sent": dict(result.sent), "list": intended,
            "cluster": crid, "op": op,
        },
    )
    return {
        "field": "cluster",
        "cluster": crid,
        "op": op,
        "sent": intended,
        "text": text,
        "airtable_before": live,
        "write": result.status,  # written / simulated / unchanged
        "row_id": row.row_id,
    }


# ---------------------------------------------------------
# Assignments (2W-7, §5.7.1, §5.7.2, D30)
# ---------------------------------------------------------


def pick_designation(designations: list[str], data: dict) -> str:
    """Role → Designation at the click (§5.7): exactly one mapped → used;
    several → `data.designation` must be one of them (409 `pick_needed`
    without it, `invalid_data` for any other value); none → 409
    `no_designation_mapped` (the mapping changed since the item was raised)."""
    if not designations:
        raise AirtableSyncError(
            NO_DESIGNATION,
            "No Designation is mapped to this role, so there is nothing to send to Airtable.",
        )
    asked = data.get("designation")
    if asked is not None:
        if isinstance(asked, str):
            for d in designations:
                if normalize_designation(d) == normalize_designation(asked):
                    return d
        raise AirtableSyncError(
            "invalid_data", "Pick one of the Designations mapped to this role (data.designation).", designations=designations
        )
    if len(designations) == 1:
        return designations[0]
    raise AirtableSyncError(
        "pick_needed",
        "Several Designations are mapped to this role: pick the one to send (data.designation).",
        designations=designations,
    )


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
    Program Roles row of the pair (`Locator.pair`) in the copy the sync
    reads. `log(action, **kw)` (the resolution log). Raises AirtableSyncError
    (409, the router rolls back) for every refusal and writer error. Returns
    what was done, for `resolution_data`; the caller applies the Hub side
    (Rule 1).

    Write the Designation (the Hub row is on the pair's scope):
      2. fresh Hub state: the person linked and live, the pair's record
         theirs, the managed row still the item's (id, role, scope), else
         `item_stale` (`side: "hub"`); the Designation for its role
         (`pick_designation`)
      3. the row read live: already the Hub's Designation →
         `airtable_already_equal`, no write; otherwise it must still be the
         item's (`side: "airtable"`)
      4. `update_located` (a single select: one of the field's choices, else
         `invalid_option`, never typecast), written or simulated
    Delete the row (the Hub row is gone, D30):
      2. fresh Hub state as above, and the Hub row still gone (no managed
         row, the person holding neither the agreed nor Airtable's pair
         again), else `item_stale` (`side: "hub"`); `data.confirm_delete`
         needed (409 `confirm_needed`), before any Airtable call
      3. the row read live: none left → `airtable_already_equal`; it must be
         the only match (`airtable_record_ambiguous`) and its Designation
         still the item's (`side: "airtable"`)
      4. `delete_located` (Program Roles only), written or simulated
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
    shown = payload["airtable"]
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
        designation = pick_designation(designations_for_role(db, managed.role_id), data)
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
        if not data.get("confirm_delete"):
            raise AirtableSyncError(
                "confirm_needed",
                "Accept Hub deletes this row from Airtable's Program Roles table, and so from the original Program "
                "Roles table too. Confirm to delete it.",
                op=OP_DELETE,
            )

    # ── 3. the row, read live ────────────────────────────────────────────
    writer = make_writer(settings)
    target = writer.config.program_roles
    target.require("employee_record_id", "program_record_id", "designation")
    field_name = target.field_name("designation")
    common = {"airtable_record_id": rid, "hub_id": user.id, "subject": item.subject, "field": op if op == OP_DESIGNATION else ROW}
    try:
        row = writer.locate(target, Locator.pair(employee, program))
    except AirtableSyncError as exc:
        if op != OP_DELETE or exc.code != AIRTABLE_RECORD_NOT_FOUND:
            raise
        log("airtable_already_equal", **common, old_value=None, new_value="deleted")
        return {"field": ROW, "op": op, "sent": None, "airtable_before": None, "write": "already_equal",
                "row_id": None, "table": target.label, "deleted": False}
    before = _designation_text(row.fields.get(field_name))
    if op == OP_DESIGNATION and normalize_designation(before) == normalize_designation(designation or ""):
        log("airtable_already_equal", **common, old_value=before, new_value=designation)
        return {"field": op, "op": op, "sent": designation, "airtable_before": before, "write": "already_equal",
                "row_id": row.row_id, "table": target.label}
    if normalize_designation(before) != normalize_designation(shown_designation):
        raise _stale("Airtable Designation", field="designation", shown=shown_designation, now=before, side="airtable")

    # ── 4. write (or simulate) ───────────────────────────────────────────
    at = _utc_now().isoformat()
    if op == OP_DESIGNATION:
        result = writer.update_located(target, row, {"designation": designation})
        entry = {
            "op": op, "value": designation, "role_id": managed.role_id, "scope_id": managed.scope_id,
            "assignment_id": managed.id, "airtable_before": before, "sent": dict(result.sent),
        }
    else:
        result = writer.delete_located(target, row)
        entry = {"op": op, "designation": before, "airtable_before": dict(row.fields)}
    entry.update({"simulated": result.simulated, "at": at, "by": actor_email, "item_id": item.id,
                  "table": target.name, "row_id": row.row_id})

    # ── 5. remember it (Rule 2) and log (§5.12) ──────────────────────────
    forget_sent(record, SENT_DELETE if op == OP_DESIGNATION else SENT_DESIGNATION)
    remember_sent(record, SENT_DESIGNATION if op == OP_DESIGNATION else SENT_DELETE, entry)
    log(
        "airtable_written" if result.written else "airtable_write_simulated",
        **common,
        old_value=before if op == OP_DESIGNATION else dict(row.fields),
        new_value={"table": target.label, "row_id": row.row_id, "sent": dict(result.sent), "deleted": op == OP_DELETE},
    )
    out = {"field": common["field"], "op": op, "sent": designation, "airtable_before": before, "write": result.status,
           "row_id": row.row_id, "table": target.label}
    if op == OP_DELETE:
        out.update({"deleted": True, "confirm_delete": True})
    return out


# ---------------------------------------------------------
# New Program Roles rows (2W-8, §5.7.3, §5.7.5, §5.19)
# ---------------------------------------------------------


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


def _refuse_if_sent(db: Session, key: str, assignment_id: int | None, *, live: bool = False) -> None:
    """A row for the pair, or for this assignment, was already sent and is
    still on its way: `item_stale` (the next run reads it as pending). With
    the switch on (`live`) a SIMULATED one is not (D23: it was never sent)."""
    for t in load_sent_rows(db):
        if live and t.simulated:
            continue
        if t.key == key or (assignment_id is not None and t.assignment_id == assignment_id):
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


def _row_entry(result: Any, writer: AirtableWriter, *, key: str, user_id: int, assignment: RoleAssignmentV2, designation: str,
               actor: Actor) -> dict:
    """The `hub_sent["row"]` entry of a created (or simulated) row."""
    target = writer.config.program_roles
    return {
        "key": key,
        "user_id": user_id,
        "assignment_id": assignment.id,
        "role_id": assignment.role_id,
        "scope_id": assignment.scope_id,
        "designation": designation,
        "program_bridge": split_key(key)[1],
        "sent": dict(result.sent),
        "simulated": result.simulated,
        "at": _utc_now().isoformat(),
        **actor.stamp(),
        "table": target.name,
        "row_id": result.row_id,
    }


def _log_created(log: LogFn, writer: AirtableWriter, result: Any, common: dict) -> None:
    log(
        "airtable_written" if result.written else "airtable_write_simulated",
        **common,
        old_value=None,
        new_value={"table": writer.config.program_roles.label, "row_id": result.row_id, "sent": dict(result.sent), "created": True},
    )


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
    pair's Program Roles row in the copy. Raises AirtableSyncError (409, the
    router rolls back) for every refusal and writer error.

      1. the picks, before any Airtable call: the assignment
         (`pick_assignment`), then the Designation (`pick_designation`)
      2. fresh Hub state: the person linked and live; the assignment still
         theirs, hand-made, with the item's role and scope; its scope still
         the program's; nothing on its way for it, else `item_stale`
      3. `create_program_role` (the two bridges and the Designation; refused
         when a row has the pair, in the pair key or in the bridges)
      4. `hub_sent["row"]` with the copy row id on the assignment's `hub:`
         record, the log row
    The assignment stays hand-made (Rule 1): a run adopts it once the row's
    pair key is there."""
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
    """Steps 2 to 4 of `accept_hub_assignment_added`, for the click and for a
    run's automatic addition (2W-9A). `shown`: the assignment (id, role,
    scope) the item showed, or the run read."""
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
    writer = get_writer()
    _refuse_if_sent(db, rid, row.id, live=writer.config.program_roles.live)
    designation = pick_designation(designations_for_role(db, row.role_id), data)

    result = writer.create_program_role(employee, program, designation)

    record = hub_record(db, ASSIGNMENT_HUB, row.id, create=True)
    remember_sent(
        record, SENT_ROW,
        _row_entry(result, writer, key=rid, user_id=user.id, assignment=row, designation=designation, actor=actor),
    )
    _log_created(log, writer, result, {"airtable_record_id": rid, "hub_id": user.id, "subject": subject, "field": SENT_ROW})
    return {
        "field": SENT_ROW, "op": OP_CREATE, "sent": designation, "write": result.status, "row_id": result.row_id,
        "created": True, "assignment_id": row.id, "table": writer.config.program_roles.label, "fields": dict(result.sent),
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
    created again, with the Designation the pair had, or the one for the
    row's current role when an admin changed it (`pick_designation`).

    Fresh Hub state: the person linked and live, the pair's record theirs
    and agreed, the managed row still the sync's and the item's, still on the
    program, nothing on its way, else `item_stale`. The picks come before any
    Airtable call. Hub-side nothing changes: the record is kept with
    `hub_sent["row"]`, so the pair waits (step `_put_back_pending`) and reads
    as unchanged once the row is there."""
    if item.kind != ASSIGNMENT_REMOVED or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    rid = item.airtable_record_id
    employee, program = split_key(rid)
    user = _pair_user(db, employee, item.hub_id)
    record = _pair_record(db, rid, user)
    row = _managed(db, record, (item.payload or {}).get("assignment"))
    if row.source != "airtable_sync" or row.scope_id != record.base.get("scope_id") or program_scope_id(db, program) != row.scope_id:
        raise _stale("Hub assignment", side="hub", field="assignment")
    _refuse_if_sent(db, rid, row.id)
    if row.role_id == record.base.get("role_id") and record.base.get("designation"):
        designations = [record.base["designation"]]
    else:
        designations = designations_for_role(db, row.role_id)
    designation = pick_designation(designations, data)

    writer = make_writer(settings)
    result = writer.create_program_role(employee, program, designation)

    forget_sent(record, SENT_DESIGNATION, SENT_DELETE)
    remember_sent(
        record, SENT_ROW,
        _row_entry(result, writer, key=rid, user_id=user.id, assignment=row, designation=designation, actor=Actor.click(item, actor_email)),
    )
    _log_created(log, writer, result, {"airtable_record_id": rid, "hub_id": user.id, "subject": item.subject, "field": SENT_ROW})
    return {
        "field": SENT_ROW, "op": OP_CREATE, "sent": designation, "write": result.status, "row_id": result.row_id,
        "created": True, "put_back": True, "assignment_id": row.id, "table": writer.config.program_roles.label,
        "fields": dict(result.sent),
    }


# ---------------------------------------------------------
# A moved assignment (2W-8, §5.7.1, D13)
# ---------------------------------------------------------


def _bridge_refusal(now: Any) -> AirtableSyncError:
    return AirtableSyncError(
        "item_stale",
        "The row's program bridge in Airtable holds something the Hub did not send last: an earlier move is still on "
        "its way, or someone else wrote it. The next run re-checks.",
        side="airtable", reason="bridge_in_use", field="program", now=now,
    )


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
    programs).

      1. the Designation pick (only when the role changed too) and the
         confirmation, before any Airtable call
      2. fresh Hub state: person, record, the managed row (id, role, scope),
         its scope still the new program's, nothing on its way, else
         `item_stale` (`side: "hub"`)
      3. path A, `…_MOVE_BY_UPDATE` on (the default): the old pair's ONE row;
         its program bridge empty (or exactly what the Hub last sent, or is
         about to send), its Designation the item's, no row for the new pair
         (pair key or bridges). ONE update: the program bridge, plus the
         Designation when the role changed
         path B, off: create the new pair's row (or find it, after an
         earlier click whose delete failed: by the pair, by the bridges, or
         by the row id it recorded), THEN delete the old row. A failed delete
         rolls the answer back but keeps the created row's id
         (`after_rollback`), so a retry never makes a second one
      4. Hub side: the row becomes manual (Rule 1) until a run adopts it
         from the new pair (`hub_sent["row"]` on its `hub:` record, with
         `from_key`); the OLD pair's record keeps its base and gets
         `hub_sent["move"]`, so a run that still shows the old row doesn't
         give the old assignment back"""
    if assignment_op(item) != OP_MOVE or not offers_accept_hub(item):
        raise AirtableSyncError("invalid_choice", "Accept Hub is not offered for this item.")
    payload = item.payload or {}
    old_key = item.airtable_record_id
    employee, old_program = split_key(old_key)
    shown = payload["airtable"]
    shown_designation = shown.get("designation") or ""
    new_program = payload["move"].get("program_record_id") or ""
    new_key = pair_key(employee, new_program)

    # ── 2. fresh Hub state ───────────────────────────────────────────────
    user = _pair_user(db, employee, item.hub_id)
    record = _pair_record(db, old_key, user)
    row = _managed(db, record, payload.get("hub"))
    if row.source != "airtable_sync" or program_scope_id(db, new_program) != row.scope_id:
        raise _stale("Hub assignment", side="hub", field="assignment")
    half_done = None
    for t in load_sent_rows(db):
        if t.assignment_id == row.id and t.entry.get("partial") and t.key == new_key:
            half_done = t.entry
        elif t.assignment_id == row.id or t.key == new_key:
            raise _stale("Hub assignment", side="hub", field="assignment", reason="already_sent")

    # ── 1. the pick and the confirmation ─────────────────────────────────
    mapped = designations_for_role(db, row.role_id)
    role_changed = row.role_id != shown.get("role_id")
    designation = pick_designation(mapped if role_changed or not mapped else [shown_designation], data)
    if not data.get("confirm_move"):
        raise AirtableSyncError(
            "confirm_needed",
            "Accept Hub moves this row to another program in Airtable's Program Roles table. Confirm to move it.",
            op=OP_MOVE,
            from_program=payload.get("program_name"),
            to_program=payload["move"].get("program_name"),
        )

    # ── 3. Airtable ──────────────────────────────────────────────────────
    writer = make_writer(settings)
    target = writer.config.program_roles
    target.require("employee_record_id", "program_record_id", "designation", "employee_bridge", "program_bridge")
    common = {"airtable_record_id": old_key, "hub_id": user.id, "subject": item.subject, "field": SENT_MOVE}

    def entry_of(result: Any, **extra: Any) -> dict:
        return {
            **_row_entry(result, writer, key=new_key, user_id=user.id, assignment=row, designation=designation, actor=Actor.click(item, actor_email)),
            "op": OP_MOVE, "from_key": old_key, **extra,
        }

    def check_designation(old_row: LocatedRow) -> str:
        live = _designation_text(old_row.value(target, "designation"))
        if normalize_designation(live) != normalize_designation(shown_designation):
            raise _stale("Airtable Designation", field="designation", shown=shown_designation, now=live, side="airtable")
        return live

    old_row_id: str | None
    if writer.config.move_by_update and half_done is None:
        old_row = writer.locate(target, Locator.pair(employee, old_program))
        check_designation(old_row)
        bridge_now = normalize.text(old_row.value(target, "program_bridge"))
        last_sent = ((record.hub_sent or {}).get(SENT_BRIDGE) or {}).get("text")
        _name, bridge_text = writer.bridge_cell(target, "program_bridge", [new_program])
        if bridge_now is not None and bridge_now not in (last_sent, bridge_text):
            raise _bridge_refusal(bridge_now)
        for locator in (Locator.pair(employee, new_program), Locator.bridge_pair(employee, new_program)):
            writer.require_absent(target, locator)
        values: dict[str, Any] = {"program_bridge": bridge_text}
        if role_changed:
            values["designation"] = designation
        result = writer.update_located(target, old_row, values)
        entry = entry_of(result)
        old_row_id = old_row.row_id
        created = deleted = False
        log(
            "airtable_written" if result.written else "airtable_write_simulated",
            **common,
            old_value=dict(old_row.fields),
            new_value={"table": target.label, "row_id": old_row.row_id, "sent": dict(result.sent), "to": new_key},
        )
        remember_sent(record, SENT_BRIDGE, {"text": bridge_text, "at": entry["at"], "simulated": result.simulated})
        write = result.status
    else:
        # Path B: every check first, then create, then delete.
        old_rows = writer.find(target, Locator.pair(employee, old_program))
        if len(old_rows) > 1:
            writer.locate(target, Locator.pair(employee, old_program))  # raises airtable_record_ambiguous
        old_row = old_rows[0] if old_rows else None
        if old_row is not None:
            check_designation(old_row)
        there = {
            r.row_id
            for locator in (Locator.pair(employee, new_program), Locator.bridge_pair(employee, new_program))
            for r in writer.find(target, locator)
        }
        if half_done is not None and half_done.get("row_id"):
            there.add(half_done["row_id"])
        if len(there) > 1:
            raise AirtableSyncError(
                "airtable_record_ambiguous",
                f"{len(there)} rows in the Airtable {target.label} table are this person on the new program.",
                target=target.name, row_ids=sorted(there),
            )
        if old_row is None and not there:
            writer.locate(target, Locator.pair(employee, old_program))  # raises airtable_record_not_found
        created = not there
        if created:
            result = writer.create_program_role(employee, new_program, designation)
            entry = entry_of(result)
            _log_created(log, writer, result, common)
        else:
            entry = entry_of(
                WriteResult("create", target.name, next(iter(there)), None, {}, WRITTEN if target.live else SIMULATED), found=True
            )
        deleted = old_row is not None
        old_row_id = old_row.row_id if old_row is not None else None
        if old_row is not None:
            try:
                gone = writer.delete_located(target, old_row)
            except AirtableSyncError as exc:
                if entry["row_id"] and not entry["simulated"]:
                    half = {**entry, "partial": True}
                    assignment_id = row.id

                    def keep_row_id(session: Session) -> None:
                        remember_sent(hub_record(session, ASSIGNMENT_HUB, assignment_id, create=True), SENT_ROW, half)

                    failed = AirtableSyncError(
                        "move_delete_failed",
                        f"The new row is in Airtable, but deleting the old one failed: {exc.message} Answer again to "
                        "retry: the new row is not created again.",
                        cause=exc.code, row_id=entry["row_id"],
                        **{k: v for k, v in exc.details.items() if k == "status"},
                    )
                    failed.after_rollback = keep_row_id
                    raise failed from exc
                raise
            log(
                "airtable_written" if gone.written else "airtable_write_simulated",
                **common,
                old_value=dict(old_row.fields),
                new_value={"table": target.label, "row_id": old_row.row_id, "sent": {}, "deleted": True},
            )
        write = WRITTEN if target.live else SIMULATED

    # ── 4. Hub side (Rule 1) and Rule 2 ──────────────────────────────────
    row.source = "manual"
    record.managed_assignment_id = None
    forget_sent(record, SENT_DESIGNATION, SENT_DELETE)
    remember_sent(record, SENT_MOVE, {
        "to_key": new_key, "assignment_id": row.id, "role_id": row.role_id, "scope_id": row.scope_id,
        "row_id": old_row_id, "simulated": bool(entry["simulated"]), "by_update": not (created or deleted or entry.get("found")),
        "at": entry["at"], "by": actor_email, "item_id": item.id,
    })
    remember_sent(hub_record(db, ASSIGNMENT_HUB, row.id, create=True), SENT_ROW, entry)
    return {
        "field": SENT_MOVE, "op": OP_MOVE, "sent": designation if (role_changed or created) else None, "write": write,
        "row_id": entry["row_id"], "table": target.label, "created": created, "deleted": deleted,
        "to_program": payload["move"].get("program_name"), "assignment_id": row.id, "confirm_move": True,
    }


__all__ = [
    "ACCEPT_HUB",
    "ASSIGNMENT_KINDS",
    "Actor",
    "SYNC_RUN",
    "send_assignment_added",
    "send_cluster_link",
    "send_scope_added",
    "accept_hub_assignment_added",
    "accept_hub_assignment_move",
    "accept_hub_put_back",
    "pick_assignment",
    "program_scope_id",
    "accept_hub_assignment",
    "assignment_op",
    "pick_designation",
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
