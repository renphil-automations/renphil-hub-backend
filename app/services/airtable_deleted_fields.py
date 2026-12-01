"""Deleted fields (plan_airtable_field_ids_2026-11-26.md §4.4, FI-4).

A widget whose settings name a field that was deleted in Airtable:

* a column, filter, sum, count or group field, the email or the program
  field it uses: **blocked for everyone** (`blocked_reason` `field_missing`,
  or `program_field_missing` when the program field is among them), no rows,
  no number, no groups;
* a click-through detail field (`drilldownFields`): not blocked; the
  click-through list leaves that line out (`missing_detail_fields`);
* the click-through title field (`drilldownTitleField`): not blocked; the
  click-through is off, as when no title field is set (`missing_title_field`);
* the default sort or group field: ignored, as today (not reported);
* a reference the widget saves but doesn't read right now (`MissingField
  .active` False: a sum field while counting, the email field while the email
  filter is off, a filter condition the compiler drops): never blocks,
  reported in `inactive_missing_fields` (owner, 2026-12-01).

"Deleted" is decided ONLY from a field list read successfully just now with
the widget's own token: a list this request refreshed (`FieldIdRead
.refresh_once`), or one whose `read_at` is within
`AIRTABLE_CACHE_NEGATIVE_TTL_SECONDS` (owner, 2026-12-01). A cached list, a
failed read, a rate limit or the cache being off never blocks anything. The
answer is remembered per component and reference for the same TTL
(`AirtableService.remember_deleted_fields`), "there after all" too, so a
widget that stays blocked costs no schema read per view. Previews decide from
their own list and never write that memory (owner, 2026-12-01).

Only a read by field ID can get here: the name path (no `fieldNames` record,
F5) reads no list and reports nothing missing, so a widget whose token lacks
`schema.bases:read` is never blocked by this module.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.helpers import airtable_field_ids as fi
from app.helpers.airtable_field_ids import FieldList, MissingField
from app.services.airtable_field_resolution import ReadResolution, plan_read
from app.services.airtable_row_filter import PROGRAM_FIELD_MISSING

FIELD_MISSING = "field_missing"

# A deleted default sort / group field changes order, not content: ignored as
# today (§4.4), never reported, never a reason to read the list.
IGNORED_ROLES = frozenset({fi.ROLE_SORT, fi.ROLE_GROUP})


def candidates(missing: Iterable[MissingField]) -> list[MissingField]:
    """The missing references FI-4 cares about (every role but sort and
    group)."""
    return [m for m in missing if m.role not in IGNORED_ROLES]


def ref_of(missing: MissingField) -> str:
    """The key a reference is remembered by: its field ID, or the saved name
    no list could place."""
    return missing.field_id or missing.name


@dataclass(frozen=True)
class DeletedFields:
    """What a request's confirmed deletions mean for the widget."""

    blocked_reason: str | None = None
    missing_fields: tuple[str, ...] = ()
    missing_detail_fields: tuple[str, ...] = ()
    missing_title_field: str | None = None
    inactive_missing_fields: tuple[str, ...] = ()
    # Every confirmed-deleted reference (IDs, or names), whatever its role.
    deleted_refs: frozenset[str] = field(default_factory=frozenset)

    @property
    def blocked(self) -> bool:
        return self.blocked_reason is not None

    def response_keys(self) -> dict[str, Any]:
        """The keys every widget response carries (`DeletedFieldsKeys`)."""
        return {
            "missing_fields": list(self.missing_fields),
            "missing_detail_fields": list(self.missing_detail_fields),
            "missing_title_field": self.missing_title_field,
            "inactive_missing_fields": list(self.inactive_missing_fields),
        }

    def blocked_keys(self) -> dict[str, Any]:
        """`personalize_blocked` + `blocked_reason` for a blocked response:
        the 512c003 frontend shows its generic blocked message for any
        reason it doesn't know, as long as `personalize_blocked` is true."""
        if not self.blocked:
            return {}
        return {"personalize_blocked": True, "blocked_reason": self.blocked_reason}


NOTHING_DELETED = DeletedFields()


def _add(out: list[str], name: str) -> None:
    if name not in out:
        out.append(name)


def decide(missing: Iterable[MissingField], deleted_refs: Iterable[str]) -> DeletedFields:
    """Pure: the decision for the references in `missing` whose key is in
    `deleted_refs` (confirmed deleted). Precedence (§4.4): the program field
    keeps `program_field_missing`, every other blocking role gives
    `field_missing`; `missing_fields` lists all blocking ones either way."""
    deleted = frozenset(deleted_refs)
    blocking: list[str] = []
    detail: list[str] = []
    inactive: list[str] = []
    title: str | None = None
    program = False
    confirmed: set[str] = set()
    for item in candidates(missing):
        ref = ref_of(item)
        if ref not in deleted:
            continue
        confirmed.add(ref)
        if not item.active:
            _add(inactive, item.name)
        elif item.role == fi.ROLE_DRILLDOWN_DETAIL:
            _add(detail, item.name)
        elif item.role == fi.ROLE_DRILLDOWN_TITLE:
            title = title or item.name
        else:
            _add(blocking, item.name)
            program = program or item.role == fi.ROLE_PROGRAM
    if program:
        reason: str | None = PROGRAM_FIELD_MISSING
    elif blocking:
        reason = FIELD_MISSING
    else:
        reason = None
    return DeletedFields(
        blocked_reason=reason,
        missing_fields=tuple(blocking),
        missing_detail_fields=tuple(detail),
        missing_title_field=title,
        inactive_missing_fields=tuple(inactive),
        deleted_refs=frozenset(confirmed),
    )


def read_just_now(field_list: FieldList | None, ttl_seconds: float, now: datetime | None = None) -> bool:
    """Was this list read from Airtable within the last `ttl_seconds`? A
    list with no read time is not."""
    if field_list is None or field_list.read_at is None:
        return False
    read_at = field_list.read_at
    if read_at.tzinfo is None:
        read_at = read_at.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return now - read_at <= timedelta(seconds=ttl_seconds)


def _replan(
    resolution: ReadResolution,
    fresh: FieldList,
    *,
    settings: Mapping[str, Any],
    field_names: Mapping[str, Any] | None,
    widget_type: str | None,
    check_sync: bool,
) -> ReadResolution:
    """The read resolved again with the fresh list (a field the stale list
    lacked may be there after all, and is then read correctly). Keeps the
    request's one-refresh bound: the new `FieldIdRead` counts as refreshed."""
    replanned = plan_read(
        settings,
        field_names,
        fresh,
        list_status="ok",
        widget_type=widget_type,
        check_sync=check_sync,
        # No record means the list came with the widget's own token (the
        # editor preview), the only way a list is used without one.
        own_list=field_names is None,
    )
    old = resolution.id_read
    if replanned.id_read is not None and old is not None:
        replanned.id_read.refresh_list = old.refresh_list
        replanned.id_read.refreshed = old.refreshed
        replanned.id_read.retried = old.retried
        replanned.id_read.deleted_ids = old.deleted_ids
    return replanned


async def confirm_deleted(
    airtable_service: Any,
    resolution: ReadResolution,
    *,
    url: str,
    settings: Mapping[str, Any],
    field_names: Mapping[str, Any] | None,
    widget_type: str | None = None,
    check_sync: bool = False,
    marker_link: str | None = None,
) -> tuple[ReadResolution, DeletedFields]:
    """Decide, for one request, which missing references are really deleted.

    No missing reference (the steady state): nothing, no call. Otherwise,
    in order:

    1. `marker_link` given and every reference remembered: decided from the
       memory, no Airtable call;
    2. the list the resolve step used was read just now: decided from it;
    3. else the request's one live list read (`refresh_once`). None (a
       recent failure, the cache off, the read failed): nothing is blocked.
       Otherwise the read is resolved again with the fresh list and decided
       from it.

    `settings` / `field_names` are what the resolve step got (to resolve
    again). With `marker_link`, the answer of 2 or 3 is remembered. Returns
    the resolution the read must use and the decision."""
    id_read = resolution.id_read
    if id_read is None:
        return resolution, NOTHING_DELETED
    found = candidates(resolution.missing)
    if not found:
        return resolution, NOTHING_DELETED
    refs = {ref_of(item) for item in found}

    if marker_link:
        known = await airtable_service.deleted_fields_known(marker_link, url)
        if refs <= known.keys():
            return resolution, decide(found, {ref for ref in refs if known[ref]})

    ttl = airtable_service._settings.AIRTABLE_CACHE_NEGATIVE_TTL_SECONDS
    if read_just_now(id_read.field_list, ttl):
        outcome = resolution
    else:
        fresh = await id_read.refresh_once()
        if fresh is None:
            return resolution, NOTHING_DELETED
        outcome = _replan(
            resolution,
            fresh,
            settings=settings,
            field_names=field_names,
            widget_type=widget_type,
            check_sync=check_sync,
        )
    confirmed = candidates(outcome.missing)
    deleted = {ref_of(item) for item in confirmed}
    if marker_link:
        await airtable_service.remember_deleted_fields(
            marker_link, url, {ref: ref in deleted for ref in refs | deleted}
        )
    return outcome, decide(confirmed, deleted)


async def confirm_from_rejection(
    airtable_service: Any,
    resolution: ReadResolution,
    *,
    url: str,
    settings: Mapping[str, Any],
    field_names: Mapping[str, Any] | None,
    widget_type: str | None = None,
    marker_link: str | None = None,
) -> DeletedFields | None:
    """The backstop (§4.3 "Retry once", case (b)): the records read itself
    got Airtable's 422 for an ID the request's fresh list no longer has
    (`id_read.deleted_ids`). Decides from that fresh list (resolving the read
    again with it) and remembers the answer like `confirm_deleted`. None when
    nothing was found that way."""
    id_read = resolution.id_read
    if id_read is None or not id_read.deleted_ids or id_read.field_list is None:
        return None
    replanned = _replan(
        resolution,
        id_read.field_list,
        settings=settings,
        field_names=field_names,
        widget_type=widget_type,
        check_sync=False,
    )
    confirmed = candidates(replanned.missing)
    deleted = {ref_of(item) for item in confirmed}
    if not deleted:
        return None
    if marker_link:
        await airtable_service.remember_deleted_fields(
            marker_link, url, {ref: True for ref in deleted}
        )
    return decide(confirmed, deleted)


def without_deleted(values: Iterable[Any], decision: DeletedFields) -> list[Any]:
    """`values` (resolved references) minus the confirmed-deleted ones."""
    return [value for value in values if value not in decision.deleted_refs]


__all__ = [
    "FIELD_MISSING",
    "DeletedFields",
    "NOTHING_DELETED",
    "candidates",
    "confirm_deleted",
    "confirm_from_rejection",
    "decide",
    "read_just_now",
    "ref_of",
    "without_deleted",
]
