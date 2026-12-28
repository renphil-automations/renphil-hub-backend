"""Writing to Airtable for the 2-way sync (2-way plan §5.8, §5.9; middleware
plan §5.3 to §5.5, phase C-2).

A THIN layer over the middleware sink (`middleware_sink.MiddlewareSink`, the
only module that sends a POST, PATCH or DELETE). This module makes no HTTP
call and knows neither the middleware's URL nor its key: it turns the sync's
own words (a scope's name, an (employee, program) pair, a logical field name)
into the sink's calls, and keeps the rules that are about WHICH row:

  - A row is found by reading its table through the sink and filtering here:
    by its row id (for clusters, programs and users the stored Record ID IS
    the row id), by its (employee, program) pair, or by its name. An update
    or delete needs exactly one row, a create needs none.
  - Every record id is checked against `^rec[A-Za-z0-9]{14}$` before use. A
    record-id FIELD may come back as text or as a list (the middleware's
    reference leaves it open): both are read (`record_ids`).
  - An update or a delete acts on a row this writer located and read, and
    hands the sink what it read as `expected`, so the sink's own read before
    the write refuses the write when Airtable changed in between. A field
    that was not read can't be written.
  - Field keys come from `airtable_reader.MIDDLEWARE_FIELDS` and the sink's
    constants; a field's kind from `middleware_sink.ENTITIES`. Nothing is
    converted by a live schema, and `typecast` does not exist here.
  - One switch per table (§5.2), plus the environment's switch in middleware
    mode: `simulated_reason` is THE place that decides. With a table not
    live the sink still reads, validates and returns a SIMULATED result.
  - A created row is linked by the id the create returns, but only after one
    read shows that row with a "Record ID" equal to that id
    (`linkable_row_id`): otherwise the Hub does not link it, and a later run
    links it by its name or pair.

Usage:
    writer = two_way.make_writer(get_settings(), profile="click")
    row = writer.locate("clusters", "rec...", ["name"])
    result = writer.update_located(row, {"name": "New"})
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

from app.services.airtable_sync import airtable_reader, normalize
from app.services.airtable_sync.settings_service import AirtableSyncError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------
# Error codes
# ---------------------------------------------------------

AIRTABLE_WRITE_FAILED = "airtable_write_failed"  # the direct writer's; kept for old log rows
AIRTABLE_UNREACHABLE = "airtable_unreachable"
AIRTABLE_TOKEN_REFUSED = "airtable_token_refused"  # the direct writer's; kept for old log rows
AIRTABLE_RECORD_NOT_FOUND = "airtable_record_not_found"
AIRTABLE_RECORD_AMBIGUOUS = "airtable_record_ambiguous"
AIRTABLE_RECORD_EXISTS = "airtable_record_exists"
FIELD_NOT_WRITABLE = "field_not_writable"
INVALID_OPTION = "invalid_option"  # the direct writer's; kept for old log rows
AIRTABLE_FIELD_MISSING = "airtable_field_missing"  # the direct writer's; kept for old log rows
WRITEBACK_NOT_CONFIGURED = "writeback_not_configured"
INVALID_VALUE = "invalid_value"  # a malformed record id or value
# Rows are deleted only in Program Roles (D30, MW4); any other table is
# refused before any call (the sink refuses it again).
DELETE_NOT_ALLOWED = "delete_not_allowed"

# A GENERAL failure stops every write of a click or run (§5.17); any other
# code is a failure of that one item. The sink's list
# (`middleware_sink.GENERAL_FAILURE_CODES`) holds these and its own; use
# `middleware_sink.is_general_middleware_failure`.
GENERAL_FAILURE_CODES: frozenset[str] = frozenset(
    {AIRTABLE_TOKEN_REFUSED, AIRTABLE_UNREACHABLE, WRITEBACK_NOT_CONFIGURED}
)



def is_general_failure(error: BaseException) -> bool:
    """True for one of THIS module's general codes. The sink's rule
    (`middleware_sink.is_general_middleware_failure`) covers more and is the
    one the write paths use."""
    return isinstance(error, AirtableSyncError) and error.code in GENERAL_FAILURE_CODES


_RECORD_ID = re.compile(r"^rec[A-Za-z0-9]{14}$")

# ---------------------------------------------------------
# The switches (2-way plan §5.2; middleware plan §5.4, R23)
# ---------------------------------------------------------

SWITCH_SCOPES = "AIRTABLE_SYNC_WRITE_SCOPES"
SWITCH_USERS = "AIRTABLE_SYNC_WRITE_USERS"
SWITCH_PROGRAM_ROLES = "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES"
# status-payload key -> switch setting
SWITCHES: Mapping[str, str] = MappingProxyType(
    {"scopes": SWITCH_SCOPES, "users": SWITCH_USERS, "program_roles": SWITCH_PROGRAM_ROLES}
)

# The environment's write switch for the middleware (middleware plan §5.4,
# R23). `on` (trimmed, any case) is the only value that turns it on.
MIDDLEWARE_WRITES_SETTING = "AIRTABLE_MIDDLEWARE_WRITES"
REASON_ENVIRONMENT_SWITCH = "environment_switch"
REASON_TABLE_SWITCH = "table_switch"


def _switch(settings: Any, name: str) -> bool:
    value = getattr(settings, name, False)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def middleware_writes_on(settings: Any) -> bool:
    """True only when AIRTABLE_MIDDLEWARE_WRITES, trimmed and lowercased, is
    exactly `on`. Missing, blank, `true`, `1`, `yes`, a boolean: off."""
    value = getattr(settings, MIDDLEWARE_WRITES_SETTING, None)
    return isinstance(value, str) and value.strip().lower() == "on"


def simulated_reason(settings: Any, switch_setting: str) -> str | None:
    """Why a table's writes are only simulated, or None when they are live.
    THE one place that decides it (write_modes, the middleware sink's config
    and the status payload all come here).

    Direct mode (the sync reads Airtable): the table's switch alone. (2-way
    has no writer in that mode: `two_way.make_writer` refuses.)
    Middleware mode: live only when BOTH the environment's switch
    (AIRTABLE_MIDDLEWARE_WRITES) and the table's switch are on; the
    environment's switch is named when both are off. A source setting that
    can't be read is never live (fail closed), reported as the
    environment's switch."""
    try:
        source = airtable_reader.sync_source(settings)
    except airtable_reader.AirtableSyncConfigError:
        return REASON_ENVIRONMENT_SWITCH
    if source == airtable_reader.SOURCE_MIDDLEWARE and not middleware_writes_on(settings):
        return REASON_ENVIRONMENT_SWITCH
    return None if _switch(settings, switch_setting) else REASON_TABLE_SWITCH


def is_live(settings: Any, switch_setting: str) -> bool:
    """Whether a table's writes are really sent (`simulated_reason` is None)."""
    return simulated_reason(settings, switch_setting) is None


def write_modes(settings: Any) -> dict[str, str]:
    """Per switch, `live` or `simulated` (for the status payload)."""
    return {key: ("live" if is_live(settings, setting) else "simulated") for key, setting in SWITCHES.items()}


def simulated_reasons(settings: Any) -> dict[str, str | None]:
    """Per switch, why its writes are simulated (`environment_switch` /
    `table_switch`), or None when live (for the status payload)."""
    return {key: simulated_reason(settings, setting) for key, setting in SWITCHES.items()}


# ---------------------------------------------------------
# Tables and fields
# ---------------------------------------------------------

# The sink's entities, with the plain table names used in messages and log
# rows (the sink's own are private).
LABELS: Mapping[str, str] = MappingProxyType(
    {"clusters": "Clusters", "programs": "Programs", "users": "Users", "program_roles": "Program Roles"}
)
# scope type -> entity
SCOPE_ENTITIES: Mapping[str, str] = MappingProxyType({"cluster": "clusters", "program": "programs"})

# Origin on a scope row the Hub creates (MW5): the option `Hub`, on Clusters
# and Programs. The key is defined once, in airtable_reader (MW41).
ORIGIN_FIELD = airtable_reader.MIDDLEWARE_ORIGIN_KEY
ORIGIN_HUB_VALUE = "Hub"


def _sink_module():
    # middleware_sink imports this module: imported when used, not at load.
    from app.services.airtable_sync import middleware_sink

    return middleware_sink


def _field_label(key: str) -> str:
    """A key's readable label: what a message shows (never the raw key)."""
    return airtable_reader.middleware_field_label(key)


def field_name(entity: str, logical: str) -> str:
    """The middleware's field key for one of the sync's logical names."""
    try:
        return airtable_reader.MIDDLEWARE_FIELDS[entity][logical]
    except KeyError:
        raise ValueError(f"{entity} has no field {logical!r}") from None


def check_record_id(value: Any) -> str:
    """The record id, trimmed, or invalid_value. Checked before any use."""
    text = str(value).strip() if value is not None else ""
    if not _RECORD_ID.match(text):
        raise AirtableSyncError(INVALID_VALUE, f"{text[:40]!r} is not an Airtable record id.")
    return text


def record_ids(value: Any) -> list[str]:
    """The ids a record-id FIELD holds, whether it came back as text ("recA"
    or "recA, recB") or as a list (`["recA"]`): trimmed, blanks and repeats
    dropped, order kept. (The row `id` itself is always plain text.)"""
    parts = value if isinstance(value, (list, tuple)) else [value]
    seen: dict[str, None] = {}
    for part in parts:
        for one in normalize.id_list(part):
            seen.setdefault(one, None)
    return list(seen)


# ---------------------------------------------------------
# Results
# ---------------------------------------------------------

WRITTEN = "written"
SIMULATED = "simulated"


@dataclass(frozen=True)
class LocatedRow:
    """A row found by a table read. `fields` is its content as it was read,
    by the middleware's field key (Airtable leaves empty cells out);
    `read` names the fields that were asked for."""

    entity: str
    row_id: str
    fields: Mapping[str, Any]
    read: frozenset[str] = frozenset()

    def value(self, logical: str) -> Any:
        return self.fields.get(field_name(self.entity, logical))


@dataclass(frozen=True)
class WriteResult:
    """What one operation did. `before` is the row's live fields (None for a
    create); `sent` is what was (or would have been) sent, by field
    key; `row_id` is None for a simulated create."""

    operation: str  # update / create / delete
    target: str
    row_id: str | None
    before: Mapping[str, Any] | None
    sent: Mapping[str, Any]
    status: str  # written / simulated

    @property
    def written(self) -> bool:
        return self.status == WRITTEN

    @property
    def simulated(self) -> bool:
        return self.status == SIMULATED


# ---------------------------------------------------------
# The writer
# ---------------------------------------------------------


class Sink(Protocol):
    """What the writer needs: `MiddlewareSink`'s interface. Tests pass an
    in-memory fake with the same methods (nothing is ever sent from the test
    suite). `config.is_live(entity)` says whether a table's writes are real."""

    config: Any

    def read_table(self, entity: str, fields: Iterable[str]) -> list[dict]: ...

    def find(self, entity: str, fields: Iterable[str], match: Any) -> list[dict]: ...

    def read_records(self, entity: str, record_ids: Iterable[str], fields: Iterable[str]) -> dict[str, dict | None]: ...

    def create(self, entity: str, values: Mapping[str, Any]) -> WriteResult: ...

    def create_many(self, entity: str, rows: list[Mapping[str, Any]]) -> list[WriteResult]: ...

    def update(self, entity: str, record_id: str, values: Mapping[str, Any], *, expected: Mapping[str, Any]) -> WriteResult: ...

    def delete(self, entity: str, record_id: str, *, expected: Mapping[str, Any]) -> WriteResult: ...


class AirtableWriter:
    """Every write the 2-way sync makes, on one sink: make one writer per
    click or per run (`two_way.make_writer`). Entities are the sink's:
    `clusters`, `programs`, `users`, `program_roles`. Values are keyed by the
    sync's logical field names (airtable_reader's)."""

    def __init__(self, sink: Sink) -> None:
        self.sink = sink

    # -- plumbing ------------------------------------------------------

    def is_live(self, entity: str) -> bool:
        """Whether a write to this table is really sent (the sink decides,
        and checks again by itself before anything leaves)."""
        self.label(entity)
        return bool(self.sink.config.is_live(entity))

    @staticmethod
    def label(entity: str) -> str:
        if entity not in LABELS:
            raise ValueError(f"unknown entity {entity!r}")
        return LABELS[entity]

    @staticmethod
    def _names(entity: str, logical: Iterable[str]) -> list[str]:
        """The fields to read: the named ones plus "Record ID" (so a row
        that is not the one its id says is never written). ALWAYS added: if
        the key ever leaves the middleware's list the sink's read raises,
        instead of the safety rule going quiet."""
        names = [field_name(entity, name) for name in logical]
        record_id = _sink_module().RECORD_ID_FIELD
        if record_id not in names:
            names.append(record_id)
        return list(dict.fromkeys(names))

    @staticmethod
    def _row(entity: str, record: Mapping[str, Any], names: Iterable[str]) -> LocatedRow:
        return LocatedRow(entity, record["id"], MappingProxyType(dict(record.get("fields") or {})), frozenset(names))

    # -- reading -------------------------------------------------------

    def locate(self, entity: str, record_id: str, logical: Iterable[str]) -> LocatedRow:
        """The row with this row id, with the named fields as they are now
        (one read of the table), or airtable_record_not_found."""
        rid = check_record_id(record_id)
        names = self._names(entity, logical)
        record = self.sink.read_records(entity, [rid], names).get(rid)
        if record is None:
            raise AirtableSyncError(
                AIRTABLE_RECORD_NOT_FOUND,
                f"No row in the Airtable {self.label(entity)} table for record id {rid}.",
                target=entity,
            )
        return self._row(entity, record, names)

    def find_pair(self, employee_record_id: str, program_record_id: str) -> list[LocatedRow]:
        """The Program Roles rows of one (employee, program) pair: zero, one
        or several (one read of the table)."""
        employee, program = check_record_id(employee_record_id), check_record_id(program_record_id)
        entity = "program_roles"
        names = self._names(entity, ("employee_record_id", "program_record_id", "designation"))
        employee_field, program_field = field_name(entity, "employee_record_id"), field_name(entity, "program_record_id")

        def match(record: Mapping[str, Any]) -> bool:
            fields = record.get("fields") or {}
            return record_ids(fields.get(employee_field)) == [employee] and record_ids(fields.get(program_field)) == [program]

        return [self._row(entity, record, names) for record in self.sink.find(entity, names, match)]

    def locate_pair(self, employee_record_id: str, program_record_id: str) -> LocatedRow:
        """The ONE Program Roles row of the pair, or airtable_record_not_found
        / airtable_record_ambiguous."""
        rows = self.find_pair(employee_record_id, program_record_id)
        what = f"employee {employee_record_id} on program {program_record_id}"
        label = self.label("program_roles")
        if not rows:
            raise AirtableSyncError(
                AIRTABLE_RECORD_NOT_FOUND, f"No row in the Airtable {label} table for {what}.", target="program_roles"
            )
        if len(rows) > 1:
            raise AirtableSyncError(
                AIRTABLE_RECORD_AMBIGUOUS,
                f"{len(rows)} rows in the Airtable {label} table match {what}. Exactly one is needed.",
                target="program_roles", row_ids=[r.row_id for r in rows],
            )
        return rows[0]

    def find_named(self, entity: str, name: str) -> list[LocatedRow]:
        """The rows whose Name is `name` (trimmed, case-insensitive): the
        duplicate check before a scope is created."""
        wanted = (name or "").strip().casefold()
        if not wanted:
            raise AirtableSyncError(INVALID_VALUE, "A name is needed to look a row up.")
        names = self._names(entity, ("name",))
        name_field = field_name(entity, "name")

        def match(record: Mapping[str, Any]) -> bool:
            return (normalize.text((record.get("fields") or {}).get(name_field)) or "").casefold() == wanted

        return [self._row(entity, record, names) for record in self.sink.find(entity, names, match)]

    def _exists(self, entity: str, what: str, rows: list[LocatedRow]) -> None:
        if rows:
            raise AirtableSyncError(
                AIRTABLE_RECORD_EXISTS,
                f"The Airtable {self.label(entity)} table already has a row for {what}.",
                target=entity, row_ids=[r.row_id for r in rows],
            )

    # -- writing -------------------------------------------------------

    def cells(self, entity: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """A create's values (by logical name, plus `ORIGIN_FIELD` by its own
        name) as the sink would send them. Validates as the sink's create
        does (shapes, writable fields, required fields); nothing is sent."""
        sink = _sink_module()
        kinds = sink.ENTITIES[entity].create
        out: dict[str, Any] = {}
        for name, value in self._by_field(entity, values).items():
            if name not in kinds:
                raise AirtableSyncError(
                    FIELD_NOT_WRITABLE,
                    f"The middleware does not let the Hub write {_field_label(name)!r} in the Airtable "
                    f"{self.label(entity)} table.",
                    target=entity, fields=[name],
                )
            if entity == "program_roles" and name == field_name(entity, "designation"):
                out[name] = sink.designation_cell(value)
            else:
                out[name] = sink.shape_cell(kinds[name], value, name)
        for name in sink.ENTITIES[entity].create_required:  # as the sink's create checks them
            cell = out.get(name)
            if kinds[name] == sink.RECORD_IDS:
                if not isinstance(cell, list) or len(cell) != 1:
                    raise AirtableSyncError(
                        INVALID_VALUE,
                        f"The value for the Airtable field {_field_label(name)!r} must be exactly one record id.",
                        field=name,
                    )
            elif not cell:
                raise AirtableSyncError(
                    INVALID_VALUE, f"The value for the Airtable field {_field_label(name)!r} must not be blank.", field=name
                )
        return out

    @staticmethod
    def _by_field(entity: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return {(name if name == ORIGIN_FIELD else field_name(entity, name)): value for name, value in values.items()}

    def update_located(self, row: LocatedRow, values: Mapping[str, Any]) -> WriteResult:
        """Change one or more cells (by logical name) of a row this writer
        located. `expected` is what was READ for those very cells: the sink
        reads the row again and writes nothing when one of them differs
        (`airtable_changed`). A cell that was not read can't be written."""
        if not values:
            raise ValueError("update needs at least one value")
        by_field = self._by_field(row.entity, values)
        unread = [name for name in by_field if name not in row.read]
        if unread:
            raise ValueError(f"the row was located without reading {unread!r}")
        expected = {name: row.fields.get(name) for name in by_field}
        return self.sink.update(row.entity, row.row_id, by_field, expected=expected)

    def delete_located(self, row: LocatedRow) -> WriteResult:
        """Delete a row this writer located (Program Roles only). The sink
        reads it again and deletes nothing when the row differs from what
        was read."""
        spec = _sink_module().ENTITIES[row.entity]
        if not spec.deletable:
            raise AirtableSyncError(
                DELETE_NOT_ALLOWED,
                f"The Hub never deletes rows in the Airtable {self.label(row.entity)} table.",
                target=row.entity,
            )
        unread = [name for name in spec.delete_expected if name not in row.read]
        if unread:
            raise ValueError(f"the row was located without reading {unread!r}")
        expected = {name: row.fields.get(name) for name in spec.delete_expected}
        return self.sink.delete(row.entity, row.row_id, expected=expected)

    def refuse_program_create(self, entity: str) -> None:
        """Creating a program is refused while the sink's constant
        (`PROGRAM_CREATE_ENABLED`, MW40) is off: here before any read (the
        sink refuses the POST again)."""
        sink = _sink_module()
        if entity == "programs" and not sink.PROGRAM_CREATE_ENABLED:
            raise AirtableSyncError(
                sink.PROGRAM_CREATE_OFF, "Creating programs in Airtable is switched off on this server.", target=entity
            )

    def scope_values(self, entity: str, name: str, cluster_record_ids: Iterable[str] = ()) -> dict[str, Any]:
        """What a new cluster or program row is created with: Name, Origin
        `Hub`, and for a program its clusters' ids (the full list)."""
        values: dict[str, Any] = {"name": name, ORIGIN_FIELD: ORIGIN_HUB_VALUE}
        clusters = list(dict.fromkeys(check_record_id(c) for c in cluster_record_ids))
        if clusters:
            if entity != "programs":
                raise ValueError("only a program is created with clusters")
            values["cluster_record_ids"] = clusters
        return values

    def create_scope(self, entity: str, name: str, cluster_record_ids: Iterable[str] = ()) -> WriteResult:
        """A new Clusters or Programs row, after checking (one read) that no
        row of that table has the name (airtable_record_exists)."""
        if entity not in SCOPE_ENTITIES.values():
            raise ValueError(f"{entity!r} is not a scope table")
        self.refuse_program_create(entity)
        values = self.scope_values(entity, name, cluster_record_ids)
        self.cells(entity, values)  # validate before the read
        self._exists(entity, f"name {(name or '').strip()}", self.find_named(entity, name))
        return self.sink.create(entity, self._by_field(entity, values))

    def role_values(self, employee_record_id: str, program_record_id: str, designation: str) -> dict[str, Any]:
        """What a new Program Roles row is created with: the three real
        fields (ONE id each, MW17)."""
        return {
            "employee_record_id": [check_record_id(employee_record_id)],
            "program_record_id": [check_record_id(program_record_id)],
            "designation": designation,
        }

    def create_program_role(self, employee_record_id: str, program_record_id: str, designation: str) -> WriteResult:
        """A new Program Roles row for the pair, after checking (one read)
        that no row has the pair (airtable_record_exists)."""
        entity = "program_roles"
        values = self.role_values(employee_record_id, program_record_id, designation)
        self.cells(entity, values)  # validate before the read
        self._exists(
            entity,
            f"employee {values['employee_record_id'][0]} on program {values['program_record_id'][0]}",
            self.find_pair(employee_record_id, program_record_id),
        )
        return self.sink.create(entity, self._by_field(entity, values))

    def user_values(self, first_name: str, last_name: str, work_email: str, alias_email: str | None = None) -> dict[str, Any]:
        """What a new Users row is created with: First Name, Last Name, Work
        Email, and Alias Email when the person has one. NEVER "Name" (a
        formula in Airtable, MW3) and no other field (the middleware allows
        only these four)."""
        values: dict[str, Any] = {"first_name": first_name, "last_name": last_name, "work_email": work_email}
        if (alias_email or "").strip():
            values["alias_email"] = alias_email
        return values

    def find_addresses(self, *addresses: str | None) -> list[LocatedRow]:
        """The Users rows the read shows with one of these addresses as
        Work Email or Alias Email (trimmed, case-insensitive): the duplicate
        check before a person is created. The read is filtered by the
        middleware, so a row it hides is not seen here (MW49)."""
        wanted = {a.strip().casefold() for a in addresses if isinstance(a, str) and a.strip()}
        if not wanted:
            raise AirtableSyncError(INVALID_VALUE, "An email address is needed to look a person up.")
        entity = "users"
        names = self._names(entity, ("work_email", "alias_email"))
        email_fields = [field_name(entity, "work_email"), field_name(entity, "alias_email")]

        def match(record: Mapping[str, Any]) -> bool:
            fields = record.get("fields") or {}
            return any((normalize.text(fields.get(f)) or "").casefold() in wanted for f in email_fields)

        return [self._row(entity, record, names) for record in self.sink.find(entity, names, match)]

    def create_user(self, first_name: str, last_name: str, work_email: str, alias_email: str | None = None) -> WriteResult:
        """A new Users row, after checking (one read) that no row the read
        shows has one of the person's addresses (airtable_record_exists).
        Nothing in the Users table can be changed or deleted afterwards."""
        entity = "users"
        values = self.user_values(first_name, last_name, work_email, alias_email)
        self.cells(entity, values)  # validate before the read
        rows = self.find_addresses(work_email, alias_email)
        # Name the address that is taken: it may be the alias, not the Work Email.
        held = {(normalize.text(row.value(f)) or "").casefold() for row in rows for f in ("work_email", "alias_email")}
        mine = [(v or "").strip() for v in (work_email, alias_email)]
        taken = [v for v in mine if v and v.casefold() in held]
        self._exists(entity, f"the address{'es' if len(taken) > 1 else ''} {' and '.join(taken)}", rows)
        return self.sink.create(entity, self._by_field(entity, values))

    def linkable_row_id(self, result: WriteResult) -> str | None:
        """The id to LINK a created row by, or None when the Hub must not
        link it (a later run then links it by its name or pair).

        The Record ID safety rule: the row is linked only when one read
        shows it, by the id the create returned, with a "Record ID" that is
        empty or exactly that id (text or a one-entry list). A row that
        can't be read back (a program the view hides), one whose "Record ID"
        says something else, and a read that fails are all "do not link":
        the row exists, but the Hub can't be sure which one it is.

        NEVER raises: the row was created, so whatever goes wrong while
        reading it back (any exception, not only the sink's own errors) must
        end as "not linked", where the caller leaves its marker. An error
        here would roll the caller back with no trace of the row."""
        if not result.written or not result.row_id:
            return None
        try:
            record_id_field = _sink_module().RECORD_ID_FIELD
            row_id = check_record_id(result.row_id)
            if record_id_field not in airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS[result.target]:
                return None
            record = self.sink.read_records(result.target, [row_id], [record_id_field]).get(row_id)
            if record is None:
                return None
            own = record_ids((record.get("fields") or {}).get(record_id_field))
        except Exception as exc:  # noqa: BLE001 - see above: the created row must not be lost
            logger.warning("Airtable sync: the read back of a created %s row failed (%s): not linked", result.target, type(exc).__name__)
            return None
        return row_id if own in ([], [row_id]) else None


__all__ = [
    "AIRTABLE_FIELD_MISSING",
    "AIRTABLE_RECORD_AMBIGUOUS",
    "AIRTABLE_RECORD_EXISTS",
    "AIRTABLE_RECORD_NOT_FOUND",
    "AIRTABLE_TOKEN_REFUSED",
    "AIRTABLE_UNREACHABLE",
    "AIRTABLE_WRITE_FAILED",
    "AirtableWriter",
    "DELETE_NOT_ALLOWED",
    "FIELD_NOT_WRITABLE",
    "GENERAL_FAILURE_CODES",
    "INVALID_OPTION",
    "INVALID_VALUE",
    "LABELS",
    "LocatedRow",
    "ORIGIN_FIELD",
    "ORIGIN_HUB_VALUE",
    "SCOPE_ENTITIES",
    "SIMULATED",
    "SWITCHES",
    "Sink",
    "WRITEBACK_NOT_CONFIGURED",
    "WRITTEN",
    "WriteResult",
    "check_record_id",
    "field_name",
    "is_general_failure",
    "is_live",
    "middleware_writes_on",
    "record_ids",
    "simulated_reason",
    "simulated_reasons",
    "write_modes",
]
