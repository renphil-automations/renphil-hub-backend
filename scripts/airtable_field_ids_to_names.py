"""
Turn Airtable widgets' saved field IDs back into field NAMES
(plan_airtable_field_ids_2026-11-26.md F16, §4.6;
design_airtable_field_ids_fi5_refresh_hook_2026-12-01.md §5;
plan_airtable_field_ids_gap_fixes_2026-12-04.md §4, GF-2 G2.1).

Why: once AIRTABLE_FIELD_ID_CONVERSION has been on, code from before the
field ID arc must not run against that database. It reads `fldXXX` as a
field name, so a Metric's sum field matches nothing (a sum of 0) and Table
columns come back empty, with no error. Before ANY backend or frontend
rollback past this arc: turn the flag off (here and on the deployed
backend), run this with --apply until it exits 0, then roll back.

Each saved field ID becomes its field's CURRENT name, checked against the
table's LIVE field list (owner D3, 2026-12-04): one schema read per base
and token per run, with the widget's OWN token. The stored `fieldNames` can
be stale (a field renamed, then a new field given the old name: the stale
name would point the rolled-back widget at the new field, silently), so it
is not trusted on its own:

* an ID the live list has: its current name (`reverted`; the line says when
  `fieldNames` had another name);
* an ID the live list lacks (deleted in Airtable): left as an ID, its last
  known name from `fieldNames` printed, never written as a name
  (`deleted`: an editor has to pick the field);
* no live list (no token, no table in the URL, the token is refused, the
  read failed): nothing written (`unverified`), unless
  `--allow-stored-names`, which takes the names from `fieldNames` unchecked
  and says so on the line (an ID `fieldNames` doesn't know is then left and
  reported, `unknown`).

Names are left as they are; `fieldNames` itself is kept (code from before
the arc ignores it; the new code uses it again as the token record).

DRY RUN BY DEFAULT: writes nothing, to the database or to the shared cache,
and reports per widget what would change. --apply writes, one conditional
write per widget (the row is written only if it is still what was read; one
retry), and skips a widget an editor holds the edit lock on, on the widget
or on anything above it (`locked`: run again once they are done). --apply
REFUSES (exit 2) while AIRTABLE_FIELD_ID_CONVERSION is on in this
environment, and unless `--server-flag off` says the deployed backend has
it off too (the script can't see the deployed backend: look it up on Render
first): reads, config saves and the cache refresh hook would convert the
widgets straight back. A dry run with the flag on still reports, with a
warning. Running it twice changes nothing the second time.

A widget that raises is rolled back and reported `failed` with the error's
class only (never its message: it can quote the stored row, token
included); the run goes on. It stops early only after three database
connection errors in a row, and says so.

Prints the database host and both flag values before anything else. Never
prints a connection string or a token. The summary ends with how many
widgets still hold IDs ("do not roll back yet" while any do). Exit code 1
while any widget is `deleted`, `unverified`, `unknown`, `locked` or
`failed` (or the run stopped early), 2 when it refuses, else 0.

Run from renphil-hub-backend/ with the backend's own `.env`:

  Dry run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_to_names
  One:      PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_to_names --link <link>
  Apply:    PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_to_names --apply --server-flag off
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any, TextIO

from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2
from app.helpers import airtable_field_ids as fi
from app.helpers.airtable_field_ids import FieldList
from app.services.airtable_field_id_sync import (
    FAILED,
    LOCKED,
    NO_PERMISSION,
    UNCHANGED,
    _conditional_write,
)
from app.services.edit_lock_service import is_edit_locked
from app.services.gridstack_service import airtable_table_of
from scripts.airtable_field_ids_common import (
    FLAG,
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

TITLE = "Airtable field IDs: turn saved field IDs back into field names"

REVERTED = "reverted"  # every saved ID turned back into its name
DELETED = "deleted"  # some ID the live list lacks is left as an ID
UNVERIFIED = "unverified"  # no live list: nothing written
UNKNOWN = "unknown"  # (--allow-stored-names) some ID `fieldNames` doesn't know is left

# The outcomes after which the widget still holds an ID: exit code 1.
STILL_HOLDING = frozenset({DELETED, UNVERIFIED, UNKNOWN, LOCKED, FAILED})


@dataclass
class _Names:
    """Where this widget's names come from in this run."""

    # `{id: [name]}` for `ids_to_names` (the shape of `fieldNames`).
    mapping: dict[str, Any]
    # The live list the names come from; None with --allow-stored-names.
    live: FieldList | None


def _live_mapping(field_list: FieldList) -> dict[str, list[str]]:
    return {info.id: [info.name] for info in field_list.fields}


async def _names_for(
    reads: ListReads, content: dict[str, Any], token: str, *, allow_stored: bool
) -> tuple[_Names | None, list[str]]:
    """The live field list's names for this widget, read with its own token;
    or, without one, the stored `fieldNames` (only with
    --allow-stored-names) or None (nothing may be written)."""
    table = airtable_table_of(content.get("sourceUrl"))
    if table is None:
        why = "no Airtable table in its source URL"
    elif not token:
        why = "no token saved"
    else:
        field_list, status = await reads.get(table[0], table[1], token)
        if field_list is not None:
            return _Names(_live_mapping(field_list), field_list), []
        if status == NO_PERMISSION:
            why = "the widget's token cannot read the table schema (schema.bases:read)"
        else:
            why = f"the live field list could not be read ({status})"
    if allow_stored:
        return _Names(dict(content.get(fi.FIELD_NAMES_KEY) or {}), None), [
            f"  {why}: names taken from the stored fieldNames, NOT checked (--allow-stored-names)"
        ]
    return None, [
        f"  {why}: no live field list, nothing written "
        "(fix the token, or pass --allow-stored-names to use the stored fieldNames unchecked)"
    ]


def _decide(
    content: dict[str, Any], names: _Names
) -> tuple[dict[str, Any] | None, str, list[str]]:
    """What to write (None = nothing), the outcome and the report lines.
    `ids_to_names` stays pure: it gets a name map, never does I/O."""
    new, reverted, left = fi.ids_to_names(content, names.mapping)
    stored = fi.current_field_names(content.get(fi.FIELD_NAMES_KEY))
    if names.live is not None:
        # Airtable keeps names unique per table; never write a name two
        # fields of the list share.
        taken: Counter = Counter(info.name for info in names.live.fields)
        shared = sorted({name for name in reverted.values() if taken[name] > 1})
        if shared:
            return None, FAILED, [
                f"  two fields of the live list are named {quote(name)}: not written"
                for name in shared
            ]
    lines: list[str] = []
    for fid, name in reverted.items():
        line = f"  {fid} -> {quote(name)}"
        if names.live is not None and stored.get(fid) not in (None, name):
            line += f" (fieldNames said {quote(stored[fid])})"
        lines.append(line)
    for fid in left:
        if names.live is not None:
            lines.append(
                f"  deleted: {fid} is not in the live field list (last known name "
                f"{quote(stored.get(fid) or '?')}), left as an ID (an editor must pick the field)"
            )
        else:
            lines.append(
                f"  unknown: {fid} is not in fieldNames, left as an ID (an editor must pick the field)"
            )
    if left:
        outcome = DELETED if names.live is not None else UNKNOWN
    else:
        outcome = REVERTED if reverted else UNCHANGED
    return (new if reverted else None), outcome, lines


def _stored_lines(content: dict[str, Any]) -> tuple[bool, list[str]]:
    """A legacy widget's report (never written): what `fieldNames` says."""
    _new, reverted, unknown = fi.ids_to_names(content, content.get(fi.FIELD_NAMES_KEY))
    lines = [f"  {fid} -> {quote(name)} (stored fieldNames)" for fid, name in reverted.items()]
    lines += [f"  unknown: {fid} is not in fieldNames" for fid in unknown]
    return bool(reverted or unknown), lines


def _stored_token(content: dict[str, Any]) -> str:
    """The stored `pat` as stored (clear or ciphertext), stripped. Only for
    "did it change" comparisons; never sent to Airtable, never printed."""
    pat = content.get("pat")
    return pat.strip() if isinstance(pat, str) else ""


def _write(db: Any, widget: Widget, names: _Names) -> tuple[str, list[str]]:
    """One widget, written: the same conditional write as `sync_field_ids`
    (applies only if the row is still what was read), one retry."""
    for _attempt in range(2):
        component = db.query(ComponentV2).filter(ComponentV2.id == widget.id).first()
        if component is None or component.page_content_id is None:
            return FAILED, ["  the widget is gone or has no stored data row"]
        row = db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).first()
        content = row.content if row is not None else None
        if not isinstance(content, dict):
            return FAILED, ["  the stored data is not readable"]
        # The STORED values, raw with raw (either may be ciphertext,
        # plan_airtable_pat_encryption_2026-12-08.md §4.6): the bytes change
        # exactly when the token does, since a token is encrypted only when
        # it changes. Never the decrypted `widget.token` against a raw value.
        if (
            airtable_table_of(content.get("sourceUrl"))
            != airtable_table_of(widget.content.get("sourceUrl"))
            or _stored_token(content) != _stored_token(widget.content)
        ):
            # The names were checked against another table or token.
            return LOCKED, ["  its table or token changed while the script ran: not written, run again"]
        new, outcome, lines = _decide(content, names)
        if new is None:
            return outcome, lines
        if is_edit_locked(db, ("component", component.id)):
            return LOCKED, ["  an editor holds the edit lock: not written, run again"]
        if _conditional_write(db, row.id, copy.deepcopy(content), new):
            db.commit()
            return outcome, lines
        db.rollback()
    return LOCKED, ["  the row kept changing: not written, run again"]


async def _one(
    db: Any, reads: ListReads, widget: Widget, *, apply: bool, allow_stored: bool
) -> tuple[str, list[str]]:
    if widget.legacy:
        holds, lines = _stored_lines(widget.content)
        if not holds:
            return UNCHANGED, ["  legacy widget (data in props), no saved ID"]
        # Not written: a legacy row is moved to page_content by its next
        # canvas save; an editor has to look at it.
        return FAILED, ["  legacy widget (data in props) holding IDs: not written"] + lines
    if not fi.holds_field_ids(widget.content):
        return UNCHANGED, []  # no read needed
    if is_edit_locked(db, ("component", widget.id)):
        if apply:
            return LOCKED, ["  an editor holds the edit lock: not written, run again"]
        return LOCKED, ["  an editor holds the edit lock: --apply would skip it"]
    names, lines = await _names_for(reads, widget.content, widget.token, allow_stored=allow_stored)
    if names is None:
        return UNVERIFIED, lines
    if not apply:
        _new, outcome, more = _decide(widget.content, names)
        return outcome, lines + more
    outcome, more = _write(db, widget, names)
    return outcome, lines + more


async def run(
    db: Any,
    service: Any,
    *,
    apply: bool,
    link: str | None,
    out: TextIO,
    allow_stored_names: bool = False,
    sleep: Any = asyncio.sleep,
) -> int:
    """The work after the header; returns the exit code. `db` is a
    session, `service` an AirtableService (both injected by the tests)."""
    widgets = load_widgets(db, link)
    if link is not None and not widgets:
        print(f"No Airtable widget with link {quote(link)}.", file=out)
        return 1
    # A dry run writes nothing to the shared cache either (G2.7).
    reads = ListReads(db, service, sleep, write_cache=apply)
    counts: Counter = Counter()
    legacy = 0
    holding = 0
    processed = 0
    streak = FailureStreak()

    for widget in widgets:
        processed += 1
        error: BaseException | None = None
        try:
            outcome, lines = await _one(
                db, reads, widget, apply=apply, allow_stored=allow_stored_names
            )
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
        if outcome in STILL_HOLDING and fi.holds_field_ids(widget.content):
            holding += 1
        counts[outcome] += 1
        print(widget_line(outcome, widget), file=out)
        for line in lines:
            print(line, file=out)
        if streak.record(error):
            print("", file=out)
            print(streak.stop_line(), file=out)
            break

    skipped = widgets[processed:] if streak.stopped else []
    holding += sum(1 for w in skipped if fi.holds_field_ids(w.content))
    print_summary(
        out,
        counts,
        [("legacy widgets (data in props)", legacy), ("schema reads", reads.calls)],
    )
    if skipped:
        print(f"  not processed: {len(skipped)}", file=out)
    if not apply:
        print("Dry run: nothing was written (database or cache).", file=out)
        print(f"{holding} widgets would still hold IDs after --apply", file=out)
    else:
        print(f"{holding} widgets still hold IDs", file=out)
    if holding:
        print("Do not roll back yet.", file=out)
    blocking = any(counts.get(outcome) for outcome in STILL_HOLDING)
    return 1 if blocking or streak.stopped else 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=TITLE)
    add_common_arguments(parser, apply_help="write (needs the flag off here AND --server-flag off)")
    parser.add_argument(
        "--allow-stored-names",
        action="store_true",
        help=(
            "when a widget's live field list can't be read, take the names from its "
            "stored fieldNames, unchecked (otherwise it is left as it is: unverified)"
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, out: TextIO = sys.stdout) -> int:
    args = _parse_args(argv)
    flag = conversion_flag()
    server_flag = parse_server_flag(args.server_flag)
    print_header(
        out, TITLE, host=database_host(), flag=flag, apply=args.apply, server_flag=server_flag
    )
    if args.apply:
        if refuse_apply(out, local_flag=flag, server_flag=server_flag, needed=False):
            return 2
    elif flag or server_flag:
        print(
            f"Warning: {FLAG} is on. Reads, config saves and the cache refresh hook "
            "would convert these widgets straight back; turn it off before --apply.",
            file=out,
        )
        print("", file=out)

    from app.db_v2.database import SessionLocalV2
    from app.dependencies import get_airtable_service

    db = SessionLocalV2()
    try:
        if not args.apply:
            read_only(db)
        return asyncio.run(
            run(
                db,
                get_airtable_service(),
                apply=args.apply,
                link=args.link,
                out=out,
                allow_stored_names=args.allow_stored_names,
            )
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
