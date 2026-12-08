"""`sync_field_ids`: the server's own write of an Airtable widget's field IDs
(plan_airtable_field_ids_2026-11-26.md §4.5, FI-2).

With F14 a rename changes nothing that is saved. What the server still
writes, through this one function used by every trigger:

1. a field list read with the widget's OWN token (§4.2's token rule);
2. while `AIRTABLE_FIELD_ID_CONVERSION` is on, every §3 setting still
   holding a name the list can place becomes that field's ID (F15);
3. `fieldNames` (F1): each referenced ID's current name first, its older
   names behind (the aliases old tabs need, F12); on a Table that shows
   every field, every field of the table (recommendation e). On a widget
   still holding names, a refused read (`no_permission`) REMOVES it: it is
   the record that this widget's token read the list (recommendation f);
4. no write when nothing changed; otherwise ONE conditional write of the
   component's `PageContentV2` row (below), touching only the §3 settings
   and `fieldNames`.

Lock rule per trigger (§4.5 step 5, recommendation c, owner 2026-11-30):
the cache refresh hook and the conversion script (FI-5, `SyncTrigger.JOB`)
and a background read (FI-3) skip a component while
anyone holds its edit lock, an ancestor's or a sub-grid's included
(`edit_lock_service.is_edit_locked`); the config save runs, because its
caller IS the lock holder and has just saved. The editor preview is not a
trigger at all: it never writes (F2). The trigger is a required argument so
a later caller can't pick the rule by accident.

Writing safely (owner, 2026-11-28, "check before writing"): the canvas save
takes no row lock and writes a blob it read earlier, so this function's
write is `UPDATE page_contents SET content = :new WHERE id = :id AND content
= :as_read`. On Postgres the column is JSONB, whose `=` compares values (key
order and whitespace don't matter), so "still what it read" is exact without
a version column (there is none) or a hash. If the row changed in between,
the function reads it again, works again and tries once more, then gives up
with outcome `locked` until the next trigger. Nothing else takes a lock.

No Airtable call is made here: the caller passes `read_field_list`, called
at most once per run.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2
from app.helpers import airtable_field_ids as fi
from app.helpers import secret_box
from app.helpers.airtable_field_ids import FieldList, MissingField
from app.services.edit_lock_service import is_edit_locked
from app.services.gridstack_service import (
    AIRTABLE_LIKE_WIDGET_TYPES,
    airtable_table_of,
)

logger = logging.getLogger(__name__)


class SyncTrigger(str, Enum):
    """Who runs `sync_field_ids`. Decides the lock rule."""

    CONFIG_SAVE = "config_save"  # the lock holder's config PUT (FI-2)
    BACKGROUND_READ = "background_read"  # a widget read (FI-3)
    # FI-5: the cache refresh hook (POST /airtable/cache/refresh, after each
    # widget's warm) and the conversion script's `--apply`
    # (scripts/airtable_field_ids_convert.py).
    JOB = "job"


# Triggers that must not rewrite a widget an editor has open.
_SKIP_WHILE_LOCKED = frozenset({SyncTrigger.BACKGROUND_READ, SyncTrigger.JOB})

# Outcomes (§4.6).
UNCHANGED = "unchanged"  # nothing to write
RENAMED = "renamed"  # only `fieldNames` changed (a rename, or filled the first time)
CONVERTED = "converted"  # at least one saved name became an ID (F15)
MISSING = "missing"  # nothing to write, and a referenced field is gone
NO_PERMISSION = "no_permission"  # the widget's token can't read the field list
LOCKED = "locked"  # edit lock held (job / background read), or the row kept changing
FAILED = "failed"  # no token, no table, legacy `props` data, the read failed

# `(base_id, table_id, api_key, fresh) -> (FieldList | None, status)`, the
# statuses of `AirtableService.get_field_list` / `refresh_field_list`.
# `fresh` asks for a live read with this token (no cache).
FieldListReader = Callable[[str, str, str, bool], "tuple[FieldList | None, str]"]


@dataclass(frozen=True)
class SyncResult:
    outcome: str
    # True when this run wrote the row.
    written: bool = False
    # A current name in `fieldNames` changed: what the Agent indexes under
    # changed, so the caller should queue a re-index (`agent_index_queue`).
    # A pure conversion (names to IDs, same labels) leaves it False.
    labels_changed: bool = False
    # Referenced fields the list doesn't have (any outcome with a list).
    missing: tuple[MissingField, ...] = ()

    @property
    def reindex_needed(self) -> bool:
        return self.written and self.labels_changed


def has_field_names_record(data: Mapping[str, Any] | None) -> bool:
    """Has the server recorded that this widget's own token read the field
    list (§4.2)? `fieldNames` present, possibly empty (a widget that
    references no field)."""
    return isinstance(data, Mapping) and isinstance(data.get(fi.FIELD_NAMES_KEY), Mapping)


def _without_names(data: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != fi.FIELD_NAMES_KEY}


def plan_field_id_sync(
    widget_type: str,
    content: Mapping[str, Any],
    field_list: FieldList | None,
    status: str,
    *,
    convert: bool,
) -> tuple[dict[str, Any] | None, SyncResult]:
    """The pure half of `sync_field_ids`: what to write (None = nothing)
    and the outcome. Never mutates `content`."""
    holds_ids = fi.holds_field_ids(content)
    if field_list is None:
        if status == "no_permission":
            # The token record (recommendation f): a widget holding names
            # goes back to today's name-only path. One holding IDs can't go
            # back to names and keeps its last known labels (§4.3).
            if not holds_ids and fi.FIELD_NAMES_KEY in content:
                return _without_names(content), SyncResult(NO_PERMISSION, written=True)
            return None, SyncResult(NO_PERMISSION)
        return None, SyncResult(FAILED)

    stored_names = fi.clean_field_names(content.get(fi.FIELD_NAMES_KEY))
    resolved = fi.resolve_settings(content, stored_names, field_list)
    new_content = copy.deepcopy(resolved.settings) if convert else copy.deepcopy(dict(content))
    new_names = fi.build_field_names(
        resolved.settings,
        stored_names,
        field_list,
        every_field=fi.shows_every_field(widget_type, content),
    )
    new_content[fi.FIELD_NAMES_KEY] = new_names
    missing = tuple(resolved.missing)

    if new_content == dict(content):
        return None, SyncResult(MISSING if missing else UNCHANGED, missing=missing)

    labels_changed = any(
        new_names[field_id][0] != names[0]
        for field_id, names in stored_names.items()
        if field_id in new_names
    )
    converted = _without_names(new_content) != _without_names(content)
    return new_content, SyncResult(
        CONVERTED if converted else RENAMED,
        written=True,
        labels_changed=labels_changed,
        missing=missing,
    )


def _conditional_write(
    db: Session, page_content_id: int, as_read: dict[str, Any], new: dict[str, Any]
) -> bool:
    """`UPDATE ... WHERE content = <what was read>`: True when it applied.
    JSONB equality on Postgres (see the module docstring)."""
    result = db.execute(
        update(PageContentV2)
        .where(PageContentV2.id == page_content_id)
        .where(PageContentV2.content == as_read)
        .values(content=new)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def sync_field_ids(
    db: Session,
    link: str,
    *,
    trigger: SyncTrigger,
    read_field_list: FieldListReader,
    force_fresh: bool = False,
) -> SyncResult:
    """Convert one widget (setting on) and keep its `fieldNames` current
    (§4.5). See the module docstring for the steps, the lock rule and the
    conditional write.

    `read_field_list` is called at most once, and only once the component
    is known to be readable: with `fresh=True` when the widget has no
    `fieldNames` yet (its token has never been checked) or `force_fresh`
    (the caller changed the token), else cache-first. A retry after a
    concurrent write reuses the same list.

    Commits its own write; on any exception it rolls back and re-raises.
    """
    if not isinstance(trigger, SyncTrigger):
        raise TypeError(f"trigger must be a SyncTrigger, not {trigger!r}")
    list_result: tuple[FieldList | None, str] | None = None
    try:
        for _attempt in range(2):
            component = (
                db.query(ComponentV2).filter(ComponentV2.link == (link or "").strip()).first()
            )
            if component is None or component.type not in AIRTABLE_LIKE_WIDGET_TYPES:
                return SyncResult(FAILED)
            if component.page_content_id is None:
                # Legacy data still in `props` (Dev has none, FI-1; the
                # conversion script's dry run reports Sandbox and prod).
                return SyncResult(FAILED)
            if trigger in _SKIP_WHILE_LOCKED and is_edit_locked(db, ("component", component.id)):
                return SyncResult(LOCKED)
            row = (
                db.query(PageContentV2)
                .filter(PageContentV2.id == component.page_content_id)
                .first()
            )
            content = row.content if row is not None else None
            if not isinstance(content, dict):
                return SyncResult(FAILED)
            as_read = copy.deepcopy(content)
            # The stored token may be ciphertext
            # (plan_airtable_pat_encryption_2026-12-08.md §4.3): read in
            # clear for the field list only. `content` keeps the stored
            # value, so the write below puts the same bytes back. An
            # unreadable token is no token (D4).
            token = secret_box.decrypt_secret(
                content.get("pat"), context=f"component {component.id}"
            )
            token = token.strip() if isinstance(token, str) else ""
            table = airtable_table_of(content.get("sourceUrl"))
            if not token or table is None:
                return SyncResult(FAILED)

            if list_result is None:
                fresh = force_fresh or not has_field_names_record(content)
                list_result = read_field_list(table[0], table[1], token, fresh)
            field_list, status = list_result

            new_content, result = plan_field_id_sync(
                component.type,
                content,
                field_list,
                status,
                convert=bool(get_settings().AIRTABLE_FIELD_ID_CONVERSION),
            )
            if new_content is None:
                return result
            if _conditional_write(db, row.id, as_read, new_content):
                db.commit()
                return result
            # Someone saved in between: start again from what is stored now.
            db.rollback()
        logger.info(
            "Field ID sync gave up after a concurrent write (link=%s trigger=%s)",
            link, trigger.value,
        )
        return SyncResult(LOCKED)
    except Exception:
        db.rollback()
        raise
