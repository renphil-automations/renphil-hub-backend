"""Writing to Airtable through the colleague's middleware
(AI Docs/plan_airtable_middleware_2026-12-10.md §5.3 to §5.5, phase C-1; the
middleware's API reference of 2026-12-07 plus MW3, MW15 and MW17).

The ONLY module that sends POST, PATCH or DELETE to the middleware.
`middleware_source.py` stays GET-only. Wired since phase C-3:
two_way.make_writer builds this sink when the sync reads through the
middleware (2-way on the direct source is refused before it gets here).

The rules it keeps:
  - Every request leaves from `MiddlewareSink._send`, which enforces the whole
    matrix by itself, whatever its caller checked: a POST, PATCH or DELETE
    only for a table that is live (the environment's switch
    AIRTABLE_MIDDLEWARE_WRITES, the middleware source AND the table's
    switch), only the operations and fields `ENTITIES` allows, and only the
    documented body and query shapes. The public operations never get that
    far for a table that is not live: they validate, read, run the stale
    check and return a SIMULATED result.
  - Everything is validated BEFORE any HTTP call: the entity, the operation,
    the field names, the values and their shapes.
  - Read before write: an update or a delete first reads the table (there is
    no GET by id), finds the record by its row id and compares the fields the
    caller names with what the Hub last saw. An update must name every field
    it writes; a delete the whole row. Any difference: nothing written.
  - Values leave in the middleware's shapes (MW17): a record-id field is
    always an array, an empty text is "", an empty select is JSON null. No
    word ever stands for "empty". `typecast` is never sent.
  - A create is never repeated when the row may exist: only a 429 and a
    connect timeout are retried. Anything unclear is `outcome_unknown`; an
    update or delete that may have been applied is `write_unconfirmed`.
    One that fails with a server error or a lost connection keeps that error
    (and its retries), with `may_be_applied` set on it.
  - Redirects are never followed (the X-API-Key header would travel on).
  - Errors are short `AirtableSyncError`s that carry neither the key, the URL
    nor the middleware's body text. The log names the method, the path and
    the status or the exception's class, nothing else. Nothing is cached.

Usage:
    sink = MiddlewareSink(build_sink_config(get_settings()), profile="click")
    sink.update("clusters", "rec...", {"name": "New"}, expected={"name": "Old"})

Fields are the middleware's KEYS everywhere here (MW41): values, `expected`,
the query and the body. Messages show each key's label.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import requests
from urllib3.exceptions import NewConnectionError

from app.services.airtable_sync import airtable_reader, airtable_writer, normalize
from app.services.airtable_sync.airtable_writer import (
    AIRTABLE_RECORD_NOT_FOUND,
    AIRTABLE_UNREACHABLE,
    DELETE_NOT_ALLOWED,
    FIELD_NOT_WRITABLE,
    INVALID_VALUE,
    SIMULATED,
    WRITEBACK_NOT_CONFIGURED,
    WRITTEN,
    WriteResult,
    check_record_id,
)
from app.services.airtable_sync.middleware_source import (
    RATE_LIMIT_WAIT,
    REQUEST_TIMEOUT,
    RETRIES,
    RETRY_STATUSES,
    SERVER_ERROR_BACKOFF,
)
from app.services.airtable_sync.settings_service import AirtableSyncError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------
# Error codes (the ones airtable_writer doesn't have)
# ---------------------------------------------------------

AIRTABLE_CHANGED = "airtable_changed"
AIRTABLE_BUSY = "airtable_busy"
RECORD_OUTSIDE_VIEW = "record_outside_view"
OPERATION_NOT_ALLOWED = "operation_not_allowed"
OUTCOME_UNKNOWN = "outcome_unknown"
WRITE_UNCONFIRMED = "write_unconfirmed"
MIDDLEWARE_REFUSED = "middleware_refused"
MIDDLEWARE_KEY_REFUSED = "middleware_key_refused"
MIDDLEWARE_FAILED = "middleware_failed"
PROGRAM_CREATE_OFF = "program_create_off"
RECORD_ID_MISMATCH = "record_id_mismatch"
# The backstop of `_send`: a programming error, never a user's doing.
MIDDLEWARE_WRITES_OFF = "middleware_writes_off"

# A GENERAL failure stops every write of a click, run or bulk job; any other
# code is a failure of that one item. `middleware_refused` (a 403 the Hub
# does not recognise on a write) is deliberately NOT general. A superset of
# the direct writer's list.
GENERAL_FAILURE_CODES: frozenset[str] = frozenset(
    {
        *airtable_writer.GENERAL_FAILURE_CODES,
        AIRTABLE_BUSY,
        MIDDLEWARE_KEY_REFUSED,
        MIDDLEWARE_FAILED,
        AIRTABLE_UNREACHABLE,
        WRITEBACK_NOT_CONFIGURED,
        MIDDLEWARE_WRITES_OFF,
    }
)

# `details["cause"]` of outcome_unknown and write_unconfirmed.
CAUSE_TIMEOUT = "timeout"
CAUSE_CONNECTION = "connection"
CAUSE_STATUS = "status"
CAUSE_BODY = "body"
# The causes that say the middleware itself is down (not one odd answer).
_JOB_STOPPING_CAUSES = frozenset({CAUSE_TIMEOUT, CAUSE_CONNECTION, CAUSE_STATUS})


def is_general_middleware_failure(error: BaseException) -> bool:
    """True for a failure that is not about one item. (Named apart from
    `airtable_writer.is_general_failure`, whose list is shorter.)"""
    return isinstance(error, AirtableSyncError) and error.code in GENERAL_FAILURE_CODES


def stops_job(error: BaseException) -> bool:
    """Whether a bulk job must stop sending after this error: a general
    failure, or a write whose outcome is unknown because the middleware did
    not answer properly (a timeout, a broken connection, an odd status). An
    unreadable BODY is about that one batch, and so is every other code."""
    if is_general_middleware_failure(error):
        return True
    return (
        isinstance(error, AirtableSyncError)
        and error.code in (OUTCOME_UNKNOWN, WRITE_UNCONFIRMED)
        and error.details.get("cause") in _JOB_STOPPING_CAUSES
    )


# ---------------------------------------------------------
# The contract, as constants (there is no schema call)
# ---------------------------------------------------------

TEXT = "text"
SELECT = "select"
RECORD_IDS = "record_ids"

# The middleware's field KEYS (MW41): every one comes from airtable_reader,
# where each key is defined once (MIDDLEWARE_FIELDS by logical name, plus
# the two keys that have none). Messages show `middleware_field_label(key)`.
RECORD_ID_FIELD = airtable_reader.MIDDLEWARE_RECORD_ID_KEY
ORIGIN_FIELD = airtable_reader.MIDDLEWARE_ORIGIN_KEY
MAX_BATCH = 10  # the middleware takes 1 to 10 records per request

# MW40 (phase C-3): creating programs is on. A program created with origin
# "Hub" is always in the middleware's scope (MW35), so it can be read back
# and changed. This constant is the one off switch: False refuses every
# program create (click and run) before any call. A code constant, not a
# setting.
PROGRAM_CREATE_ENABLED = True


@dataclass(frozen=True)
class EntitySpec:
    """What the Hub may send to one table: field key -> kind, per operation."""

    create: Mapping[str, str]
    update: Mapping[str, str]
    deletable: bool = False
    # Fields a create needs non-blank (a record-id field: exactly one id).
    create_required: tuple[str, ...] = ()
    # Fields a delete's stale check must cover (the whole row the Hub knows).
    delete_expected: tuple[str, ...] = ()

    def kind(self, field_name: str) -> str:
        """For the stale check; a field the Hub never writes compares as text."""
        return self.update.get(field_name) or self.create.get(field_name) or TEXT


def _key(entity: str, logical: str) -> str:
    """The middleware's key for one of the sync's logical names."""
    return airtable_reader.MIDDLEWARE_FIELDS[entity][logical]


def _without_origin(fields: Mapping[str, str]) -> dict[str, str]:
    """A scope table's UPDATE fields: Origin is set once, by the create."""
    return {name: kind for name, kind in fields.items() if name != ORIGIN_FIELD}


_SCOPE_CLUSTER = {_key("clusters", "name"): TEXT, ORIGIN_FIELD: SELECT}
_SCOPE_PROGRAM = {
    _key("programs", "name"): TEXT,
    _key("programs", "cluster_record_ids"): RECORD_IDS,
    ORIGIN_FIELD: SELECT,
}
_ROLE_FIELDS = tuple(_key("program_roles", n) for n in ("employee_record_id", "program_record_id", "designation"))
# Program Roles' Designation: the one field the sink shapes by `designation_cell`.
DESIGNATION_FIELD = _key("program_roles", "designation")

ENTITIES: Mapping[str, EntitySpec] = MappingProxyType(
    {
        # DELETE exists in the middleware for clusters and programs; the Hub
        # never calls it (MW4).
        "clusters": EntitySpec(
            create=MappingProxyType(dict(_SCOPE_CLUSTER)),
            update=MappingProxyType(_without_origin(_SCOPE_CLUSTER)),
            create_required=(_key("clusters", "name"),),
        ),
        "programs": EntitySpec(
            create=MappingProxyType(dict(_SCOPE_PROGRAM)),
            update=MappingProxyType(_without_origin(_SCOPE_PROGRAM)),
            create_required=(_key("programs", "name"),),
        ),
        # MW3: First Name and Last Name. NEVER the Name key (a formula).
        "users": EntitySpec(
            create=MappingProxyType(
                {_key("users", n): TEXT for n in ("first_name", "last_name", "work_email", "alias_email")}
            ),
            update=MappingProxyType({}),
            create_required=tuple(_key("users", n) for n in ("work_email", "first_name", "last_name")),
        ),
        "program_roles": EntitySpec(
            create=MappingProxyType(dict(zip(_ROLE_FIELDS, (RECORD_IDS, RECORD_IDS, SELECT)))),
            update=MappingProxyType({DESIGNATION_FIELD: SELECT}),  # MW15
            deletable=True,
            create_required=_ROLE_FIELDS,
            delete_expected=_ROLE_FIELDS,
        ),
    }
)

# entity -> the write switch of its table (clusters and programs share one).
ENTITY_SWITCHES: Mapping[str, str] = MappingProxyType(
    {
        "clusters": airtable_writer.SWITCH_SCOPES,
        "programs": airtable_writer.SWITCH_SCOPES,
        "users": airtable_writer.SWITCH_USERS,
        "program_roles": airtable_writer.SWITCH_PROGRAM_ROLES,
    }
)

# The sink's own plain table names for its messages.
_LABELS: Mapping[str, str] = MappingProxyType(
    {"clusters": "Clusters", "programs": "Programs", "users": "Users", "program_roles": "Program Roles"}
)
# Always used with `fullmatch` (`$` would let a trailing newline through).
_RECORD_ID = re.compile(r"rec[A-Za-z0-9]{14}")
_AIRTABLE_MESSAGE_MAX = 200
# A piece of the key this long in a middleware's text drops the whole text.
_KEY_PIECE = 8
# Printable ASCII without the space: what a header value can safely carry.
_KEY_CHARS = re.compile(r"[\x21-\x7e]+")


def _is_record_id(value: Any) -> bool:
    return isinstance(value, str) and _RECORD_ID.fullmatch(value) is not None


# ---------------------------------------------------------
# Profiles: how long a call may take, and what is retried
# ---------------------------------------------------------


@dataclass(frozen=True)
class Profile:
    name: str
    timeout: tuple[int, int]  # (connect, read) seconds
    rate_limit_retries: int  # how often a 429 is waited out
    rate_limit_wait: int
    backoff: tuple[int, ...]  # the wait before each retry (of a 502 / 503 / 504, and see below)
    # Whether a connection error or a connect timeout is retried too (on the
    # same `backoff`). Off: only a 502 / 503 / 504 answer is.
    retry_connection_errors: bool


PROFILE_RUN = "run"
PROFILE_CLICK = "click"
PROFILES: Mapping[str, Profile] = MappingProxyType(
    {
        # A run or the bulk job (a background thread): Part A's waits.
        PROFILE_RUN: Profile(PROFILE_RUN, REQUEST_TIMEOUT, RETRIES, RATE_LIMIT_WAIT, SERVER_ERROR_BACKOFF, True),
        # Inside an HTTP request: short, a 429 answers at once, and only a
        # 502 / 503 / 504 answer is retried, once, after 2 s.
        PROFILE_CLICK: Profile(PROFILE_CLICK, (5, 20), 0, 0, (2,), False),
    }
)


# ---------------------------------------------------------
# Config
# ---------------------------------------------------------

_NOT_CONFIGURED = "Writing to Airtable through the middleware is not configured."


@dataclass(frozen=True)
class SinkConfig:
    """Everything the sink reads from settings, taken once. `live` says, per
    entity, whether its writes are really sent: the environment's switch AND
    the table's (`airtable_writer.simulated_reason`).

    Checked however it is built: the URL by the reader's rule, the key as a
    safe header value. Neither value is ever put in a message."""

    url: str
    api_key: str = field(repr=False)
    writes_on: bool = False
    live: Mapping[str, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        try:
            if not isinstance(self.url, str):
                raise airtable_reader.AirtableSyncConfigError(
                    "AIRTABLE_MIDDLEWARE_URL must start with https:// (http:// is allowed only for localhost)."
                )
            url = airtable_reader._middleware_url(self.url)
        except airtable_reader.AirtableSyncConfigError as exc:
            # The message names the setting and the rule, never the URL.
            raise AirtableSyncError(
                WRITEBACK_NOT_CONFIGURED, f"{_NOT_CONFIGURED} {exc}", missing=["AIRTABLE_MIDDLEWARE_URL"]
            ) from None
        if not isinstance(self.api_key, str) or _KEY_CHARS.fullmatch(self.api_key) is None:
            raise AirtableSyncError(
                WRITEBACK_NOT_CONFIGURED,
                f"{_NOT_CONFIGURED} AIRTABLE_MIDDLEWARE_API_KEY must not be empty and may hold only printable "
                "ASCII characters: no spaces, line breaks or control characters.",
                missing=["AIRTABLE_MIDDLEWARE_API_KEY"],
            )
        object.__setattr__(self, "url", url)
        object.__setattr__(self, "writes_on", self.writes_on is True)
        live = self.live if isinstance(self.live, Mapping) else {}
        object.__setattr__(self, "live", MappingProxyType({k: v is True for k, v in live.items()}))

    def is_live(self, entity: str) -> bool:
        return self.writes_on and bool(self.live.get(entity))


def build_sink_config(settings: Any) -> SinkConfig:
    """Raises writeback_not_configured naming the missing setting(s) (never
    their values), or saying what is wrong with the URL or the key.

    Writes are on only when the environment's switch is on AND the sync reads
    through the middleware: with the direct source (or one that can't be
    read) the sink only simulates."""
    names = ("AIRTABLE_MIDDLEWARE_URL", "AIRTABLE_MIDDLEWARE_API_KEY")
    missing = [n for n in names if airtable_reader._setting(settings, n) is None]
    if missing:
        raise AirtableSyncError(
            WRITEBACK_NOT_CONFIGURED,
            f"{_NOT_CONFIGURED} Missing setting(s): {', '.join(missing)}.",
            missing=missing,
        )
    try:
        from_middleware = airtable_reader.sync_source(settings) == airtable_reader.SOURCE_MIDDLEWARE
    except airtable_reader.AirtableSyncConfigError:
        from_middleware = False
    writes_on = from_middleware and airtable_writer.middleware_writes_on(settings)
    return SinkConfig(
        url=airtable_reader._setting(settings, names[0]) or "",
        api_key=airtable_reader._setting(settings, names[1]) or "",
        writes_on=writes_on,
        live={
            entity: writes_on and airtable_writer.is_live(settings, switch)
            for entity, switch in ENTITY_SWITCHES.items()
        },
    )


# ---------------------------------------------------------
# Value shapes (MW17)
# ---------------------------------------------------------


def _label(key: str) -> str:
    """A field's readable label, for messages (never a raw key)."""
    return airtable_reader.middleware_field_label(key)


def _invalid(field_name: str, why: str) -> AirtableSyncError:
    """`field_name` is the key: the message shows its label, `details`
    keep the key."""
    return AirtableSyncError(
        INVALID_VALUE, f"The value for the Airtable field {_label(field_name)!r} {why}.", field=field_name
    )


def shape_cell(kind: str, value: Any, field_name: str = "") -> Any:
    """The cell to send for a value, by kind. Empty is `[]` for record ids,
    `""` for text and None (JSON null) for a select: never a word."""
    if kind == RECORD_IDS:
        if value is None:
            return []
        if isinstance(value, str):
            value = [value] if value.strip() else []
        if not isinstance(value, (list, tuple)):
            raise _invalid(field_name, "must be a record id or a list of record ids")
        return list(dict.fromkeys(check_record_id(v) for v in value))
    if kind in (TEXT, SELECT):
        if value is None:
            text = ""
        elif isinstance(value, str):
            text = value.strip()
        else:
            raise _invalid(field_name, "must be text")
        if kind == TEXT:
            return text
        return text or None
    raise ValueError(f"unknown kind {kind!r}")


def designation_cell(name: Any) -> Any:
    """THE cell of Program Roles' Designation: the option's NAME (trimmed;
    empty = null). To send a choice id instead one day, change only this."""
    return shape_cell(SELECT, name, DESIGNATION_FIELD)


def _cell(entity: str, field_name: str, kind: str, value: Any) -> Any:
    if entity == "program_roles" and field_name == DESIGNATION_FIELD:
        return designation_cell(value)
    return shape_cell(kind, value, field_name)


def _is_shaped(kind: str, cell: Any) -> bool:
    """Whether a cell already has the shape `shape_cell` gives its kind."""
    if kind == RECORD_IDS:
        return isinstance(cell, list) and all(_is_record_id(v) for v in cell)
    if kind == TEXT:
        return isinstance(cell, str)
    return cell is None or (isinstance(cell, str) and bool(cell.strip()))


def _comparable(kind: str, value: Any) -> Any:
    """A value as the stale check compares it."""
    if kind == RECORD_IDS:
        if value is None:
            return frozenset()
        parts = value if isinstance(value, (list, tuple, set, frozenset)) else str(value).split(",")
        return frozenset(p for p in (str(v).strip() for v in parts if v is not None) if p)
    return normalize.text(value)


# ---------------------------------------------------------
# The sink
# ---------------------------------------------------------

_WRITE_METHODS = frozenset({"POST", "PATCH", "DELETE"})


def _never_connected(exc: requests.exceptions.ConnectionError) -> bool:
    """Whether no connection was opened at all (refused, or the name did not
    resolve): then nothing was sent, so a change or delete can't be in
    Airtable. requests wraps urllib3's MaxRetryError, whose `reason` says
    it. Anything else (a reset, a dropped connection) may have arrived."""
    inner = exc.args[0] if exc.args else None
    return isinstance(getattr(inner, "reason", None), NewConnectionError)


class MiddlewareSink:
    """Every read and write the 2-way sync makes through the middleware, on
    one config. `session` and `sleep` are injectable for the tests (a real
    `requests.Session` with a fake transport adapter, a recording sleep).
    `profile`: "click" inside an HTTP request, "run" for a run or the bulk
    job."""

    def __init__(
        self,
        config: SinkConfig,
        *,
        profile: str = PROFILE_RUN,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if profile not in PROFILES:
            raise ValueError(f"unknown profile {profile!r}")
        self.config = config
        self.profile = PROFILES[profile]
        self._session = session or requests.Session()
        self._sleep = sleep

    # -- reading -------------------------------------------------------

    def read_table(self, entity: str, fields: Iterable[str]) -> list[dict]:
        """Every record of the table, as `{"id", "fields"}`, with only the
        named fields, whatever the middleware answered with (one GET;
        Airtable leaves empty cells out).

        A read that asks for Record ID and gets it for NO row is a failure:
        the key is not served (or is answered under another name), and the
        Record ID safety rule would otherwise pass every row unchecked."""
        names = self._read_fields(entity, fields)
        response = self._send("GET", entity, params=[("fields", n) for n in names], names=names)
        wanted = set(names)
        records = [
            {"id": record["id"], "fields": {k: v for k, v in record["fields"].items() if k in wanted}}
            for record in self._records(response, entity, "reading")
        ]
        if (
            RECORD_ID_FIELD in wanted
            and records
            and all(normalize.text(r["fields"].get(RECORD_ID_FIELD)) is None for r in records)
        ):
            raise AirtableSyncError(
                MIDDLEWARE_FAILED,
                f"The middleware did not answer the {_label(RECORD_ID_FIELD)} of any row in the Airtable "
                f"{_LABELS[entity]} table.",
                target=entity, fields=[RECORD_ID_FIELD],
            )
        return records

    def find(self, entity: str, fields: Iterable[str], match: Callable[[dict], bool]) -> list[dict]:
        """The records `match(record)` accepts: none, one or several (the
        caller decides what each means). One GET."""
        return [record for record in self.read_table(entity, fields) if match(record)]

    def read_records(self, entity: str, record_ids: Iterable[str], fields: Iterable[str]) -> dict[str, dict | None]:
        """The named records by row id (None for one not in the table), from
        ONE GET of the table. No ids: no GET."""
        self._spec(entity)
        ids = list(dict.fromkeys(check_record_id(i) for i in record_ids))
        names = self._read_fields(entity, fields)
        if not ids:
            return {}
        by_id = {record["id"]: record for record in self.read_table(entity, names)}
        return {rid: by_id.get(rid) for rid in ids}

    # -- writing -------------------------------------------------------

    def create(self, entity: str, values: Mapping[str, Any]) -> WriteResult:
        """Create one row. `values`: by field key. The row's new id
        is `row_id` (None when simulated). The duplicate check is the
        caller's (`find`)."""
        return self.create_many(entity, [values])[0]

    def create_many(self, entity: str, rows: list[Mapping[str, Any]]) -> list[WriteResult]:
        """Create 1 to 10 rows in ONE request; a result per row, in order.
        Every row is validated before anything is sent. The duplicate check
        is the caller's (`find`)."""
        spec = self._spec(entity)
        self._refuse_program_create(entity)
        if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_BATCH:
            raise ValueError(f"a create takes a list of 1 to {MAX_BATCH} rows")
        shaped = [self._create_cells(entity, spec, values) for values in rows]
        if not self.config.is_live(entity):
            return [WriteResult("create", entity, None, None, MappingProxyType(cells), SIMULATED) for cells in shaped]
        ids = self._post_records(entity, shaped)
        return [
            WriteResult("create", entity, row_id, None, MappingProxyType(cells), WRITTEN)
            for row_id, cells in zip(ids, shaped)
        ]

    def update(
        self, entity: str, record_id: str, values: Mapping[str, Any], *, expected: Mapping[str, Any]
    ) -> WriteResult:
        """Change the named cells of one row, after checking that the fields
        in `expected` still hold what the Hub last saw. `expected` must name
        every field that is written."""
        spec = self._spec(entity)
        label = _LABELS[entity]
        if not spec.update:
            raise AirtableSyncError(
                OPERATION_NOT_ALLOWED,
                f"The middleware does not allow this change on the Airtable {label} table.",
                target=entity,
            )
        rid = check_record_id(record_id)
        if not values:
            raise ValueError("update needs at least one value")
        cells = self._cells(entity, spec.update, values)
        self._check_expected(entity, expected)
        unchecked = [name for name in cells if name not in expected]
        if unchecked:
            raise ValueError(f"expected must name every field that is written (missing {unchecked!r})")
        before = self._fresh(entity, spec, rid, expected)
        if not self.config.is_live(entity):
            return WriteResult("update", entity, rid, before, MappingProxyType(cells), SIMULATED)
        response = self._send(
            "PATCH", entity, body={"records": [{"id": rid, "fields": cells}]}, names=list(cells), record_id=rid
        )
        records = self._answered_records(response)
        if records is None or not any(isinstance(r, dict) and r.get("id") == rid for r in records):
            # A 200, but not one that says this row was saved.
            self._log_body("PATCH", entity, response.status_code)
            raise self._unconfirmed(entity, CAUSE_BODY, row_id=rid)
        return WriteResult("update", entity, rid, before, MappingProxyType(cells), WRITTEN)

    def delete(self, entity: str, record_id: str, *, expected: Mapping[str, Any]) -> WriteResult:
        """Delete one row (Program Roles only), after the same check.
        `expected` must hold the whole row: the employee, the program and the
        designation."""
        spec = self._spec(entity)
        if not spec.deletable:
            raise self._delete_not_allowed(entity)
        rid = check_record_id(record_id)
        self._check_expected(entity, expected)
        uncovered = [name for name in spec.delete_expected if name not in expected]
        if uncovered:
            raise ValueError(f"expected must hold the whole row before a delete (missing {uncovered!r})")
        before = self._fresh(entity, spec, rid, expected)
        if not self.config.is_live(entity):
            return WriteResult("delete", entity, rid, before, MappingProxyType({}), SIMULATED)
        response = self._send("DELETE", entity, params=[("ids", rid)], record_id=rid)
        if response.status_code != 404:  # a 404 here: an earlier attempt deleted it (see `_send`)
            answer = self._deleted(response, rid)
            if answer is False:
                self._log_body("DELETE", entity, response.status_code)
                raise AirtableSyncError(
                    MIDDLEWARE_FAILED,
                    f"The middleware answered that the row in the Airtable {_LABELS[entity]} table was not deleted.",
                    target=entity, row_id=rid,
                )
            if answer is None:
                self._log_body("DELETE", entity, response.status_code)
                raise self._unconfirmed(entity, CAUSE_BODY, row_id=rid)
        return WriteResult("delete", entity, rid, before, MappingProxyType({}), WRITTEN)

    # -- validation (no HTTP) ------------------------------------------

    @staticmethod
    def _spec(entity: str) -> EntitySpec:
        if not isinstance(entity, str) or entity not in ENTITIES:
            raise ValueError(f"unknown entity {entity!r}")
        return ENTITIES[entity]

    @staticmethod
    def _refuse_program_create(entity: str) -> None:
        if entity == "programs" and not PROGRAM_CREATE_ENABLED:
            raise AirtableSyncError(
                PROGRAM_CREATE_OFF, "Creating programs in Airtable is switched off on this server.", target=entity
            )

    @staticmethod
    def _read_fields(entity: str, fields: Iterable[str]) -> list[str]:
        if not isinstance(entity, str) or entity not in ENTITIES:
            raise ValueError(f"unknown entity {entity!r}")
        if isinstance(fields, str):
            raise ValueError("fields must be a list of field keys")
        names = list(dict.fromkeys(fields))
        if not names:
            # No `?fields=` would return every field (Users holds personal data).
            raise ValueError("a read must name its fields")
        unknown = [n for n in names if n not in airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS[entity]]
        if unknown:
            raise ValueError(f"{entity} has no field(s) {unknown!r} in the middleware's list")
        return names

    @staticmethod
    def _cells(entity: str, allowed: Mapping[str, str], values: Mapping[str, Any]) -> dict[str, Any]:
        """`values` shaped for sending; field_not_writable for a field the
        operation does not take."""
        if not isinstance(values, Mapping):
            raise ValueError("values must map field keys to values")
        label = _LABELS[entity]
        refused = [name for name in values if name not in allowed]
        if refused:
            names = ", ".join(repr(_label(n)) for n in refused)
            raise AirtableSyncError(
                FIELD_NOT_WRITABLE,
                f"The middleware does not let the Hub write {names} in the Airtable {label} table.",
                target=entity, fields=refused,
            )
        return {name: _cell(entity, name, allowed[name], value) for name, value in values.items()}

    def _create_cells(self, entity: str, spec: EntitySpec, values: Mapping[str, Any]) -> dict[str, Any]:
        cells = self._cells(entity, spec.create, values)
        for name in spec.create_required:
            cell = cells.get(name)
            if spec.create[name] == RECORD_IDS:
                if not isinstance(cell, list) or len(cell) != 1:
                    raise _invalid(name, "must be exactly one record id")
            elif not cell:
                raise _invalid(name, "must not be blank")
        return cells

    @staticmethod
    def _check_expected(entity: str, expected: Mapping[str, Any]) -> None:
        """No write may skip the stale check."""
        if not isinstance(expected, Mapping) or not expected:
            raise ValueError("expected must name at least one field and the value the Hub last saw")
        unknown = [n for n in expected if n not in airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS[entity]]
        if unknown:
            raise ValueError(f"{entity} has no field(s) {unknown!r} in the middleware's list")

    @staticmethod
    def _check_request(method: str, entity: str, spec: EntitySpec, params: Any, body: Any) -> None:
        """The backstop of `_send`: only the documented query and body
        shapes leave, whoever built them. A ValueError is a programming
        error (the public operations never produce one)."""
        if params is None:
            params = []
        if not isinstance(params, list) or any(not (isinstance(p, tuple) and len(p) == 2) for p in params):
            raise ValueError("params must be a list of (name, value) pairs")
        if method in ("GET", "DELETE"):
            if body is not None:
                raise ValueError(f"a {method} carries no body")
            if method == "GET":
                documented = airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS[entity]
                if not params or any(k != "fields" or not isinstance(v, str) or v not in documented for k, v in params):
                    raise ValueError("a GET takes only `fields`, each a field of the middleware's list, at least one")
                return
            if not 1 <= len(params) <= MAX_BATCH or any(k != "ids" or not _is_record_id(v) for k, v in params):
                raise ValueError(f"a DELETE takes only `ids`: 1 to {MAX_BATCH} record ids")
            return
        if params:
            raise ValueError(f"a {method} takes no query")
        allowed = spec.create if method == "POST" else spec.update
        record_keys = {"fields"} if method == "POST" else {"id", "fields"}
        if not isinstance(body, dict) or set(body) != {"records"}:
            raise ValueError("the body must be exactly {'records': [...]}")
        records = body["records"]
        if not isinstance(records, list) or not 1 <= len(records) <= MAX_BATCH:
            raise ValueError(f"a {method} takes 1 to {MAX_BATCH} records per request")
        for record in records:
            if not isinstance(record, dict) or set(record) != record_keys:
                raise ValueError(f"a {method} record must hold exactly {sorted(record_keys)!r}")
            if method == "PATCH" and not _is_record_id(record["id"]):
                raise ValueError("a PATCH record needs an Airtable record id")
            cells = record["fields"]
            if not isinstance(cells, dict) or not cells:
                raise ValueError(f"a {method} record needs at least one field")
            for name, cell in cells.items():
                if name not in allowed:
                    raise ValueError(f"{entity} does not take the field {name!r} on a {method}")
                if not _is_shaped(allowed[name], cell):
                    raise ValueError(f"the cell for {name!r} is not in the shape the middleware takes")

    # -- read before write ---------------------------------------------

    def _fresh(self, entity: str, spec: EntitySpec, rid: str, expected: Mapping[str, Any]) -> Mapping[str, Any]:
        """The record's fields as they are NOW (one GET of the expected
        fields, plus Record ID), or the reason nothing may be written."""
        names = list(expected)
        if RECORD_ID_FIELD not in names:
            # ALWAYS asked for: a key missing from the middleware's list makes
            # the read raise, never the check go quiet.
            names.append(RECORD_ID_FIELD)
        record = next((r for r in self.read_table(entity, names) if r["id"] == rid), None)
        if record is None:
            raise self._not_found(entity)
        fields = record["fields"]
        own_id = normalize.text(fields.get(RECORD_ID_FIELD))
        if own_id is not None and own_id != rid:
            raise AirtableSyncError(
                RECORD_ID_MISMATCH,
                "This row's Record ID does not match its Airtable id. Nothing was written.",
                target=entity, row_id=rid,
            )
        changed = [
            name for name, value in expected.items()
            if _comparable(spec.kind(name), fields.get(name)) != _comparable(spec.kind(name), value)
        ]
        if changed:
            raise AirtableSyncError(
                AIRTABLE_CHANGED,
                "Airtable changed since the last run. Run the sync, then try again.",
                target=entity, row_id=rid, fields=changed,
            )
        return MappingProxyType(dict(fields))

    # -- HTTP ----------------------------------------------------------

    def _post_records(self, entity: str, rows: list[dict[str, Any]]) -> list[str]:
        """POST 1 to 10 rows (already shaped) in one request; their new ids,
        in order. Safe on its own: `_send` checks the table is live and
        every row's fields and shapes again. Anything but a clear answer is
        outcome_unknown: the count must be the rows sent, each id a record
        id, and a field the answer repeats must be the one sent at that
        position (else the Hub can't tell which row is which)."""
        spec = self._spec(entity)
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BATCH:
            raise ValueError(f"a create takes 1 to {MAX_BATCH} records per request")
        self._refuse_program_create(entity)
        names = list(dict.fromkeys(name for row in rows if isinstance(row, dict) for name in row))
        response = self._send("POST", entity, body={"records": [{"fields": row} for row in rows]}, names=names)
        answered = self._answered_records(response)
        ids: list[str] = []
        clear = answered is not None and len(answered) == len(rows)
        if clear:
            for row, record in zip(rows, answered):
                rid = record.get("id") if isinstance(record, dict) else None
                # One row can't be mixed up with another, so only its record
                # ids are compared: Airtable may tidy a text it repeats.
                if (
                    not _is_record_id(rid)
                    or rid in ids
                    or not self._echoes(
                        spec, row, record.get("fields"), ids_only=len(rows) == 1,
                        known=airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS[entity],
                    )
                ):
                    clear = False
                    break
                ids.append(rid)
        if not clear:
            self._log_body("POST", entity, response.status_code)
            raise self._outcome_unknown(entity, CAUSE_BODY)
        return ids

    @staticmethod
    def _echoes(
        spec: EntitySpec,
        row: Mapping[str, Any],
        answered: Any,
        *,
        ids_only: bool = False,
        known: Iterable[str] | None = None,
    ) -> bool:
        """Whether every field the answer repeats holds what was sent
        (`ids_only`: only the record-id fields are compared). With `known`
        (the table's keys): an answer that repeats NO field that was sent and
        names one outside the list speaks other names than the Hub's, so
        nothing could be compared: not an echo."""
        if not isinstance(answered, dict):
            return True  # nothing to compare
        if known is not None and not any(name in answered for name in row) and any(k not in known for k in answered):
            return False
        for name, sent in row.items():
            if name not in answered:
                continue  # Airtable leaves an empty cell out
            kind = spec.create.get(name, TEXT)
            if ids_only and kind != RECORD_IDS:
                continue
            try:
                if _comparable(kind, answered[name]) != _comparable(kind, sent):
                    return False
            except Exception:
                return False
        return True

    def _send(
        self,
        method: str,
        entity: str,
        *,
        params: list[tuple[str, str]] | None = None,
        body: dict | None = None,
        names: Iterable[str] = (),
        record_id: str | None = None,
    ) -> requests.Response:
        """THE one place a request leaves from, and it trusts no caller.
        Before anything is sent: a POST, PATCH or DELETE needs its table
        live; a DELETE a deletable table, a PATCH an updatable one, a POST to
        programs the program-create constant; the query and the body must be
        in the documented shapes (`_check_request`). Returns the success
        response (200; 201 or 200 for a POST; also the 404 a DELETE's retry
        got after an attempt that may have reached the server, which means
        it is deleted) or raises an AirtableSyncError."""
        if method != "GET" and method not in _WRITE_METHODS:
            raise ValueError(f"unknown method {method!r}")
        spec = self._spec(entity)
        if method != "GET":
            if not self.config.is_live(entity):
                where = (
                    f"Writing to the Airtable {_LABELS[entity]} table through the middleware"
                    if self.config.writes_on
                    else "Writing to Airtable through the middleware"
                )
                raise AirtableSyncError(
                    MIDDLEWARE_WRITES_OFF, f"{where} is switched off on this server.", target=entity
                )
            if method == "DELETE" and not spec.deletable:
                raise self._delete_not_allowed(entity)
            if method == "PATCH" and not spec.update:
                raise AirtableSyncError(
                    OPERATION_NOT_ALLOWED,
                    f"The middleware does not allow this change on the Airtable {_LABELS[entity]} table.",
                    target=entity,
                )
            if method == "POST":
                self._refuse_program_create(entity)
        self._check_request(method, entity, spec, params, body)

        path = airtable_reader.MIDDLEWARE_PATHS[entity]
        doing = "reading" if method == "GET" else "writing"
        names = list(names)
        profile = self.profile
        changes = method in ("PATCH", "DELETE")
        rate_limited = 0
        failures = 0
        # Why the last attempt that may have reached the server was not
        # answered clearly, if there was one (so a DELETE's 404 can mean
        # "deleted by that attempt"). A connect timeout and a 429 never do.
        lost: dict[str, Any] | None = None

        def failed(error: AirtableSyncError) -> AirtableSyncError:
            """The end of a request that got no clear refusal: after a lost
            attempt, a change or delete may be in Airtable."""
            if changes and lost is not None:
                error.may_be_applied = {"target": entity, "row_id": record_id, **lost}
            return error

        while True:
            try:
                response = self._session.request(
                    method,
                    self.config.url + path,
                    params=params,
                    json=body,
                    headers={"X-API-Key": self.config.api_key, "Accept": "application/json"},
                    timeout=profile.timeout,
                    allow_redirects=False,
                )
            except requests.exceptions.ConnectTimeout as exc:
                # Never left: safe to repeat, a POST included.
                self._log(method, path, type(exc).__name__)
                if profile.retry_connection_errors and failures < len(profile.backoff):
                    self._sleep(profile.backoff[failures])
                    failures += 1
                    continue
                raise failed(self._unreachable(entity, doing)) from None
            except requests.exceptions.ConnectionError as exc:
                self._log(method, path, type(exc).__name__)
                if method == "POST":
                    raise self._outcome_unknown(entity, CAUSE_CONNECTION) from None  # it may have been sent
                if not _never_connected(exc):
                    lost = {"cause": CAUSE_CONNECTION}
                if profile.retry_connection_errors and failures < len(profile.backoff):
                    self._sleep(profile.backoff[failures])
                    failures += 1
                    continue
                raise failed(self._unreachable(entity, doing)) from None
            except requests.RequestException as exc:
                # A read timeout among them: never retried. A write may have
                # been applied.
                self._log(method, path, type(exc).__name__)
                cause = CAUSE_TIMEOUT if isinstance(exc, requests.exceptions.Timeout) else CAUSE_CONNECTION
                if method == "POST":
                    raise self._outcome_unknown(entity, cause) from None
                if changes:
                    raise self._unconfirmed(entity, cause, row_id=record_id) from None
                raise self._unreachable(entity, doing) from None

            status = response.status_code
            if status == 200 or (method == "POST" and status == 201):
                return response
            self._log(method, path, f"HTTP {status}")
            if status == 429:
                # Not processed: safe to repeat, a POST included.
                if rate_limited < profile.rate_limit_retries:
                    rate_limited += 1
                    self._sleep(profile.rate_limit_wait)
                    continue
                raise failed(
                    AirtableSyncError(
                        AIRTABLE_BUSY, "Airtable is busy. Try again in a minute.", target=entity, status=status
                    )
                )
            if method == "POST" and (status >= 500 or 200 <= status < 300):
                # The row may exist: never repeated.
                raise self._outcome_unknown(entity, CAUSE_STATUS, status=status)
            if changes and 200 <= status < 300:
                # Not the documented 200: it may be saved, the Hub can't tell.
                raise self._unconfirmed(entity, CAUSE_STATUS, row_id=record_id, status=status)
            if status >= 500:
                lost = {"cause": CAUSE_STATUS, "status": status}
                if status in RETRY_STATUSES and failures < len(profile.backoff):
                    self._sleep(profile.backoff[failures])
                    failures += 1
                    continue
                raise failed(self._failed(entity, doing, status))
            if status == 404 and changes:
                if method == "DELETE" and lost is not None:
                    return response  # an earlier attempt, whose answer was lost, deleted it
                # The path exists (the read just before answered): the record went away.
                raise self._not_found(entity)
            raise self._status_error(response, method, entity, doing, names)

    def _status_error(
        self, response: requests.Response, method: str, entity: str, doing: str, names: list[str]
    ) -> AirtableSyncError:
        status = response.status_code
        label = _LABELS[entity]
        if status == 401:
            return AirtableSyncError(
                MIDDLEWARE_KEY_REFUSED, "The middleware refused the Hub's API key.", target=entity, status=status
            )
        if status == 403:
            detail = self._detail(response)
            if detail.get("error") == "FIELDS_NOT_ALLOWED":
                named = detail.get("fields")
                refused = [n for n in names if n in named] if isinstance(named, list) else []
                listed = ", ".join(repr(_label(n)) for n in refused)
                if method == "GET":
                    # The Hub's own constant is wrong: not about one item.
                    return AirtableSyncError(
                        MIDDLEWARE_FAILED,
                        f"The middleware does not let the Hub read {listed or 'a field it asked for'} in the "
                        f"Airtable {label} table.",
                        target=entity, status=status, fields=refused,
                    )
                return AirtableSyncError(
                    FIELD_NOT_WRITABLE,
                    f"The middleware does not let the Hub write {listed or 'a field it sent'} in the Airtable "
                    f"{label} table.",
                    target=entity, status=status, fields=refused,
                )
            if method == "GET":
                # A table read is not about one item.
                return self._failed(entity, doing, status)
            outside = detail.get("records")
            if entity == "programs" and method in ("PATCH", "DELETE") and isinstance(outside, list) and outside:
                return AirtableSyncError(
                    RECORD_OUTSIDE_VIEW,
                    "This program is not in the Airtable view the Hub syncs, so the Hub can't change it.",
                    target=entity, status=status,
                )
            return AirtableSyncError(
                MIDDLEWARE_REFUSED,
                f"The middleware refused this change on the Airtable {label} table.",
                target=entity, status=status,
            )
        if status == 405:
            return AirtableSyncError(
                OPERATION_NOT_ALLOWED,
                f"The middleware does not allow this change on the Airtable {label} table.",
                target=entity, status=status,
            )
        if status == 422:
            details: dict[str, Any] = {"target": entity, "status": status}
            message = self._body_message(response)
            if message:
                details["airtable_message"] = message
            return AirtableSyncError(INVALID_VALUE, f"Airtable rejected a value for the {label} table.", **details)
        return self._failed(entity, doing, status)

    @staticmethod
    def _detail(response: requests.Response) -> dict:
        """`detail` of an error body when it is an object, else {}. Only its
        `error`, `fields` (filtered to the Hub's own names) and the presence
        of `records` are ever used."""
        try:
            body = response.json()
        except ValueError:
            return {}
        detail = body.get("detail") if isinstance(body, dict) else None
        return detail if isinstance(detail, dict) else {}

    def _body_message(self, response: requests.Response) -> str | None:
        """A 422's text, when the body carries one as a string: the key
        scrubbed (in any case), truncated; None when a piece of the key is
        still in it. It goes to `details`, never into a message."""
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, dict):
            return None
        detail = body.get("detail")
        candidates = [detail, body.get("message")]
        if isinstance(detail, dict):
            candidates = [detail.get("message"), detail.get("error"), body.get("message")]
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return self._scrubbed(candidate.strip())
        return None

    def _scrubbed(self, text: str) -> str | None:
        key = self.config.api_key
        text = re.sub(re.escape(key), "***", text, flags=re.IGNORECASE)
        lowered, low_key = text.lower(), key.lower()
        if any(low_key[i:i + _KEY_PIECE] in lowered for i in range(len(low_key) - _KEY_PIECE + 1)):
            return None  # part of the key: nothing of this text is kept
        return text[:_AIRTABLE_MESSAGE_MAX]

    def _records(self, response: requests.Response, entity: str, doing: str) -> list[dict]:
        """`records` of a 200: `{"id", "fields"}` each, or a general failure."""
        records = self._answered_records(response)
        if records is None:
            raise self._malformed(entity, doing)
        out = []
        for rec in records:
            if (
                not isinstance(rec, dict)
                or not isinstance(rec.get("id"), str)
                or not rec["id"]
                or not isinstance(rec.get("fields"), dict)
            ):
                raise self._malformed(entity, doing)
            out.append({"id": rec["id"], "fields": rec["fields"]})
        return out

    @staticmethod
    def _answered_records(response: requests.Response) -> list | None:
        """The `records` list of a JSON object body, or None."""
        try:
            body = response.json()
        except ValueError:
            return None
        records = body.get("records") if isinstance(body, dict) else None
        return records if isinstance(records, list) else None

    @classmethod
    def _deleted(cls, response: requests.Response, rid: str) -> bool | None:
        """What a DELETE's 200 says about the id: True (`deleted: true`),
        False (`deleted` explicitly false), None (it does not say)."""
        records = cls._answered_records(response)
        if records is None:
            return None
        said = [r.get("deleted") for r in records if isinstance(r, dict) and r.get("id") == rid]
        if any(value is True for value in said):
            return True
        if any(value is False for value in said):
            return False
        return None

    # -- errors --------------------------------------------------------

    @staticmethod
    def _failed(entity: str, doing: str, status: int) -> AirtableSyncError:
        return AirtableSyncError(
            MIDDLEWARE_FAILED,
            f"The middleware answered HTTP {status} while {doing} the Airtable {_LABELS[entity]} table.",
            target=entity, status=status,
        )

    @staticmethod
    def _malformed(entity: str, doing: str) -> AirtableSyncError:
        return AirtableSyncError(
            MIDDLEWARE_FAILED,
            f"The middleware's answer while {doing} the Airtable {_LABELS[entity]} table was not what the Hub "
            "expects.",
            target=entity,
        )

    @staticmethod
    def _unreachable(entity: str, doing: str) -> AirtableSyncError:
        return AirtableSyncError(
            AIRTABLE_UNREACHABLE,
            f"Could not reach the middleware while {doing} the Airtable {_LABELS[entity]} table.",
            target=entity,
        )

    @staticmethod
    def _delete_not_allowed(entity: str) -> AirtableSyncError:
        return AirtableSyncError(
            DELETE_NOT_ALLOWED,
            f"The Hub never deletes rows in the Airtable {_LABELS[entity]} table.",
            target=entity,
        )

    @staticmethod
    def _not_found(entity: str) -> AirtableSyncError:
        if entity == "programs":
            # The middleware reads programs through a view: gone from the view is all the Hub can see.
            message = "This program is no longer in the Airtable view the Hub syncs. Run the sync, then try again."
        else:
            message = f"This row is no longer in the Airtable {_LABELS[entity]} table. Run the sync, then try again."
        return AirtableSyncError(AIRTABLE_RECORD_NOT_FOUND, message, target=entity)

    @staticmethod
    def _outcome_unknown(entity: str, cause: str, **details: Any) -> AirtableSyncError:
        return AirtableSyncError(
            OUTCOME_UNKNOWN,
            "The Hub could not confirm that Airtable created the row. Run the sync before trying again.",
            target=entity, cause=cause, **details,
        )

    @staticmethod
    def _unconfirmed(entity: str, cause: str, **details: Any) -> AirtableSyncError:
        return AirtableSyncError(
            WRITE_UNCONFIRMED,
            "The Hub could not confirm that Airtable saved the change. Run the sync before trying again.",
            target=entity, cause=cause, **details,
        )

    @staticmethod
    def _log(method: str, path: str, what: str) -> None:
        """Method, path and the status or the exception's CLASS NAME. Never
        the exception's text: it can repeat a header value, the host or the
        query."""
        logger.warning("Airtable sync: middleware %s %s failed (%s)", method, path, what)

    @staticmethod
    def _log_body(method: str, entity: str, status: int) -> None:
        logger.warning(
            "Airtable sync: middleware %s %s answered HTTP %s with a body the Hub can't read",
            method, airtable_reader.MIDDLEWARE_PATHS[entity], status,
        )


__all__ = [
    "AIRTABLE_BUSY",
    "AIRTABLE_CHANGED",
    "ENTITIES",
    "ENTITY_SWITCHES",
    "EntitySpec",
    "GENERAL_FAILURE_CODES",
    "MIDDLEWARE_FAILED",
    "MIDDLEWARE_KEY_REFUSED",
    "MIDDLEWARE_REFUSED",
    "MIDDLEWARE_WRITES_OFF",
    "MiddlewareSink",
    "OPERATION_NOT_ALLOWED",
    "OUTCOME_UNKNOWN",
    "PROGRAM_CREATE_ENABLED",
    "PROGRAM_CREATE_OFF",
    "Profile",
    "RECORD_ID_MISMATCH",
    "RECORD_OUTSIDE_VIEW",
    "SinkConfig",
    "WRITE_UNCONFIRMED",
    "build_sink_config",
    "designation_cell",
    "is_general_middleware_failure",
    "shape_cell",
    "stops_job",
]
