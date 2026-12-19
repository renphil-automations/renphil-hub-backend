"""
Convert existing Airtable widgets' saved field NAMES to field IDs, once
(plan_airtable_field_ids_2026-11-26.md F15, §4.6;
design_airtable_field_ids_fi5_refresh_hook_2026-12-01.md §4;
plan_airtable_field_ids_gap_fixes_2026-12-04.md §4, GF-2).

The counterpart of `airtable_field_ids_to_names.py` (F16).

DRY RUN BY DEFAULT: writes nothing, to the database or to the shared cache
(no field list entry, no failure marker), works with
AIRTABLE_FIELD_ID_CONVERSION off, and is meant to be read BEFORE that flag
is turned on (deploy order, plan §6). For each Table, Metric and Chart
widget: one live field list read with the widget's OWN token (one schema
read per base and token per run: Airtable returns every table of the base,
so the other tables are kept from the same response), then the conversion
planned in memory (`plan_field_id_sync(convert=True)`). Reported per widget:
its link, type and outcome, each setting that would change (saved name,
field ID, the field's current name), names the list doesn't have (those
widgets are blocked as deleted fields after the conversion as before it),
`no_permission` (the token lacks schema.bases:read), `locked` (an editor
holds the edit lock, on the widget or on anything above it), `failed` (no
link, no table in the source URL, no token, a legacy widget whose data is
still in `props`, never converted: the count the plan asks for on Sandbox
and prod, or an error). A summary by outcome at the end, always.

--apply writes, through `sync_field_ids(trigger=JOB, force_fresh=True)`:
the same edit-lock rule and conditional write as every other trigger. It
REFUSES (exit 2) unless AIRTABLE_FIELD_ID_CONVERSION is on in this
environment AND `--server-flag on` says the deployed backend has it on too
(the script can't see the deployed backend: look it up on Render first), so
no ID is saved while the flag is off (F15). Safe to run again: a converted
widget reports `unchanged`. A `locked` widget needs no second run: the
cache refresh hook converts it once the editor is done. Queues the Agent
re-index only when a label changed (a pure conversion changes none).

A widget that raises is rolled back and reported `failed` with the error's
class only (never its message: it can quote the stored row, token
included); the run goes on. It stops early only after three database
connection errors in a row, and says so.

Prints the database host and both flag values before anything else. Never
prints a connection string or a token. Pauses between Airtable calls like
the cache walk. Exit code 1 when any widget `failed` (legacy `props`
widgets included), 2 when it refuses, else 0.

Run from renphil-hub-backend/ with the backend's own `.env`:

  Dry run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_convert
  One:      PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_convert --link <link>
  Apply:    PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_convert --apply --server-flag on
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from typing import Any, TextIO

from app.helpers import airtable_field_ids as fi
from app.helpers.airtable_field_ids import FieldList
from app.services.airtable_field_id_sync import (
    FAILED,
    LOCKED,
    NO_PERMISSION,
    SyncTrigger,
    plan_field_id_sync,
    sync_field_ids,
)
from app.services.edit_lock_service import is_edit_locked
from app.services.gridstack_service import airtable_table_of
from scripts.airtable_field_ids_common import (
    FailureStreak,
    ListReads,
    Widget,
    add_common_arguments,
    conversion_flag,
    database_host,
    error_line,
    load_widgets,
    parse_server_flag,
    print_header,
    print_summary,
    quote,
    read_only,
    refuse_apply,
    rollback_quietly,
    widget_line,
)

TITLE = "Airtable field IDs: convert saved field names to field IDs"


def _changes(before: dict[str, Any], after: dict[str, Any] | None, field_list: FieldList | None) -> list[str]:
    """Report lines for each setting a conversion changes, in document
    order: saved name, field ID, the field's current name."""
    if after is None:
        return []
    old = fi.field_references(before)
    new = fi.field_references(after)
    lines: list[str] = []
    if len(old) == len(new) and all(a.key == b.key for a, b in zip(old, new)):
        pairs = [(a, b) for a, b in zip(old, new) if a.name != b.name]
    else:
        # A list collapsed (a name and its own ID both saved): report what
        # each changed key holds now.
        pairs = [(None, b) for b in new if fi.is_field_id(b.name)]
    for was, now in pairs:
        current = field_list.name_of(now.name) if field_list is not None else None
        saved = quote(was.name) if was is not None else "(several)"
        lines.append(
            f"  setting {now.key}: {saved} -> {now.name} (current name {quote(current or '?')})"
        )
    return lines


def _missing_lines(missing: Any) -> list[str]:
    return [
        f"  missing: {quote(m.name)} ({m.role}{', not in use' if not m.active else ''}): "
        "the field list has no such field"
        for m in missing
    ]


async def run(
    db: Any,
    service: Any,
    *,
    apply: bool,
    link: str | None,
    out: TextIO,
    sleep: Any = asyncio.sleep,
    reindex: Any = None,
) -> int:
    """The work after the header; returns the exit code. `db` is a
    session, `service` an AirtableService (both injected by the tests)."""
    if reindex is None:
        from app.services.agent_index_queue import queue_component_reindex as reindex

    widgets = load_widgets(db, link)
    if link is not None and not widgets:
        print(f"No Airtable widget with link {quote(link)}.", file=out)
        return 1
    # A dry run writes nothing to the shared cache either (G2.7).
    reads = ListReads(db, service, sleep, write_cache=apply)
    counts: Counter = Counter()
    legacy = 0
    streak = FailureStreak()

    for widget in widgets:
        error: BaseException | None = None
        try:
            outcome, lines = await _one(db, reads, widget, apply=apply, reindex=reindex)
        except Exception as exc:  # G2.3: one widget never stops the run
            error = exc
            rollback_quietly(db)
            if not apply:
                try:
                    read_only(db)
                except Exception:
                    pass
            outcome, lines = FAILED, [error_line(exc)]
        if widget.legacy:
            legacy += 1
        counts[outcome] += 1
        print(widget_line(outcome, widget), file=out)
        for line in lines:
            print(line, file=out)
        if streak.record(error):
            print("", file=out)
            print(streak.stop_line(), file=out)
            break

    print_summary(
        out,
        counts,
        [
            ("legacy widgets (data in props, counted as failed)", legacy),
            ("schema reads", reads.calls),
        ],
    )
    if streak.stopped:
        print(f"  not processed: {len(widgets) - sum(counts.values())}", file=out)
    if not apply:
        print("Dry run: nothing was written (database or cache).", file=out)
    return 1 if counts.get(FAILED) or streak.stopped else 0


async def _one(
    db: Any, reads: ListReads, widget: Widget, *, apply: bool, reindex: Any
) -> tuple[str, list[str]]:
    if widget.legacy:
        return FAILED, ["  legacy widget: its data is still in props, so it is not converted"]
    if not widget.link.strip():
        # --apply writes by link, so it could not write this one either.
        return FAILED, ["  no link: the widget can't be written by link"]
    table = airtable_table_of(widget.content.get("sourceUrl"))
    if table is None:
        return FAILED, ["  no Airtable table in its source URL"]
    if not widget.token:
        if widget.token_unreadable:
            return FAILED, ["  the saved token can't be read here (encrypted with a key not configured)"]
        return FAILED, ["  no token saved"]
    if is_edit_locked(db, ("component", widget.id)):
        return LOCKED, ["  an editor holds the edit lock: left for the cache refresh hook"]

    field_list, status = await reads.get(table[0], table[1], widget.token)
    new_content, planned = plan_field_id_sync(
        widget.type, widget.content, field_list, status, convert=True
    )
    lines = _changes(widget.content, new_content, field_list)
    lines += _missing_lines(planned.missing)
    if planned.outcome == NO_PERMISSION:
        lines.append("  the widget's token cannot read the table schema (schema.bases:read)")
    elif field_list is None:
        lines.append(f"  the field list could not be read ({status})")
    if not apply:
        return planned.outcome, lines

    def _reader(base_id: str, table_id: str, api_key: str, fresh: bool):
        # The list this run read with this token for this table; anything
        # else (the row changed in between) gets no list.
        if (base_id, table_id) != table or (api_key or "").strip() != widget.token:
            return None, FAILED
        return field_list, status

    result = sync_field_ids(
        db, widget.link, trigger=SyncTrigger.JOB, read_field_list=_reader, force_fresh=True
    )
    if result.outcome == LOCKED:
        lines.append("  edit lock held or the row kept changing: not written")
    if result.reindex_needed:
        try:
            await reindex([widget.id])
        except Exception as exc:  # best effort, never changes the outcome
            lines.append(f"  Agent re-index could not be queued: {type(exc).__name__}")
    return result.outcome, lines


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=TITLE)
    add_common_arguments(parser, apply_help="write (needs the flag on here AND --server-flag on)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, out: TextIO = sys.stdout) -> int:
    args = _parse_args(argv)
    flag = conversion_flag()
    server_flag = parse_server_flag(args.server_flag)
    print_header(
        out, TITLE, host=database_host(), flag=flag, apply=args.apply, server_flag=server_flag
    )
    if args.apply and refuse_apply(out, local_flag=flag, server_flag=server_flag, needed=True):
        return 2

    from app.db_v2.database import SessionLocalV2
    from app.dependencies import get_airtable_service

    db = SessionLocalV2()
    try:
        if not args.apply:
            read_only(db)
        return asyncio.run(
            run(db, get_airtable_service(), apply=args.apply, link=args.link, out=out)
        )
    except Exception as exc:
        # Outside any one widget (the widget list, the session): the class
        # only, like a widget's error.
        print(error_line(exc, run=True), file=out)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
