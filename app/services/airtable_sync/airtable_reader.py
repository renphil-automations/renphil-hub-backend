"""Read-only Airtable access for the sync.

The sync is one-way (Airtable → Hub): nothing in this module, or anywhere in
the sync, may write to Airtable. Reads go through `pyairtable` with the
backend's `AIRTABLE_API_KEY`; the key is never logged.

Two readers:
  - `designation_choices()`: the mapping endpoint's live Designation list.
  - `read_snapshot()`: a run's read of all four tables (plan v2 §5, R2; v1
    plan §4). Every field is read BY NAME from settings; the schema is checked
    first, so a renamed Airtable field fails the run loudly, naming it, before
    a single record is fetched or anything is written.

Two sources (AI Docs/plan_airtable_middleware_2026-12-10.md §3), chosen by
`AIRTABLE_SYNC_SOURCE`: `airtable` reads the synced copies directly with
pyairtable (until the cutover); `middleware` reads the original tables
through the colleague's middleware (`middleware_source.py`), with field
KEYS from `MIDDLEWARE_FIELDS`. The middleware has no schema call, so in that
mode the snapshot itself is checked (§3.9): a required field empty in every
record fails the run, an optional one is treated as not read.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

import requests
from pyairtable import Api
from pyairtable import retry_strategy as _pyairtable_retry_strategy

from app.config import get_settings
from app.services.airtable_sync import normalize
from app.services.airtable_sync import r2 as r2_store

logger = logging.getLogger(__name__)

# Same widened forcelist as the widget path (airtable_service.py
# _WIDGET_RETRY_STRATEGY): pyairtable's default retries only 429, so one
# transient 5xx would fail a whole run.
_SYNC_RETRY_STRATEGY = _pyairtable_retry_strategy(status_forcelist=(429, 500, 502, 503, 504))
# (connect, read) seconds per request, so a stalled Airtable can't hang the
# run's thread forever. A page of 100 records is well under this.
_REQUEST_TIMEOUT = (10, 60)


def _with_timeout(api: Api, timeout: tuple[float, float] = _REQUEST_TIMEOUT) -> Api:
    """Make `api` really use a timeout. pyairtable 3.4.0 stores
    `Api(timeout=...)` but never passes it on: its `request` calls
    `session.request` without one, so a stalled Airtable would hang the
    caller's thread for good. The session gets a default here instead; a
    timeout passed explicitly still wins. It applies per attempt, so the
    retry strategy can multiply it."""
    send = api.session.request

    def request(method: Any = None, url: Any = None, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", timeout)
        return send(method=method, url=url, **kwargs)

    api.session.request = request  # type: ignore[method-assign]
    return api


class AirtableSyncConfigError(Exception):
    """A setting the sync needs is missing. The message names it."""


class AirtableReadError(Exception):
    """Airtable could not be read as configured: a required field is missing
    from its table, or the API answered with an error. The message is short,
    names the field or HTTP status, and never contains the access token."""


class FieldsNotAllowedError(AirtableReadError):
    """The middleware refused field(s) the Hub asked for (a 403
    `FIELDS_NOT_ALLOWED`). `fields` are the refused keys among those asked.
    `read_snapshot` reads the table once more without them when they are all
    optional; a required one fails the run."""

    def __init__(self, message: str, fields: list[str]) -> None:
        super().__init__(message)
        self.fields = list(fields)


def _require(name: str) -> str:
    value = getattr(get_settings(), name, None)
    if not value or not str(value).strip():
        raise AirtableSyncConfigError(f"{name} is not set")
    return str(value).strip()


def designation_choices() -> list[str]:
    """The choices of the Program Roles "Designation" single select, read live
    from the table schema, in Airtable's order. Listing the CHOICES rather than
    the values in use means a Designation can be mapped before anyone has it
    (plan v2 §3.4 A2: "Studio Designate" has 0 rows today).

    Raises AirtableSyncConfigError if a setting is missing, LookupError if the
    field is not in the table (renamed in Airtable), and lets pyairtable's
    HTTP errors propagate; the caller turns all of these into a message.
    """
    base_id = _require("RENPHIL_HUB_BASE_ID")
    table_id = _require("AIRTABLE_SYNC_PROGRAM_ROLES_TABLE")
    field_name = _require("AIRTABLE_SYNC_PROGRAM_ROLES_DESIGNATION_FIELD")

    api = _with_timeout(Api(_require("AIRTABLE_API_KEY")))
    table_schema = api.base(base_id).schema().table(table_id)
    for field in table_schema.fields:
        if field.name == field_name:
            options = getattr(field, "options", None)
            choices = getattr(options, "choices", None) or []
            return [c.name.strip() for c in choices if (c.name or "").strip()]
    raise LookupError(f"Field {field_name!r} is not in the Program Roles table {table_id}")


# ---------------------------------------------------------
# The run's snapshot: what is read, by which setting
# ---------------------------------------------------------


@dataclass(frozen=True)
class FieldSpec:
    """One Airtable field the sync reads. `name` is the logical name the
    steps use; `setting` the config key holding the Airtable field name;
    `kind` picks the normalizer (normalize.NORMALIZERS). `fallback` is a
    second setting read when `setting` is blank (a shared USERS_* setting
    the sync has its own name for)."""

    name: str
    setting: str
    kind: str = "text"
    fallback: str | None = None


@dataclass(frozen=True)
class TableSpec:
    """One table. `required` fields must be configured AND present in the
    Airtable schema, or the run fails before any write. `optional` fields
    (the HR fields, until phase 6 confirms them with the colleague, E-1) are
    read when present; the ones missing are reported in the run summary."""

    entity: str  # the snapshot attribute: clusters / programs / users / program_roles
    label: str  # for messages: the table's Airtable name
    table_setting: str
    required: tuple[FieldSpec, ...]
    optional: tuple[FieldSpec, ...] = ()


# Every table has a `record_id` field: the copied "Record ID"/"Record Id"
# COLUMN, which is the sync's key (v1 K1). Never the API id, which differs
# between synced copies of a table.
CLUSTERS = TableSpec(
    entity="clusters",
    label="Cluster",
    table_setting="AIRTABLE_SYNC_CLUSTERS_TABLE",
    required=(
        FieldSpec("record_id", "AIRTABLE_SYNC_CLUSTERS_RECORD_ID_FIELD"),
        FieldSpec("name", "AIRTABLE_SYNC_CLUSTERS_NAME_FIELD"),
    ),
)
PROGRAMS = TableSpec(
    entity="programs",
    label="Public incl. Finance Dashboard",
    table_setting="AIRTABLE_SYNC_PROGRAMS_TABLE",
    required=(
        FieldSpec("record_id", "AIRTABLE_SYNC_PROGRAMS_RECORD_ID_FIELD"),
        FieldSpec("name", "AIRTABLE_SYNC_PROGRAMS_NAME_FIELD"),
        # Text, comma-separated cluster "Record Id" values: what the sync
        # reads (plan v2 §2). The link is read only for the mismatch log.
        FieldSpec("cluster_record_ids", "AIRTABLE_SYNC_PROGRAMS_CLUSTER_RECORD_ID_FIELD", "id_list"),
        FieldSpec("cluster_links", "AIRTABLE_SYNC_PROGRAMS_CLUSTER_LINK_FIELD", "links"),
    ),
)
USERS = TableSpec(
    entity="users",
    label="Users",
    table_setting="USERS_TABLE",
    required=(
        FieldSpec("record_id", "AIRTABLE_SYNC_USERS_RECORD_ID_FIELD"),
        FieldSpec("name", "USERS_NAME_FIELD"),
        FieldSpec("work_email", "USERS_WORK_EMAIL_FIELD", "email"),
        FieldSpec("alias_email", "USERS_ALIAS_EMAIL_FIELD", "email"),
    ),
    # v1 plan §6.1 (the draft, confirmed by the owner 2026-10-23, E-1).
    # Department and Program are HR fields only since plan v2 §3.2. Which of
    # these the sync merges, and how, is hr_fields.HR_FIELDS; `is_fellow` is
    # derived from Employment Type there (owner, 2026-10-23), so its own
    # setting stays blank.
    optional=(
        FieldSpec("first_name", "USERS_FIRST_NAME_FIELD"),
        FieldSpec("last_name", "USERS_LAST_NAME_FIELD"),
        FieldSpec("employment_type", "USERS_EMPLOYMENT_TYPE_FIELD", "multi"),
        FieldSpec("for_website", "USERS_FOR_WEBSITE_FIELD"),
        FieldSpec("status", "USERS_STATUS_FIELD"),
        FieldSpec("is_fellow", "AIRTABLE_SYNC_USERS_IS_FELLOW_FIELD", "checkbox"),
        FieldSpec("department", "USERS_DEPARTMENT_FIELD"),
        FieldSpec("program", "USERS_PROGRAM_FIELD"),
        FieldSpec("start_date", "AIRTABLE_SYNC_USERS_START_DATE_FIELD", "date", fallback="USERS_START_DATE_FIELD"),
        FieldSpec("personal_email", "USERS_PERSONAL_EMAIL_FIELD", "email"),
        FieldSpec("position", "USERS_POSITION_FIELD"),
        FieldSpec("dob", "USERS_DOB_FIELD", "date"),
        FieldSpec("birthday_shoutout_opt_out", "AIRTABLE_SYNC_USERS_BIRTHDAY_OPT_OUT_FIELD", "checkbox"),
        FieldSpec("post_on_website", "AIRTABLE_SYNC_USERS_POST_ON_WEBSITE_FIELD", "checkbox"),
        FieldSpec("headshot", "USERS_HEADSHOT_FIELD", "attachments"),
        FieldSpec("office_location", "AIRTABLE_SYNC_USERS_OFFICE_LOCATION_FIELD", fallback="USERS_OFFICE_LOCATION_FIELD"),
        FieldSpec("home_address", "USERS_HOME_ADDRESS_FIELD"),
        FieldSpec("bio", "USERS_BIO_FIELD"),
        FieldSpec("scope_of_work", "USERS_SCOPE_OF_WORK_FIELD"),
        FieldSpec("new_headshot_bio_to_website", "AIRTABLE_SYNC_USERS_NEW_HEADSHOT_BIO_FIELD"),
        FieldSpec("end_date", "AIRTABLE_SYNC_USERS_END_DATE_FIELD", "date", fallback="USERS_END_DATE_FIELD"),
        FieldSpec(
            "manager_tech_stack_selections",
            "AIRTABLE_SYNC_USERS_TECH_STACK_FIELD",
            "multi",
            fallback="USERS_TECH_STACK_SELECTIONS_FIELD",
        ),
        FieldSpec("add_to_website_date", "AIRTABLE_SYNC_USERS_ADD_TO_WEBSITE_DATE_FIELD", "datetime"),
    ),
)
PROGRAM_ROLES = TableSpec(
    entity="program_roles",
    label="Program Roles",
    table_setting="AIRTABLE_SYNC_PROGRAM_ROLES_TABLE",
    required=(
        # Program Roles has no Record ID column of its own: a row is
        # identified by its (employee, program) pair (plan v2 A1).
        FieldSpec("employee_record_id", "AIRTABLE_SYNC_PROGRAM_ROLES_EMPLOYEE_RECORD_ID_FIELD"),
        FieldSpec("program_record_id", "AIRTABLE_SYNC_PROGRAM_ROLES_PROGRAM_RECORD_ID_FIELD"),
        FieldSpec("designation", "AIRTABLE_SYNC_PROGRAM_ROLES_DESIGNATION_FIELD"),
    ),
)

# In the run order (plan v2 R1).
TABLE_SPECS = (CLUSTERS, PROGRAMS, USERS, PROGRAM_ROLES)


# ---------------------------------------------------------
# The middleware's contract (Hub ↔ Airtable Middleware API Reference,
# 2026-12-07; plan §3.1). Field names are the middleware's, NOT settings:
# the USERS_* settings are shared with airtable_service.py, and a change to
# these names is a contract change on both sides (Q10).
# ---------------------------------------------------------

SOURCE_AIRTABLE = "airtable"
SOURCE_MIDDLEWARE = "middleware"
SOURCES = (SOURCE_AIRTABLE, SOURCE_MIDDLEWARE)

MIDDLEWARE_PATHS = {
    "clusters": "/clusters",
    "programs": "/programs",
    "users": "/users",
    "program_roles": "/program-roles",
}

# Logical name (the TableSpec's) → the middleware's field KEY (owner,
# 2026-12-17: the middleware names fields by fixed keys and maps each key to
# its Airtable field id itself, so a field renamed in Airtable no longer
# reaches the Hub). Only these are requested (`?fields=`): Users holds
# personal data and the Hub asks only for what it stores. `is_fellow` has
# none: it is derived from Employment Type (hr_fields.HR_FIELDS). Four keys
# differ from the Hub's own name: cluster_record_ids, cluster_links,
# birthday_shoutout_opt_out and program_record_id.
MIDDLEWARE_FIELDS: dict[str, dict[str, str]] = {
    "clusters": {
        "record_id": "record_id",
        "name": "name",
    },
    "programs": {
        "record_id": "record_id",
        "name": "name",
        "cluster_record_ids": "cluster_record_id",
        # Assumed to be the link to Clusters (owner, 2026-12-11; Q8 still
        # open). Optional in this mode (MIDDLEWARE_OPTIONAL_EXTRA).
        "cluster_links": "program_cluster",
    },
    "users": {
        "record_id": "record_id",
        "name": "name",
        "work_email": "work_email",
        "alias_email": "alias_email",
        "first_name": "first_name",
        "last_name": "last_name",
        "employment_type": "employment_type",
        "for_website": "for_website",
        "status": "status",
        "department": "department",
        "program": "program",
        "start_date": "start_date",
        "personal_email": "personal_email",
        "position": "position",
        "dob": "dob",
        "birthday_shoutout_opt_out": "birthday_shout_out_opt_out",
        "post_on_website": "post_on_website",
        "headshot": "headshot",
        "office_location": "office_location",
        "home_address": "home_address",
        "bio": "bio",
        "scope_of_work": "scope_of_work",
        "new_headshot_bio_to_website": "new_headshot_bio_to_website",
        "end_date": "end_date",
        "manager_tech_stack_selections": "manager_tech_stack_selections",
        "add_to_website_date": "add_to_website_date",
    },
    "program_roles": {
        "employee_record_id": "employee_record_id",
        "program_record_id": "original_program_record_id",
        "designation": "designation",
    },
}

# The two keys the 2-way write side uses that have no logical name above
# (owner, 2026-12-17: kept out of MIDDLEWARE_FIELDS, which drives the 1-way
# `?fields=` read). The sink's RECORD_ID_FIELD and the writer's ORIGIN_FIELD
# are these.
MIDDLEWARE_RECORD_ID_KEY = "record_id"  # each row's own id, read for the Record ID safety rule
MIDDLEWARE_ORIGIN_KEY = "origin"  # Clusters and Programs: `Hub` on a row the Hub creates (MW5)

# Every key each GET can return, per the middleware's key list: what
# MiddlewareSource.field_names answers (there is no schema call). It only
# catches a mistake in MIDDLEWARE_FIELDS, never a field deleted in Airtable
# or a key the middleware has not mapped (§3.9 does that).
MIDDLEWARE_DOCUMENTED_FIELDS: dict[str, frozenset[str]] = {
    "clusters": frozenset({"record_id", "name", "origin"}),
    # can_we_talk_about_it_publicly: read-only, sent only when ticked (owner,
    # 2026-12-18, middleware docs V3.1). Listed, never requested.
    "programs": frozenset(
        {"record_id", "name", "cluster_record_id", "program_cluster", "origin", "can_we_talk_about_it_publicly"}
    ),
    "users": frozenset(
        {
            "record_id", "name", "work_email", "alias_email", "first_name", "last_name", "employment_type",
            "for_website", "status", "department", "program", "start_date", "personal_email", "position", "dob",
            "birthday_shout_out_opt_out", "post_on_website", "headshot", "office_location", "home_address", "bio",
            "scope_of_work", "new_headshot_bio_to_website", "end_date", "manager_tech_stack_selections",
            "add_to_website_date",
        }
    ),
    "program_roles": frozenset(
        {"record_id", "employee_record_id", "original_program_record_id", "program", "designation"}
    ),
}

# A readable label per key, for messages only (the Airtable field's name as
# it reads today). Never sent to the middleware. Every documented key has
# one (a test checks); middleware_field_label falls back to the key itself.
MIDDLEWARE_FIELD_LABELS: dict[str, str] = {
    "record_id": "Record ID",
    "name": "Name",
    "origin": "Origin",
    "cluster_record_id": "Cluster Record ID",
    "program_cluster": "Program Cluster",
    "can_we_talk_about_it_publicly": "Can we talk about it publicly",
    "work_email": "Work Email",
    "alias_email": "Alias Email",
    "first_name": "First Name",
    "last_name": "Last Name",
    "employment_type": "Employment Type",
    "for_website": "For Website",
    "status": "Status",
    "department": "Department",
    "program": "Program",
    "start_date": "StartDate",
    "personal_email": "Personal Email",
    "position": "Position",
    "dob": "DOB",
    "birthday_shout_out_opt_out": "Birthday Shout-Out Opt-Out",
    "post_on_website": "Post on Website",
    "headshot": "Headshot",
    "office_location": "Office Location",
    "home_address": "Home Address",
    "bio": "Bio",
    "scope_of_work": "ScopeofWork",
    "new_headshot_bio_to_website": "New Headshot/Bio to Website",
    "end_date": "EndDate",
    "manager_tech_stack_selections": "Manager Tech Stack Selections",
    "add_to_website_date": "Add to Website Date",
    "employee_record_id": "Employee Record ID",
    "original_program_record_id": "Original Program Record ID",
    "designation": "Designation",
}


def middleware_field_label(key: str) -> str:
    """The readable label of a middleware key, for messages."""
    return MIDDLEWARE_FIELD_LABELS.get(key, key)


# Required in direct mode, optional through the middleware:
# - cluster_links (plan §3.2, R3): the mismatch log is skipped when it isn't
#   read.
# - alias_email (owner, 2026-12-17, F2): most people have no alias, so a read
#   where nobody has one is real and must not fail the run. Empty in every
#   record = not read (reported in optional_fields_missing): the HR merge
#   skips it, so no Hub alias is cleared, and matching sees no alias.
MIDDLEWARE_OPTIONAL_EXTRA: dict[str, frozenset[str]] = {
    "programs": frozenset({"cluster_links"}),
    "users": frozenset({"alias_email"}),
}


@dataclass(frozen=True)
class ResolvedTable:
    """A TableSpec with its settings looked up: the Airtable table id and,
    per logical field, the Airtable field name."""

    spec: TableSpec
    table_id: str
    required: dict[str, str]  # logical name -> Airtable field name
    optional: dict[str, str]
    unconfigured: tuple[str, ...]  # optional fields whose setting is blank
    # optional logical name -> the setting that supplied it (its `fallback`
    # when its own setting is blank), for messages
    optional_settings: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SyncConfig:
    """Everything a run reads from settings, taken ONCE at its start so the
    whole run sees one configuration (`get_settings()` is not cached).

    In middleware mode `base_id` is blank, `api_key` is the MIDDLEWARE's key
    (so the runner's last-resort scrub uses it, R7) and each table's
    `table_id` is its entity (`users`), which MiddlewareSource maps to a
    path."""

    base_id: str
    api_key: str = field(repr=False)
    tables: tuple[ResolvedTable, ...]
    # Headshots (plan v2 §7): None when any R2 setting is blank, and then the
    # Users step skips the Headshot field with one warning per run.
    r2: r2_store.R2Config | None = None
    source: str = SOURCE_AIRTABLE
    middleware_url: str | None = None

    def table(self, entity: str) -> ResolvedTable:
        return next(t for t in self.tables if t.spec.entity == entity)


def _setting(settings: Any, name: str) -> str | None:
    value = getattr(settings, name, None)
    if value is None or not str(value).strip():
        return None
    return str(value).strip()


def sync_source(settings: Any) -> str:
    """`AIRTABLE_SYNC_SOURCE`, trimmed and lowercased; blank = `airtable`.
    Any other value is a configuration error, never a silent fallback."""
    raw = _setting(settings, "AIRTABLE_SYNC_SOURCE")
    if raw is None:
        return SOURCE_AIRTABLE
    value = raw.lower()
    if value not in SOURCES:
        raise AirtableSyncConfigError(f"AIRTABLE_SYNC_SOURCE must be 'airtable' or 'middleware' (got {raw!r}).")
    return value


# The guard (middleware plan phase C-3, owner 2026-12-18): 2-way needs the
# middleware source, the only path its writes go through. With the direct
# source (or a source setting that can't be read) 2-way is refused on the
# mode switch (switching it OFF is always allowed), named in the status, and
# the writer refuses, so Accept Hub is not offered and a run's additions stop
# once. A run that is already in 2-way keeps running there (its 1-way side
# goes on). Real writes still need AIRTABLE_MIDDLEWARE_WRITES=on and the
# table's own switch (airtable_writer.simulated_reason).
TWO_WAY_SOURCE_CODE = "two_way_source_not_supported"
DIRECT_SOURCE_REFUSAL = "2-way sync is not available while the sync reads Airtable directly."


def two_way_source_problem(settings: Any) -> str | None:
    """Why 2-way can't be used with these settings, or None (the middleware
    source). A source setting that can't be read counts as a problem (fail
    closed)."""
    try:
        source = sync_source(settings)
    except AirtableSyncConfigError as exc:
        return str(exc)
    return None if source == SOURCE_MIDDLEWARE else DIRECT_SOURCE_REFUSAL


def configured_source() -> str:
    """The source the app's settings name now (for the mapping screen)."""
    return sync_source(get_settings())


_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})


def _middleware_url(raw: str) -> str:
    """https:// only; http:// only for localhost (a local fake). No user name
    or password, query or fragment: the client appends the path to this URL,
    and a secret in it would reach the logs (only the API key is scrubbed).
    The URL is never put in a message: only the setting's name is."""
    url = raw.strip().rstrip("/")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        parts, host = None, None
    if parts is not None and (
        parts.username is not None or parts.password is not None or parts.query or parts.fragment or "?" in url or "#" in url
    ):
        raise AirtableSyncConfigError(
            "AIRTABLE_MIDDLEWARE_URL must be the address only: no user name or password, no query (?...) and no "
            "fragment (#...). The key goes in AIRTABLE_MIDDLEWARE_API_KEY."
        )
    ok = parts is not None and bool(host) and (
        parts.scheme == "https" or (parts.scheme == "http" and host in _LOCAL_HOSTS)
    )
    if not ok:
        raise AirtableSyncConfigError(
            "AIRTABLE_MIDDLEWARE_URL must start with https:// (http:// is allowed only for localhost)."
        )
    return url


def _build_middleware_config(settings: Any) -> SyncConfig:
    """Middleware mode (plan §3.1): only the URL and the key are needed; the
    base id, the Airtable key and the table / field settings are not read."""
    missing = [n for n in ("AIRTABLE_MIDDLEWARE_URL", "AIRTABLE_MIDDLEWARE_API_KEY") if _setting(settings, n) is None]
    if missing:
        raise AirtableSyncConfigError(f"Missing setting(s): {', '.join(missing)}")
    url = _middleware_url(_setting(settings, "AIRTABLE_MIDDLEWARE_URL") or "")
    tables = []
    for spec in TABLE_SPECS:
        names = MIDDLEWARE_FIELDS[spec.entity]
        extra = MIDDLEWARE_OPTIONAL_EXTRA.get(spec.entity, frozenset())
        required = {f.name: names[f.name] for f in spec.required if f.name not in extra}
        optional = {f.name: names[f.name] for f in (*spec.required, *spec.optional) if f.name in names and f.name not in required}
        tables.append(ResolvedTable(spec, spec.entity, required, optional, ()))
    return SyncConfig(
        base_id="",
        api_key=_setting(settings, "AIRTABLE_MIDDLEWARE_API_KEY") or "",
        tables=tuple(tables),
        r2=r2_store.R2Config.from_settings(settings),
        source=SOURCE_MIDDLEWARE,
        middleware_url=url,
    )


def build_config(settings: Any) -> SyncConfig:
    """Resolve every TableSpec against `settings`, for the source
    `AIRTABLE_SYNC_SOURCE` names. Raises AirtableSyncConfigError naming
    EVERY missing required setting."""
    if sync_source(settings) == SOURCE_MIDDLEWARE:
        return _build_middleware_config(settings)
    missing: list[str] = []

    def need(name: str) -> str:
        value = _setting(settings, name)
        if value is None:
            missing.append(name)
        return value or ""

    base_id = need("RENPHIL_HUB_BASE_ID")
    api_key = need("AIRTABLE_API_KEY")
    tables = []
    for spec in TABLE_SPECS:
        table_id = need(spec.table_setting)
        required = {f.name: need(f.setting) for f in spec.required}
        optional: dict[str, str] = {}
        optional_settings: dict[str, str] = {}
        for f in spec.optional:
            for setting in (f.setting, f.fallback):
                if setting and (value := _setting(settings, setting)):
                    optional[f.name], optional_settings[f.name] = value, setting
                    break
        unconfigured = tuple(f.setting for f in spec.optional if f.name not in optional)
        tables.append(ResolvedTable(spec, table_id, required, optional, unconfigured, optional_settings))
    if missing:
        raise AirtableSyncConfigError(f"Missing setting(s): {', '.join(missing)}")
    return SyncConfig(base_id=base_id, api_key=api_key, tables=tuple(tables), r2=r2_store.R2Config.from_settings(settings))


class AirtableSource(Protocol):
    """What a run needs from Airtable. Production uses PyairtableSource or
    middleware_source.MiddlewareSource (`make_source`); tests pass a fake
    (Airtable and the middleware are never called from the test suite).

    `table_id` is `ResolvedTable.table_id`: the Airtable table id in direct
    mode, the entity (`clusters`, `programs`, `users`, `program_roles`) in
    middleware mode (owner, 2026-12-11: the existing fakes stay as they
    are)."""

    def field_names(self, table_id: str) -> set[str]:
        """The names of every field in the table's schema."""

    def records(self, table_id: str, field_names: list[str]) -> list[dict]:
        """Every record, as pyairtable returns them: `{"id", "fields"}`, with
        only the named fields (Airtable omits empty cells)."""


def make_source(config: SyncConfig) -> AirtableSource:
    """The production source for `config.source` (the runner's default)."""
    if config.source == SOURCE_MIDDLEWARE:
        from app.services.airtable_sync.middleware_source import MiddlewareSource

        return MiddlewareSource(config)
    return PyairtableSource(config)


class PyairtableSource:
    """Read-only: one schema call for the base, then `table.all()` per
    table. Nothing here writes to Airtable."""

    def __init__(self, config: SyncConfig) -> None:
        self._api = _with_timeout(Api(config.api_key, timeout=_REQUEST_TIMEOUT, retry_strategy=_SYNC_RETRY_STRATEGY))
        self._base_id = config.base_id
        self._schema = None

    def field_names(self, table_id: str) -> set[str]:
        if self._schema is None:
            self._schema = self._api.base(self._base_id).schema()
        return {f.name for f in self._schema.table(table_id).fields}

    def records(self, table_id: str, field_names: list[str]) -> list[dict]:
        return self._api.table(self._base_id, table_id).all(fields=field_names)


@dataclass(frozen=True)
class SnapshotRecord:
    """One Airtable record. `fields` maps the spec's logical names to
    normalized values; every configured field is present (absent cells read
    as blank), so steps never need `.get` defaults."""

    api_id: str
    fields: dict[str, Any]

    @property
    def record_id(self) -> str | None:
        return self.fields.get("record_id")


@dataclass
class Snapshot:
    """All four tables, fully read before anything is written (v1 plan §4
    "snapshot first", v2 R2: every run reads all four, whatever it writes)."""

    clusters: list[SnapshotRecord]
    programs: list[SnapshotRecord]
    users: list[SnapshotRecord]
    program_roles: list[SnapshotRecord]
    # Optional (HR) fields that could not be read: their setting is blank, or
    # the field is not in the table. "<SETTING> (<reason>)".
    optional_fields_missing: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "clusters": len(self.clusters),
            "programs": len(self.programs),
            "users": len(self.users),
            "program_roles": len(self.program_roles),
            "optional_fields_missing": list(self.optional_fields_missing),
        }

    def designations(self) -> list[str]:
        """The distinct Designations on the Program Roles rows (first
        spelling of each, compared trimmed and case-insensitively), sorted.
        Kept in the run summary for the mapping screen's stopgap (plan §3.5,
        A-c): not personal data."""
        seen: dict[str, str] = {}
        for rec in self.program_roles:
            value = (rec.fields.get("designation") or "").strip()
            if value:
                seen.setdefault(value.casefold(), value)
        return sorted(seen.values(), key=str.casefold)


# ---------------------------------------------------------
# Row-count guard (plan §3.9 point 3, A-b: owner 2026-12-11), both sources
# ---------------------------------------------------------

# A table with fewer than this share of the last succeeded run's rows fails
# the run (owner, 2026-12-11: half, as a starting point).
ROW_DROP_FRACTION = 0.5


class RowDropError(AirtableReadError):
    """A table came back empty, or with far fewer rows than the last
    succeeded run read. `drops` is `{entity: {"read": n, "last": m}}`, kept
    on the failed run so the Run Log can offer "Run again and accept the
    drop"."""

    def __init__(self, message: str, drops: dict[str, dict[str, int | None]]) -> None:
        super().__init__(message)
        self.drops = drops


def row_drops(snapshot: Snapshot, previous: dict | None) -> dict[str, dict[str, int | None]]:
    """Per table: empty, or below ROW_DROP_FRACTION of `previous` (the last
    succeeded run's `read` summary; None when there is none)."""
    counts = snapshot.summary()
    out: dict[str, dict[str, int | None]] = {}
    for spec in TABLE_SPECS:
        n = counts[spec.entity]
        last = (previous or {}).get(spec.entity)
        if not isinstance(last, int) or isinstance(last, bool):
            last = None
        if n == 0 or (last is not None and n < last * ROW_DROP_FRACTION):
            out[spec.entity] = {"read": n, "last": last}
    return out


def row_drop_message(drops: dict[str, dict[str, int | None]]) -> str:
    parts = []
    for spec in TABLE_SPECS:
        drop = drops.get(spec.entity)
        if drop is None:
            continue
        if drop["read"] == 0:
            parts.append(f"The {spec.label} table came back with no records.")
        else:
            parts.append(f"{spec.label} returned {drop['read']} records, the last successful run read {drop['last']}.")
    return " ".join(parts)


def _drop_accepted(drop: dict[str, int | None], shown: Any) -> bool:
    """Whether the admin accepted this drop: the failed run they answered
    showed the same table with no more rows than are read now."""
    read = shown.get("read") if isinstance(shown, dict) else None
    return isinstance(read, int) and not isinstance(read, bool) and drop["read"] >= read


def check_row_counts(snapshot: Snapshot, previous: dict | None, *, accepted: dict | None = None) -> dict:
    """Raise RowDropError unless every drop is one the admin accepted.
    `accepted` is the `row_drop` of the failed run they answered with "Run
    again and accept the drop": a table that run did not name, or one that
    now reads FEWER rows than it showed, still fails (the admin never saw
    that). Returns the drops (empty when none), so an accepted one can be
    recorded."""
    drops = row_drops(snapshot, previous)
    if any(not _drop_accepted(drop, (accepted or {}).get(entity)) for entity, drop in drops.items()):
        raise RowDropError(row_drop_message(drops), drops)
    return drops


def _scrub(message: str, secret: str) -> str:
    return message.replace(secret, "***") if secret else message


def _call(config: SyncConfig, table: ResolvedTable, what: str, fn: Callable[[], Any]) -> Any:
    """Run one Airtable call; turn a failure into a short AirtableReadError.
    The full exception goes to the server log; neither carries the token
    (it travels in a header, and is scrubbed anyway)."""
    try:
        return fn()
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        logger.warning(
            "Airtable sync: %s of %s (%s) failed: %s",
            what, table.spec.label, table.table_id, _scrub(str(exc), config.api_key),
        )
        raise AirtableReadError(
            f"Airtable answered HTTP {status} while reading the {what} of the {table.spec.label} table "
            f"({table.table_id})."
        ) from None
    except requests.RequestException as exc:
        logger.warning(
            "Airtable sync: %s of %s (%s) failed: %s",
            what, table.spec.label, table.table_id, _scrub(repr(exc), config.api_key),
        )
        raise AirtableReadError(
            f"Could not reach Airtable ({type(exc).__name__}) while reading the {what} of the "
            f"{table.spec.label} table ({table.table_id})."
        ) from None
    except KeyError:
        # pyairtable's schema lookup raises KeyError for an unknown table id.
        if what != "schema":
            raise
        raise AirtableReadError(
            f"The {table.spec.label} table ({table.table_id}, {table.spec.table_setting}) is not in the "
            f"Airtable base {config.base_id}."
        ) from None


def read_snapshot(source: AirtableSource, config: SyncConfig) -> Snapshot:
    """Read all four tables. First every table's schema is checked: a
    required field missing anywhere fails the whole read (AirtableReadError
    naming every missing field and its setting) before one record is
    fetched. Then every table is read in full.

    Middleware mode (plan §3.9): the "schema" is the middleware's documented
    field list, so the record check is the real one. A required field empty
    in every record of a non-empty table fails the read; an optional one is
    left out (not read, reported in `optional_fields_missing`), so the HR
    merge skips it instead of blanking it for everyone."""
    middleware = config.source == SOURCE_MIDDLEWARE
    present: dict[str, set[str]] = {}
    problems: list[str] = []
    for table in config.tables:
        names = _call(config, table, "schema", lambda t=table: source.field_names(t.table_id))
        present[table.spec.entity] = names
        for logical, airtable_name in table.required.items():
            if airtable_name not in names:
                if middleware:
                    problems.append(f"{airtable_name!r} in {table.spec.label}")
                    continue
                setting = next(f.setting for f in table.spec.required if f.name == logical)
                problems.append(f"{airtable_name!r} ({setting}) in {table.spec.label}")
    if problems and middleware:
        raise AirtableReadError(
            "MIDDLEWARE_FIELDS names key(s) the middleware does not list: " + "; ".join(problems) + "."
        )
    if problems:
        raise AirtableReadError(
            "Airtable field(s) missing: " + "; ".join(problems) + ". Rename the setting(s) to match Airtable."
        )

    optional_missing: list[str] = []
    empty_required: list[str] = []
    tables: dict[str, list[SnapshotRecord]] = {}
    for table in config.tables:
        names = present[table.spec.entity]
        optional_missing.extend(f"{s} (not set)" for s in table.unconfigured)
        readable_optional = {}
        if middleware:
            readable_optional = {k: v for k, v in table.optional.items() if v in names}
        for spec in () if middleware else table.spec.optional:
            airtable_name = table.optional.get(spec.name)
            if airtable_name is None:
                continue
            if airtable_name in names:
                readable_optional[spec.name] = airtable_name
            else:
                setting = table.optional_settings.get(spec.name, spec.setting)
                optional_missing.append(f"{setting} ({airtable_name!r} not in {table.spec.label})")
        columns = {**table.required, **readable_optional}
        kinds = {f.name: f.kind for f in (*table.spec.required, *table.spec.optional)}
        fetch = lambda t=table, c=columns: source.records(t.table_id, list(c.values()))  # noqa: E731
        try:
            raw = _call(config, table, "records", fetch)
        except FieldsNotAllowedError as exc:
            # The middleware refused key(s), e.g. one it no longer maps.
            # `exc.fields` are keys; `refused` maps them back to the Hub's
            # own names. When every refused field is optional the table is
            # read once more without them and they are reported as not
            # read, as a field missing from the schema is in direct mode. A
            # required one, or a second refusal, fails the run.
            refused = {k: v for k, v in readable_optional.items() if v in exc.fields}
            if not refused or len(refused) != len(set(exc.fields)):
                raise
            for logical, key in refused.items():
                del columns[logical]
                del readable_optional[logical]
                optional_missing.append(
                    f"{middleware_field_label(key)!r} in {table.spec.label} (not allowed by the middleware)"
                )
            raw = _call(config, table, "records", fetch)
        if middleware and raw:
            filled = _filled_fields(raw)
            for key in table.required.values():
                if key not in filled:
                    empty_required.append(
                        f"{middleware_field_label(key)!r} came back empty in all {len(raw)} {table.spec.label} "
                        "records. It may have been deleted in Airtable, or the middleware no longer returns it."
                    )
            for logical, key in readable_optional.items():
                if key not in filled:
                    del columns[logical]
                    optional_missing.append(
                        f"{middleware_field_label(key)!r} in {table.spec.label} (empty in every record)"
                    )
        tables[table.spec.entity] = [
            SnapshotRecord(
                api_id=rec["id"],
                fields={
                    logical: normalize.normalize(kinds[logical], (rec.get("fields") or {}).get(airtable_name))
                    for logical, airtable_name in columns.items()
                },
            )
            for rec in raw
        ]
    if empty_required:
        raise AirtableReadError(" ".join(empty_required))
    return Snapshot(optional_fields_missing=optional_missing, **tables)


def _blank_raw(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return not value
    return False


def _filled_fields(raw: list[dict]) -> set[str]:
    """The field names holding a value in at least one record (Airtable
    leaves empty cells out; a null or blank one counts as empty too)."""
    return {
        name
        for rec in raw
        for name, value in (rec.get("fields") or {}).items()
        if not _blank_raw(value)
    }
