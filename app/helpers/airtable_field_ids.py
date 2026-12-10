"""Airtable field IDs for widget settings (plan_airtable_field_ids_2026-11-26.md).

Every Airtable widget saves the fields it uses (§3 of the plan). Since F14
(owner, 2026-11-30) those settings hold field IDs (`fld…`) instead of names;
existing widgets still hold names until the server converts them (F15). A
value is an ID when it matches `is_field_id`, anything else is a name, and one
widget may hold both. This module is the pure part: no I/O, no Airtable call,
no DB.

* `FieldList`: one table's fields as read from Airtable's schema, id ↔
  current name.
* `is_field_id`: the one format check (F9). A saved ID is untrusted (any
  logged-in user can write canvas data): only a value that passes it may
  ever go into `{...}` of a formula; names keep `validate_field_name`.
* `resolve_settings`: every saved reference as an ID where it can be, the
  current label of each, and the references whose field is gone (§4.3).
* `translate_names`: names to IDs through the stored `fieldNames`, older
  names included, no Airtable call (F12, and F15's conversion).
* `build_field_names`: the new `fieldNames` from the settings and a field
  list (F1, §4.5 step 3).
* `relabel_rows`: rows read with `returnFieldsByFieldId`, relabelled with
  current names (F8).

`fieldNames` (F1, a protected key of the component's data, written only by
the server) is `{fldId: [current name, older names...]}`: the last known
labels, the aliases for names arriving from tabs opened before a rename or a
conversion, and the record that this widget's own token read the field list
(§4.2).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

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

    def id_of_ignoring_case(self, name: str) -> str | None:
        """The ID of the ONE field whose name equals `name` without regard to
        case (`casefold`), None when no field or several fields do. Airtable
        formulas match field names without regard to case (FI-0), so a name
        saved as `status` for a field named `Status` works today and must not
        look like a deleted field (FI-1 note 1)."""
        wanted = name.casefold()
        found = [info.id for info in self._fields if info.name.casefold() == wanted]
        return found[0] if len(found) == 1 else None

    def has_id(self, field_id: str) -> bool:
        return field_id in self._by_id

    def __len__(self) -> int:
        return len(self._fields)


# ── walking the saved references ───────────────────────────────────────────


@dataclass(frozen=True)
class FieldRef:
    """One saved field reference, in document order. `name` is the value
    as saved: a field name, or a field ID (`is_field_id`) on a converted
    widget (F14)."""

    name: str
    role: str
    key: str  # the settings key it lives under, e.g. "filters"
    # False for a filter condition the compiler drops (see
    # `_walk_filters`): still converted, never a reason to block.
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

    Every condition is rewritten, so a conversion reaches rows the compiler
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
        # new value → the saved values it came from.
        origins: dict[str, set[str]] = {}
        for item in names:
            if _is_name(item):
                new_item = rewrite(FieldRef(name=item, role=role, key=key))
                # Only a collision the rewrite created is collapsed: two
                # DIFFERENT saved values (a name and the ID of its field, or
                # two names of one field) that now name the same field. A
                # list saved with a duplicate stays as saved.
                came_from = origins.setdefault(new_item, set())
                if new_item in rewritten and item not in came_from:
                    continue
                came_from.add(item)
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




# ── field ID format (F9, F14) ──────────────────────────────────────────────

# The protected data key the server keeps the names in (F1).
FIELD_NAMES_KEY = "fieldNames"

_FIELD_ID_RE = re.compile(r"fld[A-Za-z0-9]{14}")


def is_field_id(value: Any) -> bool:
    """Is this saved value a field ID? Exactly `fld` followed by 14 ASCII
    letters or digits, case-sensitive, nothing around it (`fullmatch`, so a
    trailing newline fails too). The ONE test of "ID or name" (F14), used
    everywhere: a field literally named like an ID is read as an ID.

    It is also the guard for formulas (F9): a saved ID is untrusted, and only
    a value that passes this check may be put inside `{...}` unvalidated.
    Anything else is a name and keeps `airtable_formulas.validate_field_name`.
    """
    return isinstance(value, str) and _FIELD_ID_RE.fullmatch(value) is not None


def clean_field_names(raw: Any) -> dict[str, list[str]]:
    """The stored `fieldNames` with anything malformed dropped: a key that is
    not an ID, a value that is not a list, a name that is not a non-empty
    string, a repeated name (the first is kept), an empty list. Never
    mutates `raw`."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, list[str]] = {}
    for field_id, names in raw.items():
        if not is_field_id(field_id) or not isinstance(names, list):
            continue
        kept: list[str] = []
        for name in names:
            if isinstance(name, str) and name.strip() and name not in kept:
                kept.append(name)
        if kept:
            out[field_id] = kept
    return out


def current_field_names(raw: Any) -> dict[str, str]:
    """id → current name (the first entry of each `fieldNames` list). What
    the browser may see (`field_names` on the config GET, §5): never the
    older names."""
    return {field_id: names[0] for field_id, names in clean_field_names(raw).items()}


def _translation_table(
    stored: Mapping[str, list[str]], allowed_ids: Iterable[str] | None = None
) -> dict[str, str]:
    """name → id through `fieldNames`, with F12's tie-break:

    * a current name translates to its field, unless two fields claim it;
    * an older name translates only when no field has it as its CURRENT name
      (the current name wins) and no other field has it as an older name
      (an older name two fields share is left as a name).

    `allowed_ids` (None = every ID) keeps only translations to those IDs,
    decided AFTER the tie-break, so a name another field claims is never
    handed to the allowed one."""
    current: dict[str, set[str]] = {}
    older: dict[str, set[str]] = {}
    for field_id, names in stored.items():
        current.setdefault(names[0], set()).add(field_id)
        for name in names[1:]:
            older.setdefault(name, set()).add(field_id)
    table: dict[str, str] = {}
    for name, ids in current.items():
        if len(ids) == 1:
            table[name] = next(iter(ids))
    for name, ids in older.items():
        if name in current or len(ids) != 1:
            continue
        table[name] = next(iter(ids))
    if allowed_ids is not None:
        allowed = set(allowed_ids)
        table = {name: field_id for name, field_id in table.items() if field_id in allowed}
    return table


# ── resolving (§4.3) ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class MissingField:
    """A saved reference whose field is gone: an ID the field list doesn't
    have (`field_id` set, `name` its last known name from `fieldNames`, else
    the ID itself), or a name neither the list nor `fieldNames` can place
    (`field_id` None, `name` as saved).

    `active` says whether the widget reads the field today (`_role_active`,
    and for a filter condition whether the compiler keeps it,
    `_walk_filters`). FI-4 blocks only on active references (§4.4); an
    inactive one is still reported."""

    name: str
    role: str
    key: str
    field_id: str | None
    active: bool


class ResolveResult(NamedTuple):
    """`resolve_settings`' answer; unpacks as `(settings, labels, missing)`.

    * `settings`: a copy of the settings with every §3 reference as an ID
      where it can be (an ID as saved, a name replaced by its field's ID);
      a name that can't be placed, or every name when there is no field
      list, is left as saved. Nothing else differs.
    * `labels`: id → current name for every ID in `settings`: from the list,
      else the last known name in `fieldNames` (a missing field included, so
      it is shown by name, never as `fldXXX`, §5).
    * `missing`: the references whose field is gone, with their roles.
    """

    settings: dict[str, Any]
    labels: dict[str, str]
    missing: list[MissingField]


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
    """`field_list.id_of(name)`, else by the stripped name (see `_map_get`),
    else by the stripped name without regard to case when exactly one field
    matches that way (`FieldList.id_of_ignoring_case`, FI-1 note 1)."""
    field_id = field_list.id_of(name)
    if field_id is None:
        stripped = name.strip()
        if stripped != name:
            field_id = field_list.id_of(stripped)
        if field_id is None and stripped:
            field_id = field_list.id_of_ignoring_case(stripped)
    return field_id


def resolve_settings(
    settings: Mapping[str, Any] | None,
    field_names: Mapping[str, Any] | None,
    field_list: FieldList | None,
) -> ResolveResult:
    """Every saved reference (§3) as an ID, its label, and what is gone.

    With a field list:

    * an ID the list has: kept, labelled with its current name;
    * an ID the list doesn't have: kept, `missing` (labelled with its last
      known name in `fieldNames`, if any);
    * a name: replaced by the ID of the field that has that name NOW (exact,
      then with surrounding whitespace stripped). So a name still saved
      follows the name's current holder, as today, until it is converted
      (§4.3, name reuse). Only when no field has the name, the stored
      `fieldNames` may place it (an older name of a field the list still
      has, F12's tie-break): a widget holding names whose field was renamed
      since `fieldNames` was written still finds it;
    * a name nothing places: left as saved, `missing` with no `field_id`.

    Without a field list (no permission, a failed read, the cache off):
    nothing is resolved by name; IDs are labelled from `fieldNames`, names
    stay names, nothing is `missing` (a deleted field is only ever decided
    from a list, §4.4).

    Never mutates its input; touches only the §3 strings. Two references of
    one list that come to name the same field collapse to the first; a list
    saved with a duplicate stays as saved.
    """
    stored = clean_field_names(field_names)
    aliases = _translation_table(stored)
    source = settings if isinstance(settings, Mapping) else {}
    labels: dict[str, str] = {}
    missing: list[MissingField] = []
    seen_missing: set[tuple[str, str]] = set()

    def _report_missing(ref: FieldRef, field_id: str | None, name: str) -> None:
        marker = (ref.name, ref.role)
        if marker in seen_missing:
            return
        seen_missing.add(marker)
        missing.append(
            MissingField(
                name=name,
                role=ref.role,
                key=ref.key,
                field_id=field_id,
                active=ref.in_use and _role_active(ref.role, source),
            )
        )

    def _resolve(ref: FieldRef) -> str:
        value = ref.name
        if is_field_id(value):
            last_known = stored.get(value)
            current = field_list.name_of(value) if field_list is not None else None
            if current is not None:
                labels[value] = current
            elif last_known:
                labels[value] = last_known[0]
            if field_list is not None and current is None:
                _report_missing(ref, value, last_known[0] if last_known else value)
            return value
        if field_list is None:
            return value
        field_id = _list_id_of(field_list, value)
        if field_id is None:
            alias_id = _map_get(aliases, value)
            if alias_id is not None and field_list.has_id(alias_id):
                field_id = alias_id
        if field_id is None:
            _report_missing(ref, None, value)
            return value
        labels[field_id] = field_list.name_of(field_id) or value
        return field_id

    resolved = _rewrite_settings(settings, _resolve)
    return ResolveResult(settings=resolved, labels=labels, missing=missing)


# ── names from old tabs (F12) ──────────────────────────────────────────────


def translate_names(
    data: Mapping[str, Any] | None,
    field_names: Mapping[str, Any] | None,
    *,
    allowed_ids: Iterable[str] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Names to IDs through the stored `fieldNames`, with no Airtable call
    (F12: the canvas save of a tab opened before the widget was converted).

    Each §3 reference that is a name `fieldNames` knows, as a current name
    or an older one, becomes that field's ID, with the tie-break of
    `_translation_table` (a current name wins over another field's older
    name; an older name two fields share is left as a name). A name it
    doesn't know stays a name for the next server pass; an ID stays as it
    is. `allowed_ids` (None = all) limits the translation to those IDs.

    Returns the translated copy (the input is never mutated) and
    `{name: id}` for what was translated.
    """
    table = _translation_table(clean_field_names(field_names), allowed_ids)
    translated: dict[str, str] = {}

    def _translate(ref: FieldRef) -> str:
        value = ref.name
        if is_field_id(value):
            return value
        field_id = _map_get(table, value)
        if field_id is None:
            return value
        translated.setdefault(value, field_id)
        return field_id

    return _rewrite_settings(data, _translate), translated


def ids_to_names(
    data: Mapping[str, Any] | None,
    field_names: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """IDs back to current names through `fieldNames` (F16, the reverse
    script, FI-5): each §3 reference holding an ID `fieldNames` knows
    becomes that field's current name (the first entry). An ID it doesn't
    know stays an ID and is reported, never guessed. Names are left as they
    are; nothing else changes and `fieldNames` itself is kept. No Airtable
    call. The input is never mutated.

    Returns the copy, `{id: name}` for what was turned back, and the IDs
    left as they were (document order, each once)."""
    current = current_field_names(field_names)
    reverted: dict[str, str] = {}
    unknown: list[str] = []

    def _revert(ref: FieldRef) -> str:
        value = ref.name
        if not is_field_id(value):
            return value
        name = current.get(value)
        if name is None:
            if value not in unknown:
                unknown.append(value)
            return value
        reverted.setdefault(value, name)
        return name

    return _rewrite_settings(data, _revert), reverted, unknown


def referenced_field_ids(settings: Mapping[str, Any] | None) -> list[str]:
    """The IDs the §3 references hold, in document order, each once."""
    out: list[str] = []
    for ref in field_references(settings):
        if is_field_id(ref.name) and ref.name not in out:
            out.append(ref.name)
    return out


# Roles a records request always names, or that never block: a filter field
# is in the formula; the Table's default sort and group are ignored (§4.4).
_NEVER_PROBED_ROLES = frozenset({ROLE_FILTER, ROLE_SORT, ROLE_GROUP})


def probe_field_ids(settings: Mapping[str, Any] | None) -> list[str]:
    """The field IDs the widget reads today that a records request may not
    name (FI-4 review): the sum, count and group fields, the click-through
    fields, the email and program fields, the Table's columns. A walk that
    fetches every field (`fields[]` absent: every Metric and Chart) never
    names them, so Airtable can't reject a deleted one; the walk asks about
    them once (`AirtableService._probe_unnamed_fields`). In document order,
    each once; inactive references and names are left out."""
    out: list[str] = []
    data = settings or {}
    for ref in field_references(data):
        if ref.role in _NEVER_PROBED_ROLES or not ref.in_use:
            continue
        if not is_field_id(ref.name) or ref.name in out:
            continue
        if _role_active(ref.role, data):
            out.append(ref.name)
    return out


def holds_field_ids(settings: Mapping[str, Any] | None) -> bool:
    """Does any §3 reference hold an ID (a converted, or partly converted,
    widget)?"""
    return bool(referenced_field_ids(settings))


def shows_every_field(widget_type: str | None, settings: Mapping[str, Any] | None) -> bool:
    """A Table with no chosen columns shows every field of its table (F1,
    recommendation e): its `fieldNames` keeps every field's current name."""
    if widget_type != "airtable":
        return False
    return not any(ref.role == ROLE_COLUMN for ref in field_references(settings))


def build_field_names(
    settings: Mapping[str, Any] | None,
    previous: Mapping[str, Any] | None,
    field_list: FieldList,
    *,
    every_field: bool = False,
) -> dict[str, list[str]]:
    """The new `fieldNames` (F1, §4.5 step 3) for settings resolved to IDs
    (`resolve_settings(...).settings`, so a widget still holding names gets
    the entries of the fields its names resolve to).

    * Each referenced ID the list has: its current name first, then the
      older names `previous` held for it (a previous current name becomes
      an older name after a rename). Kept while a setting uses the ID.
    * A referenced ID the list doesn't have (a deleted field): its previous
      entry as it was, so it stays shown by its last known name.
    * IDs no setting uses: dropped, except with `every_field` (a Table that
      shows every field), which adds every field of the list with its
      current name only (older names are for referenced fields).
    """
    prev = clean_field_names(previous)
    out: dict[str, list[str]] = {}
    for field_id in referenced_field_ids(settings):
        current = field_list.name_of(field_id)
        if current is None:
            if field_id in prev:
                out[field_id] = list(prev[field_id])
            continue
        out[field_id] = [current] + [name for name in prev.get(field_id, []) if name != current]
    if every_field:
        for info in field_list.fields:
            if info.id not in out and is_field_id(info.id) and info.name:
                out[info.id] = [info.name]
    return out


# ── labels for reads by ID (FI-3, §4.3) ────────────────────────────────────


def label_map(
    field_list: FieldList | None, field_names: Mapping[str, Any] | None
) -> dict[str, str]:
    """id → the label a read by ID shows: the list's current name for every
    field of the list, else the last known name in `fieldNames` (a field the
    list doesn't have, or every field while no list can be read, §4.3
    "Without a field list"). A last known name that a listed field now has is
    left out, so two columns never get one label (the listed field wins)."""
    out: dict[str, str] = {}
    if field_list is not None:
        for info in field_list.fields:
            if info.name:
                out[info.id] = info.name
    taken = set(out.values())
    for field_id, name in current_field_names(field_names).items():
        if field_id not in out and name not in taken:
            out[field_id] = name
            taken.add(name)
    return out


def labelled_settings(
    settings: Mapping[str, Any] | None, labels: Mapping[str, str]
) -> dict[str, Any]:
    """A copy of `settings` with every §3 ID replaced by its label (names and
    unknown IDs as they are). What the Agent's index snapshot reports
    (§4.5, "Agent"): current names, never the saved IDs."""

    def _label(ref: FieldRef) -> str:
        return labels.get(ref.name, ref.name) if is_field_id(ref.name) else ref.name

    return _rewrite_settings(settings, _label)


# ── the name fallback (F13, §4.3 "Retry once") ─────────────────────────────

# `{...}` references in a formula. Field IDs only: a name reference is left
# as it is by `formula_ids_to_names`.
_FORMULA_REF_RE = re.compile(r"\{([^{}]*)\}")


def _formula_outside_literals(formula: str) -> list[tuple[bool, str]]:
    """`formula` cut into (is_literal, text) pieces. The builders
    (`airtable_formulas`, `program_coarse_clause`) write every literal
    single-quoted with backslash escapes (`af.escape`), so a `{fld…}` inside
    a filter VALUE is never taken for a reference."""
    pieces: list[tuple[bool, str]] = []
    i, start, n = 0, 0, len(formula)
    while i < n:
        if formula[i] == "'":
            if start < i:
                pieces.append((False, formula[start:i]))
            j = i + 1
            while j < n:
                if formula[j] == "\\":
                    j += 2
                    continue
                if formula[j] == "'":
                    break
                j += 1
            pieces.append((True, formula[i : j + 1]))
            i = j + 1
            start = i
            continue
        i += 1
    if start < n:
        pieces.append((False, formula[start:]))
    return pieces


def formula_references(formula: str | None) -> list[str]:
    """Every `{...}` reference of a formula, outside its string literals."""
    refs: list[str] = []
    for is_literal, text in _formula_outside_literals(formula or ""):
        if not is_literal:
            refs.extend(_FORMULA_REF_RE.findall(text))
    return refs


def formula_ids_to_names(formula: str | None, names_by_id: Mapping[str, str]) -> str | None:
    """`formula` with every `{ref}` reference (outside string literals) that
    `names_by_id` holds (an ID, or a name rejected after a rename) replaced
    by `{current name}`: the formula the same builders would have written
    from names. Each name goes through `validate_field_name` (F9: only an ID
    is ever put in `{...}` unvalidated); a name that can't be embedded raises
    `FormulaFieldError`. A reference `names_by_id` lacks is left as it is."""
    if not formula:
        return formula
    out: list[str] = []
    for is_literal, text in _formula_outside_literals(formula):
        if is_literal:
            out.append(text)
            continue

        def _swap(match: re.Match[str]) -> str:
            ref = match.group(1)
            if ref in names_by_id:
                return af.field_ref(af.validate_field_name(names_by_id[ref]))
            return match.group(0)

        out.append(_FORMULA_REF_RE.sub(_swap, text))
    return "".join(out)


def request_references(options: Mapping[str, Any]) -> list[str]:
    """Every field reference a records request names: `fields`, `sort`
    (without its `-`) and the formula's `{...}` references, each once."""
    refs: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value and value not in refs:
            refs.append(value)

    for value in options.get("fields") or []:
        _add(value)
    for value in options.get("sort") or []:
        if isinstance(value, str):
            _add(value[1:] if value.startswith("-") else value)
    for value in formula_references(options.get("formula")):
        _add(value)
    return refs


UNKNOWN_FIELD_NAME = "UNKNOWN_FIELD_NAME"
INVALID_FILTER_BY_FORMULA = "INVALID_FILTER_BY_FORMULA"
_UNKNOWN_NAME_RE = re.compile(r'Unknown field name:\s*"(.*)"', re.DOTALL)
_UNKNOWN_NAMES_RE = re.compile(r"Unknown field names:\s*(.*)$", re.DOTALL)


def rejected_references(
    error_type: str, message: str, request_refs: Iterable[str]
) -> list[str]:
    """The references of this request Airtable says it doesn't know (FI-0):

    * `UNKNOWN_FIELD_NAME` (`fields[]` or `sort`): `Unknown field name:
      "<as sent>"`, in its original case;
    * `INVALID_FILTER_BY_FORMULA` (a formula): `Unknown field names: <list>`,
      LOWERCASED, names and IDs alike. Matched back against the request's
      own references without regard to case (an ID is case-sensitive in a
      formula, but this request only ever sent it one way).

    A rejected name the request doesn't hold is left out: it can't be
    rebuilt."""
    refs = list(request_refs)
    if error_type == UNKNOWN_FIELD_NAME:
        match = _UNKNOWN_NAME_RE.search(message or "")
        if not match:
            return []
        name = match.group(1)
        return [ref for ref in refs if ref == name]
    if error_type == INVALID_FILTER_BY_FORMULA:
        match = _UNKNOWN_NAMES_RE.search(message or "")
        if not match:
            return []
        listed = match.group(1).strip()
        # One unknown name per formula was seen (FI-0); with several, the
        # separator is unverified, so a reference counts when the whole
        # list is it, or it is one of the comma-separated parts.
        parts = {listed.casefold()} | {part.strip().casefold() for part in listed.split(",")}
        return [ref for ref in refs if ref.casefold() in parts]
    return []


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

