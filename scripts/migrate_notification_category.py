"""
One-shot migration: add `notifications.category`, in the database referenced
by DATABASE_URL_V2 / PG_V2_* env vars.

One step:

  ALTER TABLE notifications ADD COLUMN category VARCHAR NULL

WHY A MIGRATION AND NOT JUST A MODEL CHANGE. `notifications` already exists
in the live database, and `create_all(checkfirst=True)` only ever creates
whole tables — it will not add a column to one that is already there.
`NotificationV2.category` is already declared on the model, so without this
script the model and the live schema silently disagree, and the first
request that touches `notifications.category` fails with UndefinedColumn.
Same pattern as `migrate_tab_locked_at.py`.

WHAT THE COLUMN IS FOR. It groups notification `type`s for the bell: every
writer sets one of the NOTIFICATION_CATEGORY_* constants in
`app/db_v2/models/notification.py` ('threads', 'tasks', 'airtable_sync').

NO BACKFILL. Every existing row gets `category = NULL`, which the model
already documents as "NULL on pre-existing rows". No data is written,
changed or deleted; the only statement is the ADD COLUMN above.

SAFE TO RUN MULTIPLE TIMES. The column is probed in the catalog first and
only added if missing, so re-running after a successful run is a no-op.

POSTGRES ONLY, matching scripts/migrate_tab_locked_at.py. The test suite
builds its schema from the models via `create_all` on in-memory SQLite and
never runs this script, so there is nothing to support on SQLite; the script
refuses on any other dialect rather than emitting SQL that would fail
halfway.

Run from renphil-hub-backend/, with the venv python:

  Dry run (default, no writes):
    PYTHONPATH=. python -m scripts.migrate_notification_category

  Real run (writes, against DATABASE_URL_V2):
    PYTHONPATH=. python -m scripts.migrate_notification_category --commit
"""

from __future__ import annotations

import argparse

from sqlalchemy import text

from app.db_v2.database import engine_v2

TABLE = "notifications"
COLUMN = "category"

ADD_COLUMN_SQL = f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} VARCHAR NULL"

COLUMN_EXISTS_SQL = text(
    """
    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_name = :table AND column_name = :column
    )
    """
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Add notifications.category.")
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Actually write changes. Omit for a dry run (default) that only prints the plan.",
    )
    args = parser.parse_args()
    dry_run = not args.commit

    print("=" * 70)
    print("DRY RUN — no writes will be made" if dry_run else "COMMIT MODE — writes will be made")
    print("=" * 70)
    print(f"Connecting to: {engine_v2.url.render_as_string(hide_password=True)}")

    if engine_v2.dialect.name != "postgresql":
        print(f"  REFUSING: dialect is {engine_v2.dialect.name!r}, not 'postgresql'.")
        raise SystemExit(1)

    with engine_v2.connect() as conn:
        # Guard against pointing this at the wrong database entirely: if
        # `notifications` is not here, adding a column to it is not the
        # problem to solve.
        if not engine_v2.dialect.has_table(conn, TABLE):
            print(f"  REFUSING: table {TABLE!r} does not exist. Is this the right database?")
            raise SystemExit(1)

        exists = bool(
            conn.execute(COLUMN_EXISTS_SQL, {"table": TABLE, "column": COLUMN}).scalar()
        )
        print("\nPlan:")
        print(f"  - {TABLE}.{COLUMN} column: {'already exists' if exists else 'will be added'}")

    if exists:
        print("\nNothing to do — already up to date.")
        return

    if dry_run:
        print("\nWould run:")
        print(f"    {ADD_COLUMN_SQL};")
        print("\n" + "=" * 70)
        print("This was a DRY RUN — nothing was written. Re-run with --commit to apply.")
        print("=" * 70)
        return

    with engine_v2.begin() as conn:
        conn.execute(text(ADD_COLUMN_SQL))
        print(f"    ran: {ADD_COLUMN_SQL}")

    with engine_v2.connect() as conn:
        print(
            f"\nVerified: {TABLE}.{COLUMN} present = "
            f"{bool(conn.execute(COLUMN_EXISTS_SQL, {'table': TABLE, 'column': COLUMN}).scalar())}"
        )

    print("\n" + "=" * 70)
    print("Changes committed.")
    print("=" * 70)


if __name__ == "__main__":
    main()
