"""One resolve step for every Airtable widget read
(plan_airtable_field_ids_2026-11-26.md §4.3, FI-3).

`resolve_read` turns a widget's saved settings (names, IDs, or both, F14)
plus the field list its own token may use (§4.2's token rule) into:

* the path: by ID (`by_id`) or today's name-only path;
* the settings the read uses: every §3 reference as an ID where it can be
  (`resolve_settings`), or the settings as stored on the name path;
* the labels (id → current name, else the last known name in `fieldNames`);
* the missing references (`MissingField`, for FI-4; nothing blocks yet);
* whether a background `sync_field_ids` would write (`needs_sync`).

Which path:

* no `fieldNames` record and no saved ID: the name path, exactly today's
  code (same Airtable requests, same cache key), and no field list is read
  at all. The background sync then reads the list with the widget's own
  token and writes the record;
* a record (or a saved ID) and a field list: by ID, every reference resolved
  through the list (current names, then `fieldNames`' older names, F12);
* a saved ID and no list right now (no permission, a failed read, the cache
  off): still by ID, labelled from `fieldNames` (§4.3, owner answer d,
  confirmed live 2026-11-30: the records API reads by ID without
  `schema.bases:read`). A name saved next to the IDs is translated through
  `fieldNames` (it could not match rows keyed by ID). With no record
  either, an ID is shown as itself until the first sync writes the record;
* a record, only names, and no list right now: the name path. The list is
  missing only while a failed read's marker lives
  (`AIRTABLE_CACHE_NEGATIVE_TTL_SECONDS`) or while the cache is off (then
  there is no row cache either), so the widget leaves its ID cache key at
  most once per failure and comes back with the next successful list read.

`FieldIdRead` carries the per-request state of a read by ID through the
service: the labels, the list, the one refresh and the one retry a request
may make.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.config import get_settings
from app.helpers import airtable_field_ids as fi
from app.helpers.airtable_field_ids import FieldList, MissingField

logger = logging.getLogger(__name__)

# The settings keys that live in the component's protected config (the rest
# of §3 lives in the widget data).
_CONFIG_FIELD_KEYS = (
    "personalizeEnabled",
    "personalizeColumn",
    "programFilterEnabled",
    "programFilterColumn",
)


def widget_settings(data: Mapping[str, Any] | None, config: Mapping[str, Any] | None) -> dict[str, Any]:
    """The widget data plus the four protected settings that hold or switch a
    field reference: the shape `resolve_settings` walks."""
    merged = dict(data or {})
    for key in _CONFIG_FIELD_KEYS:
        if config is not None and key in config:
            merged[key] = config[key]
    return merged


@dataclass
class FieldIdRead:
    """The per-request state of a read by ID.

    `labels` is `label_map(list, fieldNames)`: every ID the list (or the
    record) knows → the name shown. `refresh_list` is the one live list read
    this request may make (`AirtableService.refresh_field_list_unless_failed`);
    `retried` and `refreshed` make sure each happens at most once."""

    labels: dict[str, str]
    field_list: FieldList | None = None
    field_names: dict[str, list[str]] | None = None
    refresh_list: Callable[[], Awaitable[FieldList | None]] | None = None
    refreshed: bool = False
    retried: bool = False
    # Set when Airtable rejected an ID the list still has: formulas, sort and
    # `fields[]` of this request then name current names (F13).
    names_fallback: bool = False
    unknown_ids: set[str] = field(default_factory=set)
    # When the rows this request serves were read from Airtable (now for a
    # live read, the envelope's `last_updated_date` for a cached one).
    rows_read_at: datetime | None = None
    # Saved IDs with neither a list nor a `fieldNames` record (a new widget
    # or a table change whose first sync has not written the record yet):
    # nothing can label anything, so an ID is shown as itself instead of
    # being left out (owner, 2026-11-30). With a list or a record an ID no
    # label knows is a deleted or brand-new field and stays left out.
    show_unknown_ids: bool = False
    # IDs Airtable rejected in this request that the request's fresh list
    # (`refresh_once`) no longer has: deleted fields found by the records
    # read itself (`_records_page` case (b), FI-4's backstop, §4.4).
    deleted_ids: set[str] = field(default_factory=set)
    # The IDs the widget reads today that a walk fetching every field never
    # names (`fi.probe_field_ids`), minus the ones the list already lacks
    # (those are decided before the read). The walk asks Airtable about
    # them once, so a deleted sum or group field is found at the next walk
    # instead of when the cached list expires (FI-4 review).
    probe_fields: tuple[str, ...] = ()

    def label(self, value: Any) -> Any:
        if fi.is_field_id(value):
            return self.labels.get(value, value)
        return value

    def labels_for(self, values: Iterable[Any]) -> list[Any]:
        """Labels of a column list, an ID no one knows left out (or kept as
        the ID, `show_unknown_ids`)."""
        out: list[Any] = []
        for value in values:
            if fi.is_field_id(value) and value not in self.labels:
                self.unknown_ids.add(value)
                if not self.show_unknown_ids:
                    continue
            out.append(self.label(value))
        return out

    def relabel_row(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """A flat row (`{"id", fldID: value, ...}`) keyed by labels. A key the
        labels don't know is remembered (`unknown_ids`) and left out (or kept
        under the ID, `show_unknown_ids`)."""
        out: dict[str, Any] = {}
        for key, value in row.items():
            if fi.is_field_id(key):
                name = self.labels.get(key)
                if name is None:
                    self.unknown_ids.add(key)
                    if self.show_unknown_ids:
                        out[key] = value
                    continue
                out[name] = value
            else:
                out[key] = value
        return out

    def relabel_rows(self, rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return [self.relabel_row(row) for row in rows]

    def list_older_than(self, rows_read_at: datetime | None) -> bool:
        """Could a list refresh explain an ID these rows carry that the list
        doesn't know (FI-1 note 2)? Only when the list was read BEFORE the
        rows were (a field added since); a list read after them already
        shows every field that existed, so the ID is a deleted field. A list
        or rows with no known time count as old."""
        if self.field_list is None:
            return False
        read_at = self.field_list.read_at
        if read_at is None or rows_read_at is None:
            return True
        try:
            return read_at < rows_read_at
        except TypeError:  # naive vs aware
            return True

    async def refresh_once(self) -> FieldList | None:
        """One live list read for this request, None when it can't be made
        (already made, no reader, or a recent read failed). Updates the
        list and the labels."""
        if self.refreshed or self.refresh_list is None:
            return None
        self.refreshed = True
        fresh = await self.refresh_list()
        if fresh is not None:
            self.field_list = fresh
            self.labels = fi.label_map(fresh, self.field_names)
        return fresh


@dataclass
class ReadResolution:
    by_id: bool
    settings: dict[str, Any]
    id_read: FieldIdRead | None = None
    missing: tuple[MissingField, ...] = ()
    needs_sync: bool = False
    list_status: str | None = None
    # The resolved §3 IDs (document order), for `field_names` in responses.
    referenced_ids: tuple[str, ...] = ()

    def field_names_out(self) -> dict[str, str]:
        """`field_names` for a rows response (§5): ID → label for every
        referenced field, a missing field's last known name included."""
        if self.id_read is None:
            return {}
        return {fid: self.id_read.labels.get(fid, fid) for fid in self.referenced_ids}

    def field_ids_out(self, columns: Iterable[str]) -> dict[str, str]:
        """`field_ids` for a rows response (§5): current name → ID for the
        row columns."""
        if self.id_read is None:
            return {}
        by_label = {label: fid for fid, label in self.id_read.labels.items()}
        out: dict[str, str] = {}
        for name in columns:
            if name in by_label:
                out[name] = by_label[name]
            elif self.id_read.show_unknown_ids and fi.is_field_id(name):
                out[name] = name  # shown as its own ID: no label yet
        return out


def _list_usable(field_list: FieldList | None, status: str | None) -> FieldList | None:
    return field_list if field_list is not None and status == "ok" else None


def plan_read(
    settings: Mapping[str, Any],
    field_names: Mapping[str, Any] | None,
    field_list: FieldList | None,
    *,
    list_status: str | None = None,
    widget_type: str | None = None,
    check_sync: bool = True,
    own_list: bool = False,
) -> ReadResolution:
    """The pure half of `resolve_read` (see the module docstring).
    `own_list`: the list was just read live with this widget's own token
    (the editor preview), so it may be used without a record."""
    record = fi.clean_field_names(field_names) if field_names is not None else None
    holds_ids = fi.holds_field_ids(settings)
    if record is None and not holds_ids:
        return ReadResolution(
            by_id=False, settings=dict(settings), needs_sync=check_sync, list_status=list_status
        )
    if record is None and not own_list:
        # A saved ID with no record: the shared list proves nothing about
        # this token (§4.2), so the read goes by ID without it.
        field_list = None
    if field_list is None and not holds_ids:
        return ReadResolution(by_id=False, settings=dict(settings), list_status=list_status)
    if field_list is None and record:
        # Both formats in one widget and no list right now: the read goes by
        # ID, so rows are keyed by ID and a reference left as a name would
        # match nothing (a sum of 0, an empty group, a blank column, with no
        # error). A name the record knows becomes its ID (F12's table, no
        # Airtable call), which is also what the list resolves it to, so the
        # cache key stays the same. A name the record doesn't know stays.
        settings, _translated = fi.translate_names(settings, record)

    resolved = fi.resolve_settings(settings, record, field_list)
    labels = fi.label_map(field_list, record)
    for fid, name in resolved.labels.items():
        labels.setdefault(fid, name)
    needs_sync = False
    if check_sync:
        if record is None:
            needs_sync = True
        elif field_list is not None:
            from app.services.airtable_field_id_sync import plan_field_id_sync

            content = {**dict(settings), fi.FIELD_NAMES_KEY: record}
            new_content, _result = plan_field_id_sync(
                widget_type or "",
                content,
                field_list,
                "ok",
                convert=bool(get_settings().AIRTABLE_FIELD_ID_CONVERSION),
            )
            needs_sync = new_content is not None
    return ReadResolution(
        by_id=True,
        settings=resolved.settings,
        id_read=FieldIdRead(
            labels=labels,
            field_list=field_list,
            field_names=record,
            show_unknown_ids=record is None and field_list is None,
            probe_fields=tuple(
                fid
                for fid in fi.probe_field_ids(resolved.settings)
                if field_list is None or field_list.has_id(fid)
            ),
        ),
        missing=tuple(resolved.missing),
        needs_sync=needs_sync,
        list_status=list_status,
        referenced_ids=tuple(fi.referenced_field_ids(resolved.settings)),
    )


async def resolve_read(
    airtable_service: Any,
    *,
    url: str,
    api_key: str | None,
    settings: Mapping[str, Any],
    field_names: Mapping[str, Any] | None,
    widget_type: str | None = None,
    field_list_override: tuple[FieldList | None, str] | None = None,
    check_sync: bool = True,
) -> ReadResolution:
    """`plan_read` with the field list read for this widget.

    The list is read only when the widget can use one (a record, or a saved
    ID with a record): `get_field_list`, cache-first, so a warm view makes
    no Airtable call. `field_list_override` (the editor preview's own live
    schema read with this token) replaces that read."""
    record = field_names
    holds_ids = fi.holds_field_ids(settings)
    field_list: FieldList | None = None
    status: str | None = None
    if record is not None or holds_ids:
        if field_list_override is not None:
            field_list, status = field_list_override
        elif record is not None and api_key:
            try:
                base_id, table_id, _view = airtable_service._parse_airtable_share_url(url)
            except Exception:
                base_id = table_id = None
            if base_id and table_id:
                field_list, status = await airtable_service.get_field_list(
                    base_id=base_id, table_id=table_id, api_key=api_key
                )
    field_list = _list_usable(field_list, status)
    resolution = plan_read(
        settings,
        field_names,
        field_list,
        list_status=status,
        widget_type=widget_type,
        check_sync=check_sync,
        own_list=field_list_override is not None,
    )
    if resolution.id_read is not None and api_key:
        try:
            base_id, table_id, _view = airtable_service._parse_airtable_share_url(url)
        except Exception:
            base_id = table_id = None
        if base_id and table_id and (record is not None or field_list_override is not None):

            async def _refresh() -> FieldList | None:
                return await airtable_service.refresh_field_list_unless_failed(
                    base_id=base_id, table_id=table_id, api_key=api_key
                )

            resolution.id_read.refresh_list = _refresh
    return resolution
