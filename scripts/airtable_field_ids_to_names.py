"""
Turn Airtable widgets' saved field IDs back into field NAMES
(plan_airtable_field_ids_2026-11-26.md F16, §4.6;
design_airtable_field_ids_fi5_refresh_hook_2026-12-01.md §5).

Why: once AIRTABLE_FIELD_ID_CONVERSION has been on, code from before the
field ID arc must not run against that database. It reads `fldXXX` as a
field name, so a Metric's sum field matches nothing (a sum of 0) and Table
columns come back empty, with no error. Before ANY backend or frontend
rollback past this arc: turn the flag off, run this with --apply, then roll
back.

Each saved field ID becomes its field's current name, taken from the
widget's own `fieldNames` (kept current by the cache refresh hook and by
reads). No Airtable call. Names are left as they are; `fieldNames` itself is
kept (code from before the arc ignores it; the new code uses it again as
the token record). An ID `fieldNames` doesn't know stays an ID and is
reported, never guessed (outcome `unknown`: the widget needs an editor).

DRY RUN BY DEFAULT: writes nothing, reports per widget what would change.
--apply writes, one conditional write per widget (the row is written only
if it is still what was read; one retry), and skips a widget an editor
holds the edit lock on (`locked`: run again once they are done). --apply
REFUSES while AIRTABLE_FIELD_ID_CONVERSION is on (owner, 2026-12-02):
reads, config saves and the cache refresh hook would convert the widgets
straight back. A dry run with the flag on still reports, with a warning.
Running it twice changes nothing the second time.

Prints the database host and the flag value before anything else. Never
prints a connection string or a token. Exit code 1 when any widget `failed`
or kept an `unknown` ID, 2 when it refuses, else 0.

Run from renphil-hub-backend/ with the backend's own `.env`:

  Dry run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_to_names
  One:      PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_to_names --link <link>
  Apply:    PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.airtable_field_ids_to_names --apply
"""

from __future__ import annotations

import argparse
import copy
import sys
from collections import Counter
from typing import Any, TextIO

from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2
from app.helpers import airtable_field_ids as fi
from app.services.airtable_field_id_sync import FAILED, LOCKED, UNCHANGED, _conditional_write
from app.services.edit_lock_service import is_edit_locked
from scripts.airtable_field_ids_common import (
    FLAG,
    Widget,
    conversion_flag,
    database_host,
    load_widgets,
    print_header,
    print_summary,
    quote,
    read_only,
    widget_line,
)

TITLE = "Airtable field IDs: turn saved field IDs back into field names"

REVERTED = "reverted"  # every saved ID turned back into its name
UNKNOWN = "unknown"  # some ID `fieldNames` doesn't know is left as an ID


def _plan(content: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, str], list[str]]:
    """What to write (None = nothing), what was turned back, the IDs left."""
    new, reverted, unknown = fi.ids_to_names(content, content.get(fi.FIELD_NAMES_KEY))
    return (new if reverted else None), reverted, unknown


def _lines(reverted: dict[str, str], unknown: list[str]) -> list[str]:
    lines = [f"  {fid} -> {quote(name)}" for fid, name in reverted.items()]
    lines += [
        f"  unknown: {fid} is not in fieldNames, left as an ID (an editor must pick the field)"
        for fid in unknown
    ]
    return lines


def _write(db: Any, widget: Widget) -> tuple[str, dict[str, str], list[str]]:
    """One widget, written: the same conditional write as `sync_field_ids`
    (applies only if the row is still what was read), one retry."""
    for _attempt in range(2):
        component = db.query(ComponentV2).filter(ComponentV2.id == widget.id).first()
        if component is None or component.page_content_id is None:
            return FAILED, {}, []
        if is_edit_locked(db, ("component", component.id)):
            return LOCKED, {}, []
        row = db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).first()
        content = row.content if row is not None else None
        if not isinstance(content, dict):
            return FAILED, {}, []
        new, reverted, unknown = _plan(content)
        if new is None:
            return (UNKNOWN if unknown else UNCHANGED), reverted, unknown
        if _conditional_write(db, row.id, copy.deepcopy(content), new):
            db.commit()
            return (UNKNOWN if unknown else REVERTED), reverted, unknown
        db.rollback()
    return LOCKED, {}, []


def run(db: Any, *, apply: bool, link: str | None, out: TextIO) -> int:
    widgets = load_widgets(db, link)
    if link is not None and not widgets:
        print(f"No Airtable widget with link {quote(link)}.", file=out)
        return 1
    counts: Counter = Counter()
    legacy = 0
    for widget in widgets:
        if widget.legacy:
            legacy += 1
            new, reverted, unknown = _plan(widget.content)
            if new is None and not unknown:
                outcome, lines = UNCHANGED, ["  legacy widget (data in props), no saved ID"]
            else:
                # Not written: a legacy row is moved to page_content by its
                # next canvas save; an editor has to look at it.
                outcome = FAILED
                lines = ["  legacy widget (data in props) holding IDs: not written"]
                lines += _lines(reverted, unknown)
        elif not apply:
            if is_edit_locked(db, ("component", widget.id)):
                outcome, lines = LOCKED, ["  an editor holds the edit lock: --apply would skip it"]
            else:
                new, reverted, unknown = _plan(widget.content)
                outcome = UNKNOWN if unknown else (REVERTED if new is not None else UNCHANGED)
                lines = _lines(reverted, unknown)
        else:
            outcome, reverted, unknown = _write(db, widget)
            lines = _lines(reverted, unknown)
            if outcome == LOCKED:
                lines.append("  edit lock held or the row kept changing: not written, run again")
        counts[outcome] += 1
        print(widget_line(outcome, widget), file=out)
        for line in lines:
            print(line, file=out)

    print_summary(out, counts, [("legacy widgets (data in props)", legacy)])
    if not apply:
        print("Dry run: nothing was written.", file=out)
    return 1 if counts.get(FAILED) or counts.get(UNKNOWN) else 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--apply", action="store_true", help="write (needs the flag off)")
    parser.add_argument("--link", default=None, help="only this widget")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, out: TextIO = sys.stdout) -> int:
    args = _parse_args(argv)
    flag = conversion_flag()
    print_header(out, TITLE, host=database_host(), flag=flag, apply=args.apply)
    if flag:
        if args.apply:
            print(f"{FLAG} is on. Turn it off first.", file=out)
            return 2
        print(
            f"Warning: {FLAG} is on. Reads, config saves and the cache refresh hook "
            "would convert these widgets straight back; turn it off before --apply.",
            file=out,
        )
        print("", file=out)

    from app.db_v2.database import SessionLocalV2

    db = SessionLocalV2()
    try:
        if not args.apply:
            read_only(db)
        return run(db, apply=args.apply, link=args.link, out=out)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
