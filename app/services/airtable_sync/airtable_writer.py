"""Writing to Airtable for the 2-way sync (plan_airtable_two_way_sync §5.8, §5.9).

The ONLY module in the backend that writes to Airtable. `airtable_reader.py`
stays read-only. Called from an admin's Accept Hub click (two_way.py, from
2W-3: HR fields); later phases add a run's automatic additions.

The rules it keeps:
  - A row is ALWAYS located with a filtered list call (`filterByFormula`) on
    the target's table, never fetched by id: Airtable answers a get-by-id
    with the record even when the table in the URL is the wrong one (§3.1).
    An update or delete needs exactly one match, a create needs none.
  - A row is keyed by the value of its "Record ID" COLUMN (or, for Program
    Roles, by the employee and program record-id text fields), never by
    Airtable's own row id, which differs between a source and its copy.
  - Every record id is checked against `^rec[A-Za-z0-9]{14}$` before it goes
    into a formula; every other value is escaped.
  - Hub values are converted by the target field's LIVE type (the table
    schema, read once per writer and cached). `typecast` is never sent, so a
    write can never add a select option.
  - One switch per table (§5.2). With it off, an operation still locates,
    reads, converts and validates, and returns a SIMULATED result instead of
    writing.
  - Errors are short `AirtableSyncError`s that never carry the token.

Usage (later phases):
    config = build_write_config(get_settings())
    writer = AirtableWriter(config)            # production sink, lazily
    row = writer.locate(config.clusters, Locator.record_id("rec..."))
    result = writer.update(config.clusters, Locator.record_id("rec..."), {"name": "New"})
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, Protocol

import requests
from requests.adapters import HTTPAdapter

from pyairtable import Api
from pyairtable import retry_strategy as _pyairtable_retry_strategy

from app.services.airtable_sync import airtable_reader, normalize
from app.services.airtable_sync.settings_service import AirtableSyncError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------
# Error codes
# ---------------------------------------------------------

AIRTABLE_WRITE_FAILED = "airtable_write_failed"  # Airtable answered an HTTP error (details: status)
AIRTABLE_UNREACHABLE = "airtable_unreachable"
AIRTABLE_TOKEN_REFUSED = "airtable_token_refused"  # HTTP 401 or 403
AIRTABLE_RECORD_NOT_FOUND = "airtable_record_not_found"
AIRTABLE_RECORD_AMBIGUOUS = "airtable_record_ambiguous"
AIRTABLE_RECORD_EXISTS = "airtable_record_exists"
FIELD_NOT_WRITABLE = "field_not_writable"
INVALID_OPTION = "invalid_option"
WRITEBACK_NOT_CONFIGURED = "writeback_not_configured"
# Two codes the plan's list doesn't name (reported to the owner):
AIRTABLE_FIELD_MISSING = "airtable_field_missing"  # a configured field is not in the table
INVALID_VALUE = "invalid_value"  # a malformed record id, date, checkbox or link value
# D30 (2W-7): a row deleted in a copy is deleted in the ORIGINAL, so rows are
# deleted only in the Program Roles copy; any other target is refused before
# any call.
DELETE_NOT_ALLOWED = "delete_not_allowed"
DELETABLE_TARGETS = frozenset({"program_roles"})

# A GENERAL failure stops every write of a click or run (§5.17); any other
# code is a failure of that one item.
GENERAL_FAILURE_CODES: frozenset[str] = frozenset(
    {AIRTABLE_TOKEN_REFUSED, AIRTABLE_UNREACHABLE, WRITEBACK_NOT_CONFIGURED}
)


def is_general_failure(error: BaseException) -> bool:
    """True for a failure that is not about one item: the token is refused,
    Airtable is unreachable, or the target is not configured."""
    return isinstance(error, AirtableSyncError) and error.code in GENERAL_FAILURE_CODES


# ---------------------------------------------------------
# Timeouts and retries (§5.8)
# ---------------------------------------------------------

# Shorter than the reader's: these calls sit inside a request that holds the
# sync lock. (connect, read) seconds.
WRITE_REQUEST_TIMEOUT = (5, 20)
_RETRY_TOTAL = 3
_RETRY_BACKOFF = 0.5
# Calls safe to repeat (find, schema, update, delete): 429 and 5xx, every
# method (a long find becomes a POST to listRecords).
SAFE_RETRY = _pyairtable_retry_strategy(
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=None,
    total=_RETRY_TOTAL,
    backoff_factor=_RETRY_BACKOFF,
    raise_on_status=False,
)
# A create may have made the row even when it answered 5xx or timed out
# reading: retrying could make a duplicate. Only 429 (not processed) and
# connect errors (never sent) are retried; read errors are not (read=0).
CREATE_RETRY = _pyairtable_retry_strategy(
    status_forcelist=(429,),
    allowed_methods=None,
    total=_RETRY_TOTAL,
    backoff_factor=_RETRY_BACKOFF,
    raise_on_status=False,
    read=0,
)

_RECORD_ID = re.compile(r"^rec[A-Za-z0-9]{14}$")
_FIND_MAX_RECORDS = 10  # enough to tell zero, one and several apart


# ---------------------------------------------------------
# The sink: everything the writer needs from Airtable
# ---------------------------------------------------------


@dataclass(frozen=True)
class TableRef:
    base_id: str
    table_id: str


@dataclass(frozen=True)
class FieldInfo:
    """One field of a table's live schema."""

    name: str
    type: str  # Airtable's type name: singleLineText, singleSelect, formula, ...
    choices: tuple[str, ...] = ()  # single / multiple select
    linked_table_id: str | None = None  # multipleRecordLinks


class AirtableSink(Protocol):
    """What the writer needs from Airtable. Production: PyairtableSink. Tests
    pass a fake (Airtable is never called from the test suite). There is
    deliberately no get-by-id."""

    def find(self, table: TableRef, formula: str) -> list[dict]:
        """A filtered list call: `{"id", "fields"}` for every matching row."""

    def update(self, table: TableRef, row_id: str, fields: dict) -> dict:
        """PATCH the named cells of one row; returns `{"id", "fields"}`."""

    def create(self, table: TableRef, fields: dict) -> dict:
        """Create one row; returns `{"id", "fields"}`."""

    def delete(self, table: TableRef, row_id: str) -> None:
        """Delete one row."""

    def field_schema(self, table: TableRef) -> dict[str, FieldInfo]:
        """Every field of the table, by name. Raises KeyError when the
        table is not in the base."""


class _TimeoutSession(requests.Session):
    """A retrying session that applies a default timeout to every request.
    pyairtable 3.4.0 stores `Api(timeout=...)` but never passes it on to
    `requests`, so the timeout is set here."""

    def __init__(self, retry, timeout) -> None:
        super().__init__()
        adapter = HTTPAdapter(max_retries=retry)
        self.mount("https://", adapter)
        self.mount("http://", adapter)
        self.retry = retry
        self.default_timeout = timeout

    def request(self, method, url, **kwargs):  # type: ignore[override]
        kwargs.setdefault("timeout", self.default_timeout)
        return super().request(method, url, **kwargs)


def _make_api(api_key: str, retry) -> Api:
    api = Api(api_key, timeout=WRITE_REQUEST_TIMEOUT, retry_strategy=None)
    api.session = _TimeoutSession(retry, WRITE_REQUEST_TIMEOUT)
    api.api_key = api_key  # sets the Authorization header on the new session
    return api


class PyairtableSink:
    """The production sink. Writes send `{"fields": ...}` only: never
    `typecast`. Creates use a session that does not retry 5xx."""

    def __init__(self, api_key: str) -> None:
        self._safe = _make_api(api_key, SAFE_RETRY)
        self._create = _make_api(api_key, CREATE_RETRY)

    def find(self, table: TableRef, formula: str) -> list[dict]:
        return self._safe.table(table.base_id, table.table_id).all(formula=formula, max_records=_FIND_MAX_RECORDS)

    def update(self, table: TableRef, row_id: str, fields: dict) -> dict:
        t = self._safe.table(table.base_id, table.table_id)
        return self._safe.request("PATCH", str(t.urls.record(row_id)), json={"fields": fields})

    def create(self, table: TableRef, fields: dict) -> dict:
        t = self._create.table(table.base_id, table.table_id)
        return self._create.request("POST", str(t.urls.records), json={"fields": fields})

    def delete(self, table: TableRef, row_id: str) -> None:
        t = self._safe.table(table.base_id, table.table_id)
        self._safe.request("DELETE", str(t.urls.record(row_id)))

    def field_schema(self, table: TableRef) -> dict[str, FieldInfo]:
        schema = self._safe.base(table.base_id).schema(force=True).table(table.table_id)
        out: dict[str, FieldInfo] = {}
        for f in schema.fields:
            options = getattr(f, "options", None)
            choices = tuple(c.name for c in (getattr(options, "choices", None) or []) if c.name)
            out[f.name] = FieldInfo(
                name=f.name,
                type=f.type,
                choices=choices,
                linked_table_id=getattr(options, "linked_table_id", None),
            )
        return out


# ---------------------------------------------------------
# Write targets, resolved once from settings
# ---------------------------------------------------------

SWITCH_SCOPES = "AIRTABLE_SYNC_WRITE_SCOPES"
SWITCH_USERS = "AIRTABLE_SYNC_WRITE_USERS"
SWITCH_PROGRAM_ROLES = "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES"
# status-payload key -> switch setting
SWITCHES: Mapping[str, str] = MappingProxyType(
    {"scopes": SWITCH_SCOPES, "users": SWITCH_USERS, "program_roles": SWITCH_PROGRAM_ROLES}
)

# Origin on a scope row the Hub creates (2-way plan §5.6.3, §5.8; 2W-5).
# Each is the `origin` logical field of its target; unset = not written (a
# program is then not sent at all, the Programs step only counts it).
ORIGIN_SETTINGS: Mapping[str, str] = MappingProxyType(
    {"clusters": "AIRTABLE_SYNC_WRITE_CLUSTERS_ORIGIN_FIELD", "programs": "AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_FIELD"}
)
ORIGIN_HUB_VALUE_SETTING = "AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_HUB_VALUE"
DEFAULT_ORIGIN_HUB_VALUE = "Hub"

# Cluster links through the bridge (2-way plan §5.6.4, §5.8 "The bridge", D18;
# 2W-6). The Hub writes the program's FULL list of original cluster ids into
# one text cell of the programs copy; the colleague's automation in the
# original REPLACES the link with exactly those ids (D27) and clears the
# cell. An empty cell does nothing (the automation empties it itself), so an
# empty list is written as the CLEAR WORD (F17). "Program Cluster" (the Hub
# base's local link) is never written; only the program side is (F18).
CLUSTER_BRIDGE_SETTING = "AIRTABLE_SYNC_WRITE_PROGRAMS_CLUSTER_BRIDGE_FIELD"
DEFAULT_CLUSTER_BRIDGE_FIELD = "Bridge Field to Cluster Record Id"
BRIDGE_SEPARATOR_SETTING = "AIRTABLE_SYNC_WRITE_BRIDGE_SEPARATOR"
DEFAULT_BRIDGE_SEPARATOR = ","  # until F16 says "," or ", "
BRIDGE_CLEAR_SETTING = "AIRTABLE_SYNC_WRITE_BRIDGE_CLEAR_VALUE"
DEFAULT_BRIDGE_CLEAR_VALUE = "none"  # "empty", "none" or "null" (F17)
# Program Roles rows (2-way plan §5.7.5, §5.8; 2W-8): the two bridges a new
# row is written with (ONE original id each), and whether a moved assignment
# updates the existing row's program bridge (default) or is a new row plus a
# delete (§5.7.1).
EMPLOYEE_BRIDGE_SETTING = "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_EMPLOYEE_BRIDGE_FIELD"
DEFAULT_EMPLOYEE_BRIDGE_FIELD = "Bridge Field to Original Employee Record ID"
PROGRAM_BRIDGE_SETTING = "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_PROGRAM_BRIDGE_FIELD"
DEFAULT_PROGRAM_BRIDGE_FIELD = "Bridge Field to Original Program Record ID"
MOVE_BY_UPDATE_SETTING = "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_MOVE_BY_UPDATE"
# A bridge cell must be plain text (the automation reads text).
BRIDGE_TEXT_TYPES = frozenset({"singleLineText", "multilineText"})


@dataclass(frozen=True)
class WriteTarget:
    """One table the writer may write to. `fields` maps the logical names the
    sync uses (airtable_reader's FieldSpec names) to Airtable field names;
    `field_settings` names, per logical field, the setting it comes from (for
    messages, configured or not). `missing` lists the settings without which
    the table itself is unknown."""

    name: str  # clusters / programs / users / program_roles
    label: str  # for messages
    switch: str
    live: bool
    base_id: str | None
    table_id: str | None
    fields: Mapping[str, str]
    field_settings: Mapping[str, str]
    missing: tuple[str, ...] = ()
    table_setting: str = ""

    @property
    def configured(self) -> bool:
        return not self.missing

    @property
    def ref(self) -> TableRef:
        self.require()
        return TableRef(self.base_id or "", self.table_id or "")

    def require(self, *logical: str) -> None:
        """Raise writeback_not_configured naming every missing setting: the
        table's own, then each named field's."""
        missing = list(self.missing)
        for name in logical:
            if name not in self.field_settings:
                raise ValueError(f"{self.name} has no field {name!r}")
            if name not in self.fields:
                missing.append(self.field_settings[name])
        if missing:
            raise AirtableSyncError(
                WRITEBACK_NOT_CONFIGURED,
                f"Writing to the Airtable {self.label} table is not configured. Missing setting(s): "
                f"{', '.join(dict.fromkeys(missing))}.",
                target=self.name,
                missing=list(dict.fromkeys(missing)),
            )

    def field_name(self, logical: str) -> str:
        self.require(logical)
        return self.fields[logical]


@dataclass(frozen=True)
class WriteConfig:
    """Everything the writer reads from settings, taken once (like the
    reader's SyncConfig). `api_key` is None when no token is set."""

    api_key: str | None = field(repr=False)
    clusters: WriteTarget
    programs: WriteTarget
    users: WriteTarget
    program_roles: WriteTarget
    # What a create writes to the `origin` field of a scope row (2W-5, §5.8).
    origin_hub_value: str = DEFAULT_ORIGIN_HUB_VALUE
    # A bridge's id separator, and the word an empty list is written as
    # (2W-6, §5.8 "The bridge", D27).
    bridge_separator: str = DEFAULT_BRIDGE_SEPARATOR
    bridge_clear_value: str = DEFAULT_BRIDGE_CLEAR_VALUE
    # A moved assignment: one update of the program bridge, else create + delete (2W-8).
    move_by_update: bool = True

    def targets(self) -> tuple[WriteTarget, ...]:
        return (self.clusters, self.programs, self.users, self.program_roles)

    def require_token(self) -> str:
        if not self.api_key:
            raise AirtableSyncError(
                WRITEBACK_NOT_CONFIGURED,
                "Writing to Airtable is not configured. Missing setting: AIRTABLE_SYNC_WRITE_API_KEY "
                "(or AIRTABLE_API_KEY).",
                missing=["AIRTABLE_SYNC_WRITE_API_KEY"],
            )
        return self.api_key


def _setting(settings: Any, name: str) -> str | None:
    value = getattr(settings, name, None)
    if value is None or not str(value).strip():
        return None
    return str(value).strip()


def _switch(settings: Any, name: str) -> bool:
    value = getattr(settings, name, False)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def origin_field(settings: Any, target: str) -> str | None:
    """The configured Origin field of `clusters` / `programs`, or None."""
    return _setting(settings, ORIGIN_SETTINGS[target])


def origin_hub_value(settings: Any) -> str:
    """What a create writes to Origin (the cluster copy takes the same)."""
    return _setting(settings, ORIGIN_HUB_VALUE_SETTING) or DEFAULT_ORIGIN_HUB_VALUE


def bridge_clear_value(settings: Any) -> str:
    """The clear word a bridge gets for an empty list (D27, F17), trimmed;
    blank → "none"."""
    return _setting(settings, BRIDGE_CLEAR_SETTING) or DEFAULT_BRIDGE_CLEAR_VALUE


def bridge_separator(settings: Any) -> str:
    """The bridge's id separator as set (not trimmed: ", " stays ", ")."""
    value = getattr(settings, BRIDGE_SEPARATOR_SETTING, None)
    if value is None or not str(value).strip():
        return DEFAULT_BRIDGE_SEPARATOR
    return str(value)


def move_by_update(settings: Any) -> bool:
    """Whether a moved assignment updates the row's program bridge (the
    default, unset or blank included) or is a new row plus a delete."""
    value = getattr(settings, MOVE_BY_UPDATE_SETTING, None)
    if value is None or not str(value).strip():
        return True
    return _switch(settings, MOVE_BY_UPDATE_SETTING)


# The environment's write switch for the middleware (middleware plan §5.4,
# R23). `on` (trimmed, any case) is the only value that turns it on.
MIDDLEWARE_WRITES_SETTING = "AIRTABLE_MIDDLEWARE_WRITES"
REASON_ENVIRONMENT_SWITCH = "environment_switch"
REASON_TABLE_SWITCH = "table_switch"


def middleware_writes_on(settings: Any) -> bool:
    """True only when AIRTABLE_MIDDLEWARE_WRITES, trimmed and lowercased, is
    exactly `on`. Missing, blank, `true`, `1`, `yes`, a boolean: off."""
    value = getattr(settings, MIDDLEWARE_WRITES_SETTING, None)
    return isinstance(value, str) and value.strip().lower() == "on"


def simulated_reason(settings: Any, switch_setting: str) -> str | None:
    """Why a table's writes are only simulated, or None when they are live.
    THE one place that decides it (write_modes, WriteTarget.live, the
    middleware sink's config and the status payload all come here).

    Direct mode (the sync reads Airtable): the table's switch alone.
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


def _first(settings: Any, *names: str) -> tuple[str | None, str]:
    """The first set setting among `names`, and the setting it came from
    (the first name when none is set, for messages)."""
    for name in names:
        value = _setting(settings, name)
        if value is not None:
            return value, name
    return None, names[0]


def _target(
    settings: Any,
    *,
    name: str,
    label: str,
    switch: str,
    base: tuple[str, ...],
    table: tuple[str, ...],
    fields: dict[str, tuple[str, ...]],
    extra_missing: Iterable[str] = (),
    defaults: Mapping[str, str] | None = None,
) -> WriteTarget:
    base_id, base_setting = _first(settings, *base)
    table_id, table_setting = _first(settings, *table)
    missing = [s for v, s in ((base_id, base_setting), (table_id, table_setting)) if v is None]
    missing.extend(extra_missing)
    resolved: dict[str, str] = {}
    sources: dict[str, str] = {}
    for logical, names in fields.items():
        value, setting = _first(settings, *names)
        sources[logical] = setting
        if value is None and defaults and logical in defaults:
            value = defaults[logical]
        if value is not None:
            resolved[logical] = value
    return WriteTarget(
        name=name,
        label=label,
        switch=switch,
        live=is_live(settings, switch),
        base_id=base_id,
        table_id=table_id,
        fields=MappingProxyType(resolved),
        field_settings=MappingProxyType(sources),
        missing=tuple(missing),
        table_setting=table_setting,
    )


def _spec_fields(spec: airtable_reader.TableSpec) -> dict[str, tuple[str, ...]]:
    """The reader's settings for every field of a table, with its fallback."""
    return {
        f.name: tuple(s for s in (f.setting, f.fallback) if s)
        for f in (*spec.required, *spec.optional)
    }


_USERS_OVERRIDES = "AIRTABLE_SYNC_WRITE_USERS_FIELD_NAMES"


def _users_target(settings: Any) -> WriteTarget:
    fields = _spec_fields(airtable_reader.USERS)
    target = _target(
        settings,
        name="users",
        label="Users",
        switch=SWITCH_USERS,
        base=("AIRTABLE_SYNC_WRITE_USERS_BASE", "RENPHIL_HUB_BASE_ID"),
        table=("AIRTABLE_SYNC_WRITE_USERS_TABLE", "USERS_TABLE"),
        fields=fields,
    )
    raw = _setting(settings, _USERS_OVERRIDES)
    if raw is None:
        return target
    resolved = dict(target.fields)
    sources = dict(target.field_settings)
    bad: list[str] = []
    for part in raw.split(";"):
        if not part.strip():
            continue
        logical, sep, airtable_name = part.partition("=")
        logical, airtable_name = logical.strip(), airtable_name.strip()
        if not sep or logical not in fields or not airtable_name:
            bad.append(f"{_USERS_OVERRIDES} ({part.strip()!r})")
            continue
        resolved[logical], sources[logical] = airtable_name, _USERS_OVERRIDES
    return WriteTarget(
        name=target.name,
        label=target.label,
        switch=target.switch,
        live=target.live,
        base_id=target.base_id,
        table_id=target.table_id,
        fields=MappingProxyType(resolved),
        field_settings=MappingProxyType(sources),
        missing=target.missing + tuple(bad),
        table_setting=target.table_setting,
    )


def build_write_config(settings: Any) -> WriteConfig:
    """Resolve every write target from `settings`. Never raises: a target
    that is not configured raises writeback_not_configured when it is used,
    so one missing table never blocks the others.

    Every target is a synced COPY in the RenPhil Hub base (2-way plan §5.8,
    D3): the cluster and program targets default to the base and tables the
    sync reads (RENPHIL_HUB_BASE_ID, AIRTABLE_SYNC_CLUSTERS_TABLE /
    AIRTABLE_SYNC_PROGRAMS_TABLE), never to the Fund & Program Tracker base
    (COPY-ONLY rule). The AIRTABLE_SYNC_WRITE_* overrides stay, for the test
    base."""
    clusters = _target(
        settings,
        name="clusters",
        label="Cluster (RenPhil Hub copy)",
        switch=SWITCH_SCOPES,
        base=("AIRTABLE_SYNC_WRITE_CLUSTERS_BASE", "RENPHIL_HUB_BASE_ID"),
        table=("AIRTABLE_SYNC_WRITE_CLUSTERS_TABLE", "AIRTABLE_SYNC_CLUSTERS_TABLE"),
        fields={
            "record_id": ("AIRTABLE_SYNC_WRITE_CLUSTERS_RECORD_ID_FIELD", "AIRTABLE_SYNC_CLUSTERS_RECORD_ID_FIELD"),
            "name": ("AIRTABLE_SYNC_WRITE_CLUSTERS_NAME_FIELD", "AIRTABLE_SYNC_CLUSTERS_NAME_FIELD"),
            # Optional (2W-5, §5.8): written only on a create, and only when set.
            "origin": (ORIGIN_SETTINGS["clusters"],),
        },
    )
    programs = _target(
        settings,
        name="programs",
        label="Public incl. Finance Dashboard (RenPhil Hub copy)",
        switch=SWITCH_SCOPES,
        base=("AIRTABLE_SYNC_WRITE_PROGRAMS_BASE", "RENPHIL_HUB_BASE_ID"),
        table=("AIRTABLE_SYNC_WRITE_PROGRAMS_TABLE", "AIRTABLE_SYNC_PROGRAMS_TABLE"),
        fields={
            "record_id": ("AIRTABLE_SYNC_WRITE_PROGRAMS_RECORD_ID_FIELD", "AIRTABLE_SYNC_PROGRAMS_RECORD_ID_FIELD"),
            "name": ("AIRTABLE_SYNC_WRITE_PROGRAMS_NAME_FIELD", "AIRTABLE_SYNC_PROGRAMS_NAME_FIELD"),
            # 2W-5 (§5.6.3): a program is created only once this is set.
            "origin": (ORIGIN_SETTINGS["programs"],),
            # 2W-6 (§5.6.4): read live, never written. The original link's
            # ids, what the sync reads (the stale check and the full list).
            "cluster_record_ids": (
                "AIRTABLE_SYNC_WRITE_PROGRAMS_CLUSTER_RECORD_ID_FIELD",
                "AIRTABLE_SYNC_PROGRAMS_CLUSTER_RECORD_ID_FIELD",
            ),
            # 2W-6 (§5.8 "The bridge"): the only cluster-link cell written.
            "cluster_bridge": (CLUSTER_BRIDGE_SETTING,),
        },
        defaults={"cluster_bridge": DEFAULT_CLUSTER_BRIDGE_FIELD},
    )
    program_roles = _target(
        settings,
        name="program_roles",
        label="Program Roles",
        switch=SWITCH_PROGRAM_ROLES,
        base=("AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_BASE", "RENPHIL_HUB_BASE_ID"),
        table=("AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_TABLE", "AIRTABLE_SYNC_PROGRAM_ROLES_TABLE"),
        fields={
            "employee_record_id": (
                "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_EMPLOYEE_RECORD_ID_FIELD",
                "AIRTABLE_SYNC_PROGRAM_ROLES_EMPLOYEE_RECORD_ID_FIELD",
            ),
            "program_record_id": (
                "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_PROGRAM_RECORD_ID_FIELD",
                "AIRTABLE_SYNC_PROGRAM_ROLES_PROGRAM_RECORD_ID_FIELD",
            ),
            "designation": (
                "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_DESIGNATION_FIELD",
                "AIRTABLE_SYNC_PROGRAM_ROLES_DESIGNATION_FIELD",
            ),
            # 2W-8 (§5.7.5): what a new row (or a move) writes instead of the pair key.
            "employee_bridge": (EMPLOYEE_BRIDGE_SETTING,),
            "program_bridge": (PROGRAM_BRIDGE_SETTING,),
        },
        defaults={"employee_bridge": DEFAULT_EMPLOYEE_BRIDGE_FIELD, "program_bridge": DEFAULT_PROGRAM_BRIDGE_FIELD},
    )
    api_key, _ = _first(settings, "AIRTABLE_SYNC_WRITE_API_KEY", "AIRTABLE_API_KEY")
    return WriteConfig(
        api_key=api_key,
        clusters=clusters,
        programs=programs,
        users=_users_target(settings),
        program_roles=program_roles,
        origin_hub_value=origin_hub_value(settings),
        bridge_separator=bridge_separator(settings),
        bridge_clear_value=bridge_clear_value(settings),
        move_by_update=move_by_update(settings),
    )


# ---------------------------------------------------------
# Locating a row: formulas
# ---------------------------------------------------------


def check_record_id(value: Any) -> str:
    """The record id, trimmed, or invalid_value. Checked before it goes into
    any formula."""
    text = str(value).strip() if value is not None else ""
    if not _RECORD_ID.match(text):
        raise AirtableSyncError(INVALID_VALUE, f"{text[:40]!r} is not an Airtable record id.")
    return text


def formula_string(value: str) -> str:
    """`value` as a single-quoted Airtable formula string literal."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f"'{escaped}'"


def formula_field(name: str) -> str:
    """`{name}`. A field name holding a brace can't be referenced safely."""
    if "{" in name or "}" in name:
        raise AirtableSyncError(
            WRITEBACK_NOT_CONFIGURED, f"The Airtable field name {name!r} holds a brace, which a formula can't name."
        )
    return "{" + name + "}"


@dataclass(frozen=True)
class Locator:
    """How a row is found. Build with the class methods; `formula(target)`
    is the filterByFormula text for that target's field names."""

    kind: str  # record_id / pair / bridge_pair / email / name
    values: tuple[str, ...]

    @classmethod
    def record_id(cls, record_id: str) -> Locator:
        """The row whose "Record ID" column equals the id."""
        return cls("record_id", (check_record_id(record_id),))

    @classmethod
    def pair(cls, employee_record_id: str, program_record_id: str) -> Locator:
        """The Program Roles row of one (employee, program) pair."""
        return cls("pair", (check_record_id(employee_record_id), check_record_id(program_record_id)))

    @classmethod
    def bridge_pair(cls, employee_record_id: str, program_record_id: str) -> Locator:
        """Program Roles rows whose two BRIDGE fields still hold the pair: a
        row created earlier whose pair key the automation hasn't filled yet
        (§5.7.5). Trimmed."""
        return cls("bridge_pair", (check_record_id(employee_record_id), check_record_id(program_record_id)))

    @classmethod
    def email(cls, address: str) -> Locator:
        """Users rows whose Work Email or Alias Email is the address
        (trimmed, case-insensitive)."""
        text = (address or "").strip().lower()
        if not text:
            raise AirtableSyncError(INVALID_VALUE, "An email address is needed to look a person up.")
        return cls("email", (text,))

    @classmethod
    def name(cls, name: str) -> Locator:
        """Rows whose Name is `name` (trimmed, case-insensitive): the
        duplicate check before a scope is created."""
        text = (name or "").strip()
        if not text:
            raise AirtableSyncError(INVALID_VALUE, "A name is needed to look a row up.")
        return cls("name", (text,))

    def formula(self, target: WriteTarget) -> str:
        if self.kind == "record_id":
            return f"{formula_field(target.field_name('record_id'))} = {formula_string(self.values[0])}"
        if self.kind == "pair":
            employee = formula_field(target.field_name("employee_record_id"))
            program = formula_field(target.field_name("program_record_id"))
            return (
                f"AND({employee} = {formula_string(self.values[0])}, "
                f"{program} = {formula_string(self.values[1])})"
            )
        if self.kind == "bridge_pair":
            employee = formula_field(target.field_name("employee_bridge"))
            program = formula_field(target.field_name("program_bridge"))
            return (
                f"AND(TRIM({employee} & '') = {formula_string(self.values[0])}, "
                f"TRIM({program} & '') = {formula_string(self.values[1])})"
            )
        if self.kind == "email":
            value = formula_string(self.values[0])
            work = formula_field(target.field_name("work_email"))
            alias = formula_field(target.field_name("alias_email"))
            return f"OR(LOWER(TRIM({work} & '')) = {value}, LOWER(TRIM({alias} & '')) = {value})"
        if self.kind == "name":
            name_field = formula_field(target.field_name("name"))
            return f"LOWER(TRIM({name_field} & '')) = {formula_string(self.values[0].lower())}"
        raise ValueError(f"unknown locator kind {self.kind!r}")

    def describe(self) -> str:
        if self.kind == "pair":
            return f"employee {self.values[0]} on program {self.values[1]}"
        if self.kind == "bridge_pair":
            return f"employee {self.values[0]} on program {self.values[1]} (in the bridge fields)"
        return f"{self.kind.replace('_', ' ')} {self.values[0]}"


# ---------------------------------------------------------
# Results
# ---------------------------------------------------------

WRITTEN = "written"
SIMULATED = "simulated"
UNCHANGED = "unchanged"  # an id-list cell that already holds exactly that


@dataclass(frozen=True)
class LocatedRow:
    """A row found by a filtered list call. `fields` is its live content,
    by Airtable field name (Airtable leaves empty cells out)."""

    row_id: str
    fields: Mapping[str, Any]

    def value(self, target: WriteTarget, logical: str) -> Any:
        return self.fields.get(target.field_name(logical))


@dataclass(frozen=True)
class WriteResult:
    """What one operation did. `before` is the row's live fields (None for a
    create); `sent` is what was (or would have been) sent, by Airtable field
    name; `row_id` is None for a simulated create."""

    operation: str  # update / create / delete / set_id_list
    target: str
    row_id: str | None
    before: Mapping[str, Any] | None
    sent: Mapping[str, Any]
    status: str  # written / simulated / unchanged

    @property
    def written(self) -> bool:
        return self.status == WRITTEN

    @property
    def simulated(self) -> bool:
        return self.status == SIMULATED


# ---------------------------------------------------------
# Converting a Hub value to a cell (§5.9)
# ---------------------------------------------------------

TEXT_TYPES = frozenset({"singleLineText", "multilineText", "email", "url", "phoneNumber", "richText"})
COMPUTED_TYPES = frozenset(
    {
        "formula", "rollup", "multipleLookupValues", "lookup", "count", "autoNumber",
        "createdTime", "lastModifiedTime", "createdBy", "lastModifiedBy", "button",
        "externalSyncSource", "aiText", "manualSort",
    }
)


def _choice(info: FieldInfo, value: str) -> str:
    """Airtable's spelling of the choice equal to `value` (exactly, else
    case-insensitively), or invalid_option."""
    if value in info.choices:
        return value
    folded = [c for c in info.choices if c.casefold() == value.casefold()]
    if len(folded) == 1:
        return folded[0]
    raise AirtableSyncError(
        INVALID_OPTION,
        f"{value!r} is not an option of the Airtable field {info.name!r}.",
        field=info.name,
        value=value,
    )


def convert_value(info: FieldInfo, value: Any) -> Any:
    """The cell to send for a Hub value, by the field's live type. None
    (or blank text) clears a text, date, select or link cell."""
    kind = info.type
    if kind in COMPUTED_TYPES:
        raise AirtableSyncError(
            FIELD_NOT_WRITABLE, f"The Airtable field {info.name!r} is computed ({kind}) and can't be written.",
            field=info.name,
        )
    if kind in TEXT_TYPES:
        return normalize.text(value)
    if kind == "checkbox":
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        raise AirtableSyncError(INVALID_VALUE, f"The checkbox {info.name!r} needs true or false.", field=info.name)
    if kind == "date":
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        text = normalize.iso_date(value)
        try:
            date.fromisoformat(text or "")
        except ValueError:
            raise AirtableSyncError(INVALID_VALUE, f"{value!r} is not a date for {info.name!r}.", field=info.name) from None
        return text
    if kind == "dateTime":
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        text = normalize.iso_datetime(value)
        try:
            datetime.fromisoformat((text or "").replace("Z", "+00:00"))
        except ValueError:
            raise AirtableSyncError(
                INVALID_VALUE, f"{value!r} is not a date and time for {info.name!r}.", field=info.name
            ) from None
        return text
    if kind == "singleSelect":
        text = normalize.text(value)
        return None if text is None else _choice(info, text)
    if kind == "multipleSelects":
        if value is None:
            parts: list[str] = []
        elif isinstance(value, str):
            parts = [p.strip() for p in value.split(",") if p.strip()]
        else:
            parts = normalize.multi(value)
        return [_choice(info, p) for p in dict.fromkeys(parts)]
    if kind == "multipleRecordLinks":
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        return [check_record_id(v) for v in dict.fromkeys(value)]
    raise AirtableSyncError(
        FIELD_NOT_WRITABLE, f"The Airtable field {info.name!r} is a {kind} field, which the Hub does not write.",
        field=info.name,
    )


# ---------------------------------------------------------
# The writer
# ---------------------------------------------------------


def _scrub(message: str, secret: str | None) -> str:
    return message.replace(secret, "***") if secret else message


class AirtableWriter:
    """Every write operation, on one config and one sink. The schema of each
    table is read once per writer and cached: make one writer per request
    or per job. With no sink given, the production sink is made on first use
    (writeback_not_configured when no token is set)."""

    def __init__(self, config: WriteConfig, sink: AirtableSink | None = None) -> None:
        self.config = config
        self._sink = sink
        self._schemas: dict[TableRef, dict[str, FieldInfo]] = {}

    # -- plumbing ------------------------------------------------------

    @property
    def sink(self) -> AirtableSink:
        if self._sink is None:
            self._sink = PyairtableSink(self.config.require_token())
        return self._sink

    def _call(self, target: WriteTarget, what: str, fn: Callable[[], Any]) -> Any:
        """Run one sink call; turn a failure into a short AirtableSyncError.
        Neither the log line nor the message carries the token."""
        secret = self.config.api_key
        try:
            return fn()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            logger.warning(
                "Airtable write-back: %s on %s (%s) failed: %s",
                what, target.label, target.table_id, _scrub(str(exc), secret),
            )
            if status in (401, 403):
                raise AirtableSyncError(
                    AIRTABLE_TOKEN_REFUSED,
                    f"Airtable refused the token (HTTP {status}) while {what} the {target.label} table.",
                    status=status, target=target.name,
                ) from None
            raise AirtableSyncError(
                AIRTABLE_WRITE_FAILED,
                f"Airtable answered HTTP {status or '?'} while {what} the {target.label} table.",
                status=status, target=target.name,
            ) from None
        except requests.RequestException as exc:
            logger.warning(
                "Airtable write-back: %s on %s (%s) failed: %s",
                what, target.label, target.table_id, _scrub(repr(exc), secret),
            )
            raise AirtableSyncError(
                AIRTABLE_UNREACHABLE,
                f"Could not reach Airtable ({type(exc).__name__}) while {what} the {target.label} table.",
                target=target.name,
            ) from None

    def schema(self, target: WriteTarget) -> dict[str, FieldInfo]:
        """The table's live fields, read once per writer."""
        ref = target.ref
        if ref not in self._schemas:
            try:
                self._schemas[ref] = self._call(target, "reading the schema of", lambda: self.sink.field_schema(ref))
            except KeyError:
                raise AirtableSyncError(
                    WRITEBACK_NOT_CONFIGURED,
                    f"The {target.label} table ({target.table_id}, {target.table_setting}) is not in the Airtable "
                    f"base {target.base_id}.",
                    target=target.name,
                    missing=[target.table_setting],
                ) from None
        return self._schemas[ref]

    def field_info(self, target: WriteTarget, airtable_name: str, setting: str | None = None) -> FieldInfo:
        info = self.schema(target).get(airtable_name)
        if info is None:
            where = f" ({setting})" if setting else ""
            raise AirtableSyncError(
                AIRTABLE_FIELD_MISSING,
                f"The field {airtable_name!r}{where} is not in the Airtable {target.label} table.",
                field=airtable_name, target=target.name,
            )
        return info

    def convert(
        self, target: WriteTarget, values: Mapping[str, Any], extra_fields: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Hub values (by logical name), plus fixed cells by Airtable name,
        converted into the cells to send (by Airtable name)."""
        cells: dict[str, Any] = {}
        for logical, value in values.items():
            airtable_name = target.field_name(logical)
            info = self.field_info(target, airtable_name, target.field_settings.get(logical))
            cells[airtable_name] = convert_value(info, value)
        for airtable_name, value in (extra_fields or {}).items():
            cells[airtable_name] = convert_value(self.field_info(target, airtable_name), value)
        return cells

    # -- reading -------------------------------------------------------

    def find(self, target: WriteTarget, locator: Locator) -> list[LocatedRow]:
        """Every row matching the locator: a filtered list call on the
        target's own table (never a get-by-id)."""
        formula = locator.formula(target)
        ref = target.ref
        rows = self._call(target, "searching", lambda: self.sink.find(ref, formula))
        return [LocatedRow(r["id"], MappingProxyType(dict(r.get("fields") or {}))) for r in rows or []]

    def locate(self, target: WriteTarget, locator: Locator) -> LocatedRow:
        """The ONE row matching the locator, with its live fields."""
        rows = self.find(target, locator)
        if not rows:
            raise AirtableSyncError(
                AIRTABLE_RECORD_NOT_FOUND,
                f"No row in the Airtable {target.label} table for {locator.describe()}.",
                target=target.name,
            )
        if len(rows) > 1:
            raise AirtableSyncError(
                AIRTABLE_RECORD_AMBIGUOUS,
                f"{len(rows)} rows in the Airtable {target.label} table match {locator.describe()}. "
                "Exactly one is needed.",
                target=target.name, row_ids=[r.row_id for r in rows],
            )
        return rows[0]

    def require_absent(self, target: WriteTarget, locator: Locator) -> None:
        rows = self.find(target, locator)
        if rows:
            raise AirtableSyncError(
                AIRTABLE_RECORD_EXISTS,
                f"The Airtable {target.label} table already has a row for {locator.describe()}.",
                target=target.name, row_ids=[r.row_id for r in rows],
            )

    # -- writing -------------------------------------------------------

    def update(self, target: WriteTarget, locator: Locator, values: Mapping[str, Any]) -> WriteResult:
        """Change one or more cells (by logical name) on the ONE located row."""
        if not values:
            raise ValueError("update needs at least one value")
        return self.update_located(target, self.locate(target, locator), values)

    def update_located(self, target: WriteTarget, row: LocatedRow, values: Mapping[str, Any]) -> WriteResult:
        """`update` on a row the caller has already located (and read: an
        Accept Hub click checks the live cells first, §5.4 step 4), so a
        click costs one find and one write."""
        if not values:
            raise ValueError("update needs at least one value")
        cells = self.convert(target, values)
        if target.live:
            self._call(target, "updating", lambda: self.sink.update(target.ref, row.row_id, cells))
        return WriteResult("update", target.name, row.row_id, row.fields, MappingProxyType(cells),
                           WRITTEN if target.live else SIMULATED)

    def create(
        self,
        target: WriteTarget,
        values: Mapping[str, Any],
        *,
        absent: Locator | Iterable[Locator],
        extra_fields: Mapping[str, Any] | None = None,
    ) -> WriteResult:
        """Create a row after checking that no row matches `absent` (one or
        several locators: e.g. a name, an email, a pair)."""
        locators = [absent] if isinstance(absent, Locator) else list(absent)
        if not locators:
            raise ValueError("create needs at least one locator to check")
        for locator in locators:
            self.require_absent(target, locator)
        cells = self.convert(target, values, extra_fields)
        row_id = None
        if target.live:
            created = self._call(target, "creating a row in", lambda: self.sink.create(target.ref, cells))
            row_id = (created or {}).get("id")
        return WriteResult("create", target.name, row_id, None, MappingProxyType(cells),
                           WRITTEN if target.live else SIMULATED)

    def create_program_role(self, employee_record_id: str, program_record_id: str, designation: str) -> WriteResult:
        """A new Program Roles row (§5.7.5, D18, D29): the two bridges (the
        ORIGINAL person and program ids) and the Designation. The pair key
        ("Employee Record ID" / "Original Program Record ID") comes from the
        link the automation sets and is NEVER written. Refused
        (airtable_record_exists) when a row has the pair key, or when one's
        bridges still hold the pair (an earlier create in transit)."""
        employee, program = check_record_id(employee_record_id), check_record_id(program_record_id)
        target = self.config.program_roles
        target.require("employee_record_id", "program_record_id", "designation", "employee_bridge", "program_bridge")
        bridges = dict(
            self.bridge_cell(target, field, [rid])
            for field, rid in (("employee_bridge", employee), ("program_bridge", program))
        )
        return self.create(
            target,
            {"designation": designation},
            absent=[Locator.pair(employee, program), Locator.bridge_pair(employee, program)],
            extra_fields=bridges,
        )

    @staticmethod
    def _refuse_delete(target: WriteTarget) -> None:
        """D30: deletes only in the Program Roles copy, refused before any call."""
        if target.name not in DELETABLE_TARGETS:
            raise AirtableSyncError(
                DELETE_NOT_ALLOWED,
                f"Rows are never deleted in the Airtable {target.label} table: a row deleted in a synced copy is "
                "deleted in the original too.",
                target=target.name,
            )

    def delete(self, target: WriteTarget, locator: Locator) -> WriteResult:
        """Delete the ONE located row (Program Roles only, D30)."""
        self._refuse_delete(target)
        return self.delete_located(target, self.locate(target, locator))

    def delete_located(self, target: WriteTarget, row: LocatedRow) -> WriteResult:
        """`delete` on a row the caller has already located and read (an
        Accept Hub click checks the live cells first, §5.4 step 4). `before`
        holds the row's fields, for the log."""
        self._refuse_delete(target)
        if target.live:
            self._call(target, "deleting a row in", lambda: self.sink.delete(target.ref, row.row_id))
        return WriteResult("delete", target.name, row.row_id, row.fields, MappingProxyType({}),
                           WRITTEN if target.live else SIMULATED)

    def set_id_list(self, target: WriteTarget, locator: Locator, field: str, ids: Iterable[str]) -> WriteResult:
        """Write a list of record ids into ONE text cell (a bridge, §5.8) of
        the ONE located row. The ids are checked before any call."""
        ids = [check_record_id(i) for i in ids]
        return self.set_id_list_located(target, self.locate(target, locator), field, ids)

    def id_list_text(self, ids: Iterable[str]) -> str:
        """What `set_id_list` writes for these ids: checked, repeats dropped,
        order kept, joined with the separator; an empty list is the clear
        word (D27: an empty bridge does nothing)."""
        checked = list(dict.fromkeys(check_record_id(i) for i in ids))
        return self.config.bridge_separator.join(checked) if checked else self.config.bridge_clear_value

    def bridge_cell(self, target: WriteTarget, field: str, ids: Iterable[str]) -> tuple[str, str]:
        """(Airtable field name, text) for an id list in a bridge cell: the
        field must be a plain text field (else field_not_writable), the text
        is `id_list_text`. Also used by a create that fills a bridge (D29)."""
        text_value = self.id_list_text(ids)
        airtable_name = target.field_name(field)
        info = self.field_info(target, airtable_name, target.field_settings.get(field))
        if info.type not in BRIDGE_TEXT_TYPES:
            raise AirtableSyncError(
                FIELD_NOT_WRITABLE,
                f"The Airtable field {airtable_name!r} is a {info.type} field; a list of record ids is written "
                "only to a text field.",
                field=airtable_name,
            )
        return airtable_name, text_value

    def set_id_list_located(self, target: WriteTarget, row: LocatedRow, field: str, ids: Iterable[str]) -> WriteResult:
        """`set_id_list` on a row the caller has already located and read (an
        Accept Hub click checks the live cells first, §5.4 step 4). Written
        as text in one update (`id_list_text`: an empty list is the clear
        word, never an empty cell); `unchanged` (no write) when the cell
        already holds exactly that text. The field must be a plain text
        field, anything else is field_not_writable."""
        airtable_name, new_text = self.bridge_cell(target, field, ids)
        current = row.fields.get(airtable_name)
        current_text = (str(current).strip() or None) if current is not None else None
        cells = {airtable_name: new_text}
        if current_text == new_text:
            return WriteResult("set_id_list", target.name, row.row_id, row.fields, MappingProxyType(cells), UNCHANGED)
        if target.live:
            self._call(target, "updating", lambda: self.sink.update(target.ref, row.row_id, cells))
        return WriteResult("set_id_list", target.name, row.row_id, row.fields, MappingProxyType(cells),
                           WRITTEN if target.live else SIMULATED)


__all__ = [
    "AIRTABLE_FIELD_MISSING",
    "AIRTABLE_RECORD_AMBIGUOUS",
    "AIRTABLE_RECORD_EXISTS",
    "AIRTABLE_RECORD_NOT_FOUND",
    "AIRTABLE_TOKEN_REFUSED",
    "AIRTABLE_UNREACHABLE",
    "AIRTABLE_WRITE_FAILED",
    "AirtableSink",
    "AirtableWriter",
    "CREATE_RETRY",
    "FIELD_NOT_WRITABLE",
    "FieldInfo",
    "GENERAL_FAILURE_CODES",
    "INVALID_OPTION",
    "INVALID_VALUE",
    "LocatedRow",
    "Locator",
    "PyairtableSink",
    "SAFE_RETRY",
    "SWITCHES",
    "TableRef",
    "WRITEBACK_NOT_CONFIGURED",
    "WRITE_REQUEST_TIMEOUT",
    "WriteConfig",
    "WriteResult",
    "WriteTarget",
    "build_write_config",
    "check_record_id",
    "convert_value",
    "formula_string",
    "is_general_failure",
    "is_live",
    "middleware_writes_on",
    "simulated_reason",
    "simulated_reasons",
    "write_modes",
]
