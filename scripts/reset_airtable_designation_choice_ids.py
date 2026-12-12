"""
Clear the Airtable Designation option ids stored by the sync (AI Docs/
plan_airtable_middleware_2026-12-10.md §4.1, phase B-1), in the database
referenced by DATABASE_URL_V2 / PG_V2_* env vars.

When to run it:
  - before pointing a database at a DIFFERENT Airtable base (a test
    middleware, or back from one). Option ids belong to one base, so the
    next run would otherwise fail with "The Designation options don't match
    the stored ones. Is the sync pointed at a different base?";
  - before running the sync WITHOUT the options again on a database that
    holds ids (the source switched back to reading Airtable directly, or the
    options gate turned off). Such a run matches by name and is refused
    while ids are stored ("Designation option ids are stored, but this run
    does not read the Designation options. ..."): its name-based
    fingerprints would otherwise supersede the id-based items and forget
    the remembered answers.

What it does, in ONE transaction:
  1. `airtable_designation_mappings`: `choice_id` and `last_seen_name` set to
     NULL on every row. The next run fills them again by name.
  2. `airtable_sync_items` whose fingerprint is id-based (their payload keeps
     the name-based inputs, `name_fingerprint_inputs`): the fingerprint is
     rewritten to the name-based one. The next run meets them through the
     name alias and upgrades them to the new ids, so open items stay open
     and admins' remembered answers (Skip, Keep, Assign default) are kept
     (owner, 2026-12-12).
Nothing else changes. Warnings about the options themselves (entity
'designation': `designation_added`, `designation_removed`,
`role_not_renamed`) keep the old ids; the next run closes them and raises
what applies to the new base.

Needs scripts/migrate_airtable_designation_ids.py first.

Dry run (DEFAULT) does everything inside the transaction, prints what it
changed, then ROLLS BACK.

Run from renphil-hub-backend/, with the venv python:

  Dry run:   PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.reset_airtable_designation_choice_ids
  Real run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.reset_airtable_designation_choice_ids --commit
"""

from __future__ import annotations

import argparse

from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import AirtableDesignationMappingV2, AirtableSyncItemV2
from app.services.airtable_sync.items import NAME_INPUTS_KEY, fingerprint


def reset(db: Session) -> dict:
    """Clear the ids and put the name-based fingerprints back. Flushes,
    never commits. Returns what changed: `mappings` (designations cleared)
    and `items` ((id, kind, status) rewritten)."""
    cleared: list[str] = []
    for row in db.query(AirtableDesignationMappingV2).order_by(AirtableDesignationMappingV2.id):
        if row.choice_id is None and row.last_seen_name is None:
            continue
        cleared.append(row.designation)
        row.choice_id = None
        row.last_seen_name = None
    rewritten: list[tuple[int, str, str]] = []
    for item in db.query(AirtableSyncItemV2).order_by(AirtableSyncItemV2.id):
        payload = item.payload if isinstance(item.payload, dict) else {}
        if NAME_INPUTS_KEY not in payload:
            continue
        name_fp = fingerprint(item.kind, payload[NAME_INPUTS_KEY])
        if item.fingerprint != name_fp:
            item.fingerprint = name_fp
            rewritten.append((item.id, item.kind, item.status))
    db.flush()
    return {"mappings": cleared, "items": rewritten}


def main() -> None:
    from app.db_v2.database import engine_v2

    parser = argparse.ArgumentParser(description="Clear the Designation option ids stored by the Airtable sync.")
    parser.add_argument("--commit", action="store_true", help="Actually write. Omit for a dry run that rolls back.")
    args = parser.parse_args()

    print("=" * 70)
    print("COMMIT MODE: writes will be made" if args.commit else "DRY RUN: runs every step, then ROLLS BACK")
    print("=" * 70)
    host = (engine_v2.url.host or "").split(".")[0]
    print(f"Target host: {host or '(none)'}  database: {engine_v2.url.database}")

    with engine_v2.connect() as conn:
        trans = conn.begin()
        db = Session(bind=conn)
        try:
            out = reset(db)
        except Exception as exc:
            db.close()
            trans.rollback()
            print(f"\n{exc}\nRolled back: nothing was written.")
            raise SystemExit(1) from exc
        print(f"\nMappings cleared ({len(out['mappings'])}): {', '.join(repr(d) for d in out['mappings']) or 'none'}")
        print(f"Item fingerprints put back to the name-based form: {len(out['items'])}")
        for item_id, kind, status in out["items"]:
            print(f"    item {item_id} ({kind}, {status})")
        db.close()
        if args.commit:
            trans.commit()
            print("\n" + "=" * 70 + "\nChanges committed.\n" + "=" * 70)
        else:
            trans.rollback()
            print("\n" + "=" * 70 + "\nDRY RUN: rolled back, nothing was written. Re-run with --commit to apply.\n" + "=" * 70)


if __name__ == "__main__":
    main()
