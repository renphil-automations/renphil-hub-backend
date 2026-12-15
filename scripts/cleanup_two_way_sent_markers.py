"""
Tidy the 2-way sync's OLD "sent row" entries (AI Docs/
plan_airtable_middleware_2026-12-10.md §5.3, phase C-2), in the database
referenced by DATABASE_URL_V2 / PG_V2_* env vars.

Why: before the middleware, a row the Hub created in Airtable was remembered
by its copy row id in `airtable_sync_records.hub_sent["row"]` (with keys such
as `row_id`, `simulated`, `program_bridge`), and a later run adopted it. That
design is gone. A row marker now always has an `outcome` ("unknown" or
"simulated") and never a row id (app/services/airtable_sync/sent_markers.py),
and the code IGNORES any `hub_sent["row"]` entry without one. So an old entry
no longer stops a run from sending the same thing again by itself.

What it does, in ONE transaction, on every sync record whose `hub_sent` holds
a "row" entry WITHOUT a valid `outcome`:
  - the old "row" entry is removed;
  - the slim marker `"sent_once": {"reason": "old_data", "at": <now>}` is put
    in its place (an existing "sent_once" is kept as it is), so the thing is
    never sent by a run by itself again: it is asked about.
Every other key of `hub_sent` is left exactly as it is. Nothing is deleted
from the table, and no other table is touched.

It also COUNTS, without changing them, the other leftovers of the old design
that the code no longer reads: `move` entries, `program_bridge`,
`cluster_bridge`, HR field entries on `user` records (HR Accept Hub is
withdrawn), and old cluster link entries on `program` records
(`cluster:<Record ID>` entries that carry the bridge "text"; reported as
"cluster_link"). An old link entry is only listed: the code ignores it, so
the next 2-way run compares that link afresh and asks about it, and there is
no "sent once" form for a single link to turn it into.

Only counts and record keys (entity + `hub:<id>` / pair / Record ID) are
printed: never a value, a name or a setting. Of an error only its class and
its first line are printed, without the statement and its parameters (they
hold `hub_sent` values), and with any database URL masked.

Dry run (DEFAULT) does everything inside the transaction, prints what it
changed, then ROLLS BACK.

Run from renphil-hub-backend/, with the venv python, per database, only with
the owner's OK for that database:

  Dry run:   PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.cleanup_two_way_sent_markers
  Real run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.cleanup_two_way_sent_markers --commit
"""

from __future__ import annotations

import argparse
import re
from datetime import datetime, timezone
from typing import Any

REASON_OLD_DATA = "old_data"
# Old keys the code no longer reads. Counted, never changed.
OTHER_OLD_KEYS = ("move", "program_bridge", "cluster_bridge")
# What an old cluster link entry of a `program` record is reported as.
OLD_CLUSTER_LINK = "cluster_link"
_ERROR_MAX = 300

_URL = re.compile(r"[a-z][a-z0-9+.\-]*://[^\s\"'<>]+", re.IGNORECASE)
_NEON_PASSWORD = re.compile(r"npg_[A-Za-z0-9]+")


def mask(text: Any) -> str:
    """The text with every URL (a database URL above all) and every Neon
    password replaced."""
    return _NEON_PASSWORD.sub("<REDACTED>", _URL.sub("<REDACTED_URL>", str(text)))


def safe_error(exc: BaseException) -> str:
    """What may be printed of an error: the first line of the driver's own
    message, masked and cut short. Never the statement or its parameters
    (SQLAlchemy appends them, and the parameters are `hub_sent` values:
    names, emails), never a later line (a driver's DETAIL quotes row
    values)."""
    text = str(getattr(exc, "orig", None) or exc)
    for cut in ("[SQL:", "[parameters:"):
        text = text.split(cut)[0]
    lines = text.strip().splitlines()
    return mask(lines[0].strip() if lines else "")[:_ERROR_MAX]


def _markers() -> Any:
    """The app's marker rules. Imported on first use, never at import
    time: importing the app reads the settings, and a failure there must end
    as one masked line (`main`), not as a traceback."""
    from app.services.airtable_sync import sent_markers

    return sent_markers


def clean_hub_sent(hub_sent: Any, *, now: str) -> tuple[Any, bool]:
    """One record's `hub_sent` → (what it should be, whether it changed).

    Changed only when it is a dict whose "row" entry is old (present, and not
    a marker with a valid `outcome`): that entry goes, and "sent_once" is set
    unless a slim marker is there already. Pure: the input is not modified."""
    sent_markers = _markers()
    if not isinstance(hub_sent, dict) or sent_markers.ROW not in hub_sent:
        return hub_sent, False
    if sent_markers.marker_of(hub_sent) is not None:
        return hub_sent, False  # a current marker: not ours to touch
    out = {k: v for k, v in hub_sent.items() if k != sent_markers.ROW}
    if sent_markers.sent_once_of(hub_sent) is None:
        out[sent_markers.SENT_ONCE] = {"reason": REASON_OLD_DATA, "at": now}
    return out, True


def other_old_keys(entity: str, hub_sent: Any) -> list[str]:
    """The names of the old keys the code no longer reads on this record
    (report only). For a `user` record: every dict entry (an HR field an
    Accept Hub sent), reported as "hr". For a `program` record: a cluster
    link entry of the old design, reported as "cluster_link"."""
    if not isinstance(hub_sent, dict):
        return []
    sent_markers = _markers()
    found = [k for k in OTHER_OLD_KEYS if k in hub_sent]
    kept = (sent_markers.ROW, sent_markers.SENT_ONCE)  # keys of a `user` record that are no old HR entry
    if entity == "user" and any(isinstance(v, dict) for k, v in hub_sent.items() if k not in kept):
        found.append("hr")
    if entity == "program" and any(
        isinstance(k, str) and k.startswith(sent_markers.LINK_PREFIX) and sent_markers.is_old_link_entry(v)
        for k, v in hub_sent.items()
    ):
        found.append(OLD_CLUSTER_LINK)
    return found


def cleanup(db: Any, *, now: str | None = None) -> dict:
    """Apply `clean_hub_sent` to every sync record. Flushes, never commits.
    Returns `changed` ((entity, record key) of each record rewritten) and
    `left` (old key → the (entity, record key) list it was seen on)."""
    from app.db_v2.models.airtable_sync import AirtableSyncRecordV2

    now = now or datetime.now(timezone.utc).isoformat()
    changed: list[tuple[str, str]] = []
    left: dict[str, list[tuple[str, str]]] = {}
    for record in (
        db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.hub_sent.isnot(None)).order_by(AirtableSyncRecordV2.id)
    ):
        new, was_changed = clean_hub_sent(record.hub_sent, now=now)
        if was_changed:
            record.hub_sent = new
            changed.append((record.entity, record.airtable_record_id))
        for key in other_old_keys(record.entity, new):
            left.setdefault(key, []).append((record.entity, record.airtable_record_id))
    db.flush()
    return {"changed": changed, "left": left}


def main() -> None:
    parser = argparse.ArgumentParser(description="Turn the 2-way sync's old sent-row entries into the slim sent_once marker.")
    parser.add_argument("--commit", action="store_true", help="Actually write. Omit for a dry run that rolls back.")
    args = parser.parse_args()

    print("=" * 70)
    print("COMMIT MODE: writes will be made" if args.commit else "DRY RUN: runs every step, then ROLLS BACK")
    print("=" * 70)
    try:
        _markers()  # the app's import, inside the try
        from sqlalchemy.orm import Session

        from app.db_v2.database import engine_v2

        host = (engine_v2.url.host or "").split(".")[0]
        print(f"Target host: {host or '(none)'}")
        with engine_v2.connect() as conn:
            trans = conn.begin()
            db = Session(bind=conn)
            try:
                out = cleanup(db)
            except Exception:
                db.close()
                trans.rollback()
                raise
            print(f"\nOld sent-row entries turned into sent_once: {len(out['changed'])}")
            for entity, key in out["changed"]:
                print(f"    {entity}  {key}")
            for name in sorted(out["left"]):
                print(f"\nOld '{name}' entries left as they are (the code does not read them): {len(out['left'][name])}")
                for entity, key in out["left"][name]:
                    print(f"    {entity}  {key}")
            db.close()
            if args.commit:
                trans.commit()
                print("\n" + "=" * 70 + "\nChanges committed.\n" + "=" * 70)
            else:
                trans.rollback()
                print("\n" + "=" * 70 + "\nDRY RUN: rolled back, nothing was written. Re-run with --commit to apply.\n" + "=" * 70)
    except Exception as exc:  # never a traceback: it could carry the database URL
        print(f"\nFailed ({type(exc).__name__}): {safe_error(exc)}")
        print("No commit was confirmed. Run the dry run again to see the state of the database.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
