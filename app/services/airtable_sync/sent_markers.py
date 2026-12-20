"""The marker of a row the Hub sent to Airtable WITHOUT getting it linked
(middleware plan §5.3, R21; phase C-2). ONE place: `two_way.py` writes it, the
Scopes and Program Roles steps and `additions.py` read it. Pure functions on a
sync record's `hub_sent`, no I/O and no import of a step.

A create the middleware answers is linked at once, by the id it returns, in
the same commit: it leaves NO marker. Only two creates leave one:

  simulated   the table's switch (or the environment's) was off: nothing was
              sent (D23)
  unknown     the POST may or may not have made the row (`outcome_unknown`
              from the sink). The transaction was rolled back, so the marker
              is written in its OWN commit afterwards. Never sent again by
              itself.
              Also (cause "not_linked"): the row WAS made, but the Hub did not
              link it, because the read after the create did not show it
              with a "Record ID" equal to its id (the Record ID safety rule).
              Written in the create's own commit. Settled like any unknown
              one: the next run links the row by its name or pair

WHERE: `hub_sent["row"]` of the thing's `hub:` record (two_way.hub_record):
entity `assignment_hub`, key `hub:<role_assignments.id>`, for a Program Roles
row (a new one, a put back and a move alike); entity `scope_hub`, key
`hub:<scopes.id>`, for a cluster or program; entity `user_hub`, key
`hub:<users.id>`, for a person (middleware plan §5.9). ONE entry per record.

THE SHAPE (every key is always present unless marked optional):

    hub_sent["row"] = {
        "outcome": "unknown" | "simulated",
        "at": "<ISO 8601 UTC time of the send>",
        "table": "clusters" | "programs" | "program_roles" | "users",   # the sink's entity
        "sent": {<middleware field key>: <cell>},             # what was (or would have been) POSTed
        "by": <the admin's email, or "sync run">,
        "item_id": <int or None>,
        "run_id": <int>,                    # optional: only when a run sent it
        "cause": "timeout" | "connection" | "status" | "body"   # optional: unknown only. The sink's
                 | "not_linked",                                 # cause of `outcome_unknown`, or "not_linked"

        # a Program Roles row (table "program_roles"):
        "kind": "added" | "put_back" | "move",
        "key": "<employee record id>|<program record id>",     # the PAIR that was sent
        "employee_record_id": "rec...",
        "program_record_id": "rec...",
        "designation": "<the Designation sent>",
        "user_id": <users.id>,
        "assignment_id": <role_assignments.id>,
        "role_id": <int>, "scope_id": <int>,                   # the assignment as it was sent
        "from_key": "<the old pair>",       # optional: kind "move" only

        # a cluster or program (table "clusters" / "programs"):
        "type": "cluster" | "program",
        "value": "<the NAME that was sent>",                   # match by this, never the Hub's name now
        "scope_id": <scopes.id>,
        "clusters": ["rec...", ...],                           # the cluster ids a program was sent with

        # a person (table "users"):
        "type": "user",
        "value": "<the NAME the person had when sent>",
        "user_id": <users.id>,
        "work_email": "<the Work Email sent>",                 # match by this
        "alias_email": "<the Alias Email sent>" | None,
    }

There is NO row id in it, ever: a row is linked by its pair, its name or (a
person) its address.

An entry under "row" WITHOUT a valid "outcome" is old data (the bridge design:
`row_id`, `simulated`, `program_bridge`, ...). `marker_of` does not return it,
so new code ignores it (owner, 2026-12-14).

When an entry ends without the thing getting linked, the record keeps only the
slim marker that it was sent once, so a run never sends it by itself again:

    hub_sent = {"sent_once": {"reason": "<why it ended>", "at": "<ISO 8601 UTC>"}}

(`end_marker`). A record may hold "sent_once" and a newer "row" entry together
(asked again, then sent again).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

ROW = "row"  # the hub_sent key (scopes_step.ROW and program_roles_step.SENT_ROW are this)
SENT_ONCE = "sent_once"  # (program_roles_step.SENT_ONCE is this)

UNKNOWN = "unknown"
SIMULATED = "simulated"
OUTCOMES = frozenset({UNKNOWN, SIMULATED})

KIND_ADDED = "added"
KIND_PUT_BACK = "put_back"
KIND_MOVE = "move"
KINDS = frozenset({KIND_ADDED, KIND_PUT_BACK, KIND_MOVE})

# `cause` of an unknown marker whose row exists but was not linked (the
# Record ID safety rule). The sink's own causes are timeout / connection /
# status / body.
CAUSE_NOT_LINKED = "not_linked"

# In `latest_airtable` of a `program_role` record (NOT in a marker): the row
# ids of the pair's Program Roles rows (R19). Never a field of the row.
ROW_IDS = "row_ids"

# Cluster links (NOT row markers): the `hub_sent` keys `cluster:<Record Id>`
# on a `program` record (scopes_step.LINK_PREFIX is this). An entry of the
# bridge design holds the bridge `text` that was sent; a current one never
# has that key. Old ones are ignored by new code, like an old "row" entry.
LINK_PREFIX = "cluster:"


def is_old_link_entry(entry: Any) -> bool:
    return isinstance(entry, Mapping) and "text" in entry


# The log row of an `unknown` send (owner, 2026-12-14).
ACTION_OUTCOME_UNKNOWN = "airtable_write_outcome_unknown"
# The log row of a click that changed one Airtable row and then failed on the
# next (plan_airtable_answer_history §5): the answer is rolled back, the first
# change is not. Written after the rollback, only when that change was real.
ACTION_PARTIAL = "airtable_write_partial"
# The log row of a click whose change or delete got no clear reply
# (`write_unconfirmed`, a server error or a lost connection): Airtable may
# have applied it. No marker goes with it:
# the next run reads the row and sees.
ACTION_UNCONFIRMED = "airtable_write_unconfirmed"
# A run's side of an `unknown` entry (owner, 2026-12-14): the log row when the
# first run after the send does not show the row, and the summary count of
# the entries still waiting for such a run.
ACTION_NOT_CREATED = "airtable_write_not_created"
COUNT_UNKNOWN = "airtable_writes_unknown"
# `sent_once.reason` when a run ends an `unknown` entry.
REASON_NOT_CREATED = "not_created"
REASON_SEEN = "seen_not_linked"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sent_before(entry: Any, started_at: datetime | None) -> bool:
    """Whether the entry was sent BEFORE a run that started at `started_at`:
    only such a run's read can tell whether the row exists. False (the entry
    keeps waiting) when either time is missing or unreadable. A time without
    a zone is read as UTC."""
    raw = entry.get("at") if isinstance(entry, Mapping) else None
    if not isinstance(raw, str) or started_at is None:
        return False
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    return at < started_at


def marker_of(hub_sent: Any) -> dict | None:
    """The record's row marker, or None: no entry, or an OLD one (no valid
    `outcome`), which is ignored. `hub_sent` is stored JSON: an `outcome` of
    any other type (a list, a dict, a number) is no outcome, never an error."""
    entry = hub_sent.get(ROW) if isinstance(hub_sent, Mapping) else None
    if not isinstance(entry, dict):
        return None
    outcome = entry.get("outcome")
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        return None
    return entry


def is_unknown(entry: Any) -> bool:
    return isinstance(entry, Mapping) and entry.get("outcome") == UNKNOWN


def is_simulated(entry: Any) -> bool:
    """A row marker whose outcome is `simulated`. Any OTHER `hub_sent` entry
    (a name, a cluster link, a Designation, a delete: the by-value entries,
    which have no `outcome`) says it with its own `simulated` flag."""
    if not isinstance(entry, Mapping):
        return False
    if "outcome" in entry:
        return entry.get("outcome") == SIMULATED
    return bool(entry.get("simulated"))


def sent_once_of(hub_sent: Any) -> dict | None:
    """The slim "sent once" marker, or None."""
    entry = hub_sent.get(SENT_ONCE) if isinstance(hub_sent, Mapping) else None
    return entry if isinstance(entry, dict) else None


def _base(outcome: str, *, table: str, sent: Mapping[str, Any], stamp: Mapping[str, Any], cause: str | None) -> dict:
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}")
    entry: dict[str, Any] = {"outcome": outcome, "at": _now(), "table": table, "sent": dict(sent)}
    entry.update({"by": stamp.get("by"), "item_id": stamp.get("item_id")})
    if "run_id" in stamp:
        entry["run_id"] = stamp["run_id"]
    if outcome == UNKNOWN and cause:
        entry["cause"] = cause
    return entry


def assignment_marker(
    outcome: str,
    *,
    kind: str,
    key: str,
    designation: str,
    user_id: int,
    assignment_id: int,
    role_id: int,
    scope_id: int,
    sent: Mapping[str, Any],
    stamp: Mapping[str, Any],
    from_key: str | None = None,
    cause: str | None = None,
) -> dict:
    """The entry of a Program Roles row sent for one assignment. `stamp`:
    who sent it (`two_way.Actor.stamp()`)."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    employee, _, program = key.partition("|")
    entry = _base(outcome, table="program_roles", sent=sent, stamp=stamp, cause=cause)
    entry.update(
        {
            "kind": kind,
            "key": key,
            "employee_record_id": employee,
            "program_record_id": program,
            "designation": designation,
            "user_id": user_id,
            "assignment_id": assignment_id,
            "role_id": role_id,
            "scope_id": scope_id,
        }
    )
    if kind == KIND_MOVE and from_key:
        entry["from_key"] = from_key
    return entry


def scope_marker(
    outcome: str,
    *,
    table: str,
    scope_type: str,
    name: str,
    scope_id: int,
    clusters: list[str],
    sent: Mapping[str, Any],
    stamp: Mapping[str, Any],
    cause: str | None = None,
) -> dict:
    """The entry of a cluster or program row sent for one scope. `name` is
    the name that was SENT: a later Hub rename must not change it."""
    entry = _base(outcome, table=table, sent=sent, stamp=stamp, cause=cause)
    entry.update({"type": scope_type, "value": name, "scope_id": scope_id, "clusters": list(clusters)})
    return entry


def user_marker(
    outcome: str,
    *,
    name: str,
    user_id: int,
    work_email: str,
    alias_email: str | None,
    sent: Mapping[str, Any],
    stamp: Mapping[str, Any],
    cause: str | None = None,
) -> dict:
    """The entry of a Users row sent for one person. The addresses are the
    ones that were SENT: a later run finds the row by them."""
    entry = _base(outcome, table="users", sent=sent, stamp=stamp, cause=cause)
    entry.update({"type": "user", "value": name, "user_id": user_id, "work_email": work_email, "alias_email": alias_email})
    return entry


def set_marker(record: Any, entry: dict) -> None:
    """Put the entry on the `hub:` record (a new dict, so the JSON column is
    seen as changed). Any "sent_once" stays; an old "row" entry is replaced."""
    if marker_of({ROW: entry}) is None:
        raise ValueError("a row marker needs an outcome")
    if "row_id" in entry:
        raise ValueError("a row marker never holds a row id")
    record.hub_sent = {**(record.hub_sent or {}), ROW: entry}


def end_marker(record: Any, reason: str) -> None:
    """The entry is over WITHOUT the thing getting linked: only the slim
    "sent once" marker stays on the record."""
    record.hub_sent = {SENT_ONCE: {"reason": reason, "at": _now()}}


__all__ = [
    "ACTION_NOT_CREATED",
    "ACTION_OUTCOME_UNKNOWN",
    "ACTION_PARTIAL",
    "ACTION_UNCONFIRMED",
    "CAUSE_NOT_LINKED",
    "COUNT_UNKNOWN",
    "REASON_NOT_CREATED",
    "REASON_SEEN",
    "sent_before",
    "KIND_ADDED",
    "KIND_MOVE",
    "KIND_PUT_BACK",
    "KINDS",
    "LINK_PREFIX",
    "is_old_link_entry",
    "OUTCOMES",
    "ROW",
    "ROW_IDS",
    "SENT_ONCE",
    "SIMULATED",
    "UNKNOWN",
    "assignment_marker",
    "end_marker",
    "is_simulated",
    "is_unknown",
    "marker_of",
    "scope_marker",
    "sent_once_of",
    "set_marker",
    "user_marker",
]
