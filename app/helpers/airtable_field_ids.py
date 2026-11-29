"""Airtable field IDs for widget settings (plan_airtable_field_ids_2026-11-26.md).

Every Airtable widget saves the fields it uses by NAME (§3 of the plan). This
module is the pure part of making those settings survive a rename in
Airtable: no I/O, no Airtable call, no DB. FI-1 adds it; nothing calls it
from a read path yet (FI-2 and FI-3 do).

* `FieldList`: one table's fields as read from Airtable's schema, id ↔
  current name.
* `resolve_settings`: translate every saved field reference to the current
  name of its field ID, fill the name → ID map, report renames and fields
  that are gone (§4.3).
* `relabel_rows`: rows read with `returnFieldsByFieldId`, relabelled with
  current names (F8).
* `translate_names`: the canvas save's map-only translation (F12).

The map (`fieldIds` in the component's data, F1) is `{name: fldId}`. Keyed by
name so an old name can stay as an alias of its ID while a setting still uses
that ID (§4.5). Which name is CURRENT is never stored in the map; it comes from
the field list (`resolve_settings`) or from the stored settings
(`stored_current_names`, used by `translate_names`).
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.helpers import airtable_formulas as af

# ── reference roles ────────────────────────────────────────────────────────
#
# One per kind of saved reference (§3). FI-4 uses the role to decide what a
# deleted field does (§4.4): `drilldown_detail` and `drilldown_title` don't
# block, `sort` and `group` are ignored, every other role blocks.
ROLE_FILTER = "filter"  # `filters`, each condition's `field`, nested groups
ROLE_PERSONALIZE = "personalize"  # `personalizeColumn` (the email filter)
ROLE_PROGRAM = "program"  # `programFilterColumn`
ROLE_COLUMN = "column"  # Table `selectedColumns`
ROLE_SORT = "sort"  # Table `defaultSort.field`
ROLE_GROUP = "group"  # Table `defaultGroup.field`
ROLE_SUM = "sum"  # Metric / Chart `sumField`
ROLE_COUNT = "count"  # Metric / Chart `countField`
ROLE_GROUP_FIELD = "group_field"  # Chart `groupField`
ROLE_DRILLDOWN_TITLE = "drilldown_title"  # `drilldownTitleField`
ROLE_DRILLDOWN_DETAIL = "drilldown_detail"  # `drilldownFields`

# Scalar settings holding one field name, in the order they're walked.
_SCALAR_KEYS: tuple[tuple[str, str], ...] = (
    ("personalizeColumn", ROLE_PERSONALIZE),
    ("programFilterColumn", ROLE_PROGRAM),
    ("sumField", ROLE_SUM),
    ("countField", ROLE_COUNT),
    ("groupField", ROLE_GROUP_FIELD),
    ("drilldownTitleField", ROLE_DRILLDOWN_TITLE),
)
# `{field, direction}` settings.
_ORDER_KEYS: tuple[tuple[str, str], ...] = (
    ("defaultSort", ROLE_SORT),
    ("defaultGroup", ROLE_GROUP),
)
# Lists of field names. A list never keeps the same field twice (two saved
# names resolving to one ID collapse to the first).
_LIST_KEYS: tuple[tuple[str, str], ...] = (
    ("selectedColumns", ROLE_COLUMN),
    ("drilldownFields", ROLE_DRILLDOWN_DETAIL),
)

# Every settings key that can hold a field reference (§3). The FI-1 check
# against `routers/airtable.py` found no other.
FIELD_REFERENCE_KEYS: tuple[str, ...] = (
    ("filters",)
    + tuple(k for k, _ in _SCALAR_KEYS)
    + tuple(k for k, _ in _ORDER_KEYS)
    + tuple(k for k, _ in _LIST_KEYS)
)


# ── field list ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FieldInfo:
    """One Airtable field. `result_type` is `options.result.type` for a
    formula, rollup or lookup (None otherwise). FI-0: a rollup reported
    `singleLineText` while its aggregation was unknown, so don't base type
    decisions on a rollup's `result_type` without checking."""

    id: str
    name: str
    type: str | None = None
    result_type: str | None = None

    def to_cache(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "result_type": self.result_type,
        }


def _enum_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _schema_result_type(field_schema: Any) -> str | None:
    """`options.result.type` of a pyairtable field schema (or a plain dict
    some test fakes pass), None when absent. Same reading as the program
    filter's `_result_type`."""
    options = getattr(field_schema, "options", None)
    if isinstance(options, dict):
        result = options.get("result")
    else:
        result = getattr(options, "result", None)
    kind = result.get("type") if isinstance(result, dict) else getattr(result, "type", None)
    return _enum_str(kind)


class FieldList:
    """One table's fields, in table order: id → current name, name → id.

    Airtable field IDs (`fld…`) never change; names can. Names are unique
    within a table. A field without an id (only some test fakes have those)
    is left out.

    `read_at` is when Airtable was asked for this list (UTC), None when
    unknown. `relabel_rows` can't tell a field added since the list was read
    from one deleted since the rows were cached: both are "an ID the list
    doesn't know". FI-3 compares `read_at` with the time the rows were read
    to decide whether a refresh can teach it anything."""

    def __init__(
        self, fields: Iterable[FieldInfo], *, read_at: datetime | None = None
    ) -> None:
        self.read_at: datetime | None = read_at
        self._fields: list[FieldInfo] = []
        self._by_id: dict[str, FieldInfo] = {}
        self._by_name: dict[str, FieldInfo] = {}
        for info in fields:
            if not info.id or info.id in self._by_id:
                continue
            self._fields.append(info)
            self._by_id[info.id] = info
            self._by_name.setdefault(info.name, info)

    @classmethod
    def from_schema_fields(
        cls, schema_fields: Iterable[Any], *, read_at: datetime | None = None
    ) -> "FieldList":
        """From pyairtable's `TableSchema.fields`."""
        return cls(
            (
                FieldInfo(
                    id=str(getattr(f, "id", "") or ""),
                    name=str(getattr(f, "name", "") or ""),
                    type=_enum_str(getattr(f, "type", None)),
                    result_type=_schema_result_type(f),
                )
                for f in schema_fields
            ),
            read_at=read_at,
        )

    @classmethod
    def from_cache(cls, entries: Any, *, read_at: Any = None) -> "FieldList | None":
        """From `to_cache()`'s output; None when `entries` isn't that shape.
        `read_at` is the cached ISO timestamp (or a datetime); anything
        unreadable becomes None."""
        if not isinstance(entries, list):
            return None
        if isinstance(read_at, str):
            try:
                read_at = datetime.fromisoformat(read_at)
            except ValueError:
                read_at = None
        elif not isinstance(read_at, datetime):
            read_at = None
        infos = []
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            infos.append(
                FieldInfo(
                    id=str(entry.get("id") or ""),
                    name=str(entry.get("name") or ""),
                    type=entry.get("type"),
                    result_type=entry.get("result_type"),
                )
            )
        return cls(infos, read_at=read_at)

    def to_cache(self) -> list[dict[str, Any]]:
        return [info.to_cache() for info in self._fields]

    @property
    def fields(self) -> list[FieldInfo]:
        return list(self._fields)

    def name_of(self, field_id: str) -> str | None:
        info = self._by_id.get(field_id)
        return info.name if info else None

    def id_of(self, name: str) -> str | None:
        info = self._by_name.get(name)
        return info.id if info else None

    def has_id(self, field_id: str) -> bool:
        return field_id in self._by_id

    def __len__(self) -> int:
        return len(self._fields)


# ── walking the saved references ───────────────────────────────────────────


@dataclass(frozen=True)
class FieldRef:
    """One saved field reference, in document order."""

    name: str
    role: str
    key: str  # the settings key it lives under, e.g. "filters"
    # False for a filter condition the compiler drops (see
    # `_walk_filters`): still renamed, never a reason to block.
    in_use: bool = True


_Rewrite = Callable[[FieldRef], str]


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _condition_compiles(node: Mapping[str, Any]) -> bool:
    """Does `airtable_formulas.widget_filter_clause` emit a clause for this
    condition? It returns None for an unknown operator and for `eq` / `neq`
    with no value. A condition it REJECTS (a field name it can't embed, a
    non-number for `gt` / `lt`) fails the read, so it counts as in use."""
    try:
        clause = af.widget_filter_clause(
            node.get("field", ""), str(node.get("operator") or ""), node.get("value", "")
        )
    except Exception:
        return True
    return clause is not None


def _walk_filters(raw: Any, rewrite: _Rewrite) -> None:
    """Rewrite each condition's `field` in place: a legacy flat list or a
    root group with nested groups.

    Every condition is rewritten, so a rename reaches rows the compiler
    ignores too. `FieldRef.in_use` says whether the compiler
    (`airtable_formulas.normalize_filter_tree` + `_filter_node_clause`)
    would turn the condition into a clause. It is False, as there, for: a
    root that is neither a list nor a group, a group with an unknown
    conjunction or nested past `MAX_FILTER_DEPTH` (and everything under
    it), a condition past `MAX_FILTER_CONDITIONS`, an unknown operator, and
    `eq` / `neq` with no value."""
    budget = [af.MAX_FILTER_CONDITIONS]

    def _condition(node: dict[str, Any], live: bool) -> None:
        if live:
            # The compiler spends the budget before it looks at the field.
            if budget[0] <= 0:
                live = False
            else:
                budget[0] -= 1
        name = node.get("field")
        if not _is_name(name):
            return
        in_use = live and _condition_compiles(node)
        node["field"] = rewrite(
            FieldRef(name=name, role=ROLE_FILTER, key="filters", in_use=in_use)
        )

    def _items(items: Any, depth: int, live: bool) -> None:
        if not isinstance(items, list):
            return
        for child in items:
            if isinstance(child, list):
                # Not a shape the compiler reads; renamed all the same.
                _items(child, depth, False)
            elif isinstance(child, dict):
                kind = child.get("type")
                if kind is None or kind == "condition":
                    _condition(child, live)
                elif kind == "group":
                    _group(child, depth + 1, live)

    def _group(node: dict[str, Any], depth: int, live: bool) -> None:
        conjunction = node.get("conjunction")
        valid = isinstance(conjunction, str) and conjunction.strip().lower() in ("and", "or")
        _items(node.get("items"), depth, live and valid and depth <= af.MAX_FILTER_DEPTH)

    if isinstance(raw, list):
        _items(raw, 1, True)
    elif isinstance(raw, dict):
        if raw.get("type") == "group":
            _group(raw, 1, True)
        elif raw.get("type") in (None, "condition"):
            # A bare condition as the whole value: the compiler ignores it.
            _condition(raw, False)


def _rewrite_settings(settings: Mapping[str, Any] | None, rewrite: _Rewrite) -> dict[str, Any]:
    """A deep copy of `settings` with every field reference of §3 passed
    through `rewrite`. Nothing else changes; the input is never mutated (it
    is hashed raw into the widget cache fingerprint)."""
    out: dict[str, Any] = copy.deepcopy(dict(settings)) if isinstance(settings, Mapping) else {}

    if "filters" in out:
        _walk_filters(out["filters"], rewrite)

    for key, role in _SCALAR_KEYS:
        name = out.get(key)
        if _is_name(name):
            out[key] = rewrite(FieldRef(name=name, role=role, key=key))

    for key, role in _ORDER_KEYS:
        level = out.get(key)
        if isinstance(level, dict) and _is_name(level.get("field")):
            level["field"] = rewrite(FieldRef(name=level["field"], role=role, key=key))

    for key, role in _LIST_KEYS:
        names = out.get(key)
        if not isinstance(names, list):
            continue
        rewritten: list[Any] = []
        renamed_into: set[str] = set()
        for item in names:
            if _is_name(item):
                new_item = rewrite(FieldRef(name=item, role=role, key=key))
                # Only a collision the rewrite created is collapsed; a list
                # saved with a duplicate stays as saved.
                if new_item in rewritten and (new_item != item or new_item in renamed_into):
                    continue
                if new_item != item:
                    renamed_into.add(new_item)
                item = new_item
            rewritten.append(item)
        out[key] = rewritten

    return out


def field_references(settings: Mapping[str, Any] | None) -> list[FieldRef]:
    """Every saved field reference of §3, in document order."""
    refs: list[FieldRef] = []

    def _collect(ref: FieldRef) -> str:
        refs.append(ref)
        return ref.name

    _rewrite_settings(settings, _collect)
    return refs


# ── resolving ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class MissingField:
    """A saved reference whose field is gone: its ID isn't in the field list
    (`field_id` set), or, unmapped, its name isn't (`field_id` None).

    `active` says whether the widget reads the field today (`_role_active`,
    and for a filter condition whether the compiler keeps it,
    `_walk_filters`). FI-4 blocks only on active references (§4.4); an
    inactive one is still reported."""

    name: str
    role: str
    key: str
    field_id: str | None
    active: bool


@dataclass
class ResolveResult:
    settings: dict[str, Any]
    field_ids: dict[str, str]
    renames: dict[str, str] = field(default_factory=dict)
    missing: list[MissingField] = field(default_factory=list)
    # True when the map gained, lost or changed an entry.
    map_changed: bool = False

    @property
    def changed(self) -> bool:
        """Anything to write back (FI-2's `sync_field_names` step 2)."""
        return bool(self.renames) or self.map_changed


def _stripped(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _role_active(role: str, settings: Mapping[str, Any]) -> bool:
    """Does the widget read this setting today? Mirrors the readers:

    * email / program field: only while that filter is on;
    * `sumField`: only for Sum;
    * `countField`: only for Count with `countDistinct` or
      `countIgnoreEmpty` on (the router's `_metric_count_options` and the
      service's dedupe), and not when it is the Chart's group field
      (`_chart_count_field` ignores it then);
    * click-through fields: only with `clickAction == "modal"`; the detail
      fields also need a title field (the drill-down route's own gate).
    """
    if role == ROLE_PERSONALIZE:
        return bool(settings.get("personalizeEnabled"))
    if role == ROLE_PROGRAM:
        return bool(settings.get("programFilterEnabled"))
    aggregation = str(settings.get("aggregation") or "count").strip().lower()
    if role == ROLE_SUM:
        return aggregation == "sum"
    if role == ROLE_COUNT:
        if aggregation == "sum":
            return False
        if not (settings.get("countDistinct") or settings.get("countIgnoreEmpty")):
            return False
        return _stripped(settings.get("countField")) != _stripped(settings.get("groupField"))
    if role == ROLE_DRILLDOWN_TITLE:
        return settings.get("clickAction") == "modal"
    if role == ROLE_DRILLDOWN_DETAIL:
        return settings.get("clickAction") == "modal" and bool(
            _stripped(settings.get("drilldownTitleField"))
        )
    return True


def _clean_map(field_ids: Mapping[str, Any] | None) -> dict[str, str]:
    """The stored map with anything that isn't `str → non-empty str` dropped."""
    if not isinstance(field_ids, Mapping):
        return {}
    return {
        name: fid
        for name, fid in field_ids.items()
        if isinstance(name, str) and name and isinstance(fid, str) and fid
    }


def _map_get(mapping: Mapping[str, str], name: str) -> str | None:
    """`mapping[name]`, else `mapping[name.strip()]`. Several readers strip a
    saved name before using it (`countField`, `groupField`, the click-through
    fields, the email and program fields, and every filter field through
    `validate_field_name`), so a name saved with stray whitespace works today
    and must not look like a deleted field."""
    value = mapping.get(name)
    if value is None:
        stripped = name.strip()
        if stripped != name:
            value = mapping.get(stripped)
    return value


def _list_id_of(field_list: FieldList, name: str) -> str | None:
    """`field_list.id_of(name)`, else by the stripped name (see `_map_get`)."""
    field_id = field_list.id_of(name)
    if field_id is None:
        stripped = name.strip()
        if stripped != name:
            field_id = field_list.id_of(stripped)
    return field_id


def resolve_settings(
    settings: Mapping[str, Any] | None,
    field_ids: Mapping[str, Any] | None,
    field_list: FieldList | None,
) -> ResolveResult:
    """Translate every saved reference (§3) to the current name of its field.

    * A name in the map resolves through its ID (F6: always by ID, so a new
      field that took an old name is never picked up by a stale reference).
      A new name for the ID is a rename: `renames[old] = new`.
    * A name not in the map resolves by name, and is added to the map.
    * A name found only once its surrounding whitespace is stripped (map
      first, then list) resolves the same way; the settings then hold the
      field's exact name and `renames` records it like any other rename, so
      the next write cleans the saved string.
    * An ID the list doesn't have, or an unmapped name the list doesn't have,
      is `missing`; the reference is left as saved.

    The returned map holds, for every ID a reference uses: its current name,
    plus any old name (alias) that no current name of a referenced field has
    taken. Entries for IDs no reference uses are dropped. A missing field
    keeps its entry, so it keeps being reported as missing.

    `field_list` None (no permission, or the read failed): nothing is
    resolved, the settings and the map come back unchanged.
    """
    stored_map = _clean_map(field_ids)
    if field_list is None:
        return ResolveResult(
            settings=copy.deepcopy(dict(settings)) if isinstance(settings, Mapping) else {},
            field_ids=dict(stored_map),
        )

    renames: dict[str, str] = {}
    missing: list[MissingField] = []
    seen_missing: set[tuple[str, str]] = set()
    current: dict[str, str] = {}  # id → current name, for every referenced live id
    used_ids: set[str] = set()
    source = settings if isinstance(settings, Mapping) else {}

    def _report_missing(ref: FieldRef, field_id: str | None) -> None:
        marker = (ref.name, ref.role)
        if marker in seen_missing:
            return
        seen_missing.add(marker)
        missing.append(
            MissingField(
                name=ref.name,
                role=ref.role,
                key=ref.key,
                field_id=field_id,
                active=ref.in_use and _role_active(ref.role, source),
            )
        )

    def _resolve(ref: FieldRef) -> str:
        field_id = _map_get(stored_map, ref.name)
        if field_id is None:
            field_id = _list_id_of(field_list, ref.name)
            if field_id is None:
                _report_missing(ref, None)
                return ref.name
        used_ids.add(field_id)
        name = field_list.name_of(field_id)
        if name is None:
            _report_missing(ref, field_id)
            return ref.name
        current[field_id] = name
        if name != ref.name:
            renames.setdefault(ref.name, name)
        return name

    resolved = _rewrite_settings(settings, _resolve)

    current_names = set(current.values())
    new_map: dict[str, str] = {
        alias: fid
        for alias, fid in stored_map.items()
        if fid in used_ids and alias not in current_names
    }
    for fid, name in current.items():
        new_map[name] = fid

    return ResolveResult(
        settings=resolved,
        field_ids=new_map,
        renames=renames,
        missing=missing,
        map_changed=new_map != stored_map,
    )


# ── relabelling rows read by ID (F8) ───────────────────────────────────────


def relabel_rows(
    rows: Iterable[Mapping[str, Any]], field_list: FieldList
) -> tuple[list[dict[str, Any]], set[str]]:
    """Rows read with `returnFieldsByFieldId` (`{"id", "fields": {fldID: v}}`)
    → the same rows with `fields` keyed by current names.

    A key the list doesn't know (a field added since the list was read) is
    left out of the row and returned in the second value, so the caller can
    refresh the list once (§4.2). Every other key of a row is kept as is.
    Rows omit empty cells, so a field absent from a row says nothing.
    """
    unknown: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        new_row = dict(row)
        by_id = row.get("fields")
        if isinstance(by_id, Mapping):
            labelled: dict[str, Any] = {}
            for fid, value in by_id.items():
                name = field_list.name_of(fid)
                if name is None:
                    unknown.add(fid)
                    continue
                labelled[name] = value
            new_row["fields"] = labelled
        out.append(new_row)
    return out, unknown


# ── the canvas save's translation (F12) ────────────────────────────────────


def stored_current_names(
    stored_settings: Mapping[str, Any] | None, field_ids: Mapping[str, Any] | None
) -> dict[str, str]:
    """id → the name the STORED settings use for it (first in document
    order). The map alone can't say which of a field's names is current (an
    alias and the current name both map to the ID); the stored settings can,
    since the server keeps them on current names (§4.5)."""
    stored_map = _clean_map(field_ids)
    out: dict[str, str] = {}
    for ref in field_references(stored_settings):
        fid = _map_get(stored_map, ref.name)
        if fid is not None:
            out.setdefault(fid, ref.name)
    return out


def translate_names(
    data: Mapping[str, Any] | None,
    field_ids: Mapping[str, Any] | None,
    current_names: Mapping[str, str],
    picks: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """The canvas save's translation, with no Airtable call (F12).

    Each incoming reference whose name is in the stored map is replaced by
    the stored settings' name for that ID (`current_names`, from
    `stored_current_names`). So an old open tab resaving "Status" after the
    server renamed it to "State" writes "State", and the save doesn't change
    the widget's signature.

    Left as sent: a name not in the map, an ID the stored settings don't use,
    and a name whose incoming pick (F9, `picks`, untrusted) names another ID
    than the map's. The server verifies those against the field list later
    (FI-2's `sync_field_names` step 1).

    Returns the translated copy and `{old: new}` for what was translated.
    """
    stored_map = _clean_map(field_ids)
    clean_picks = _clean_map(picks)
    translated: dict[str, str] = {}

    def _translate(ref: FieldRef) -> str:
        fid = _map_get(stored_map, ref.name)
        if fid is None:
            return ref.name
        pick = _map_get(clean_picks, ref.name)
        if pick is not None and pick != fid:
            return ref.name
        name = current_names.get(fid)
        if not name or name == ref.name:
            return ref.name
        translated.setdefault(ref.name, name)
        return name

    return _rewrite_settings(data, _translate), translated
