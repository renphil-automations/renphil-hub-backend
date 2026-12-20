"""
One-shot migration: a person's "Sync to Airtable" setting, in the database
referenced by DATABASE_URL_V2 / PG_V2_* env vars (2-way plan D20; middleware
plan AI Docs/plan_airtable_middleware_2026-12-10.md §5.9, phase C-4).

  users.send_to_airtable  BOOLEAN NULL, no default
      NULL  = not decided (a 2-way run asks about the person)
      TRUE  = on
      FALSE = off (never sent to Airtable, never asked about)

It is read only for a person with no Airtable record.

What a run does:

  Column absent
      Add it. Every row reads NULL. Then set FALSE for the people an admin
      already kept in the Hub after "deleted from Airtable" (owner,
      2026-12-20, the plan's C-d): a live person with no Airtable record
      who is the subject of a `user_deleted` sync item answered "keep" or
      "remove_synced_access". Those answers removed the person's Airtable
      link, so without this a 2-way run would offer to create them in
      Airtable again. Skipped (and said so) on a database without the sync's
      items table.
  Column present
      "Nothing to do". It never sets FALSE again, which could overwrite a
      later choice. It still verifies the column's shape.

Steps, all in ONE transaction:
  1. Read the current state; refuse a column with the wrong shape.
  2. Add the column, taking a bounded ACCESS EXCLUSIVE lock on `users`, which
     sign-ins read, so a miss gives the table back and retries. Then the
     FALSE rows. Only when there is work to do.
  3. Verify. Also on a database that needed nothing.

The backend code that maps the column must not run against a database without
it: the model selects it, so every UserV2 query, sign-in included, would 500.
Migrate first, then deploy.

Rollback (revert the code FIRST, for the same reason):
  ALTER TABLE users DROP COLUMN send_to_airtable;

Dry run (DEFAULT) runs every step for real inside the transaction, prints the
verification, then ROLLS BACK, so it tests the real data with no writes. It
still takes the lock when there is work to do.

Run from renphil-hub-backend/, with the venv python:

  Dry run:   PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.migrate_users_send_to_airtable
  Real run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.migrate_users_send_to_airtable --commit
"""

from __future__ import annotations

import argparse
import time

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from app.db_v2.database import engine_v2

USERS = "users"
ITEMS = "airtable_sync_items"
COLUMN = "send_to_airtable"
ADD_COLUMN_DDL = f"ALTER TABLE {USERS} ADD COLUMN {COLUMN} BOOLEAN NULL"
# The answers to "deleted from Airtable" that keep the person and remove
# their Airtable link (resolutions._user_deleted).
KEPT_ANSWERS = ("keep", "remove_synced_access")
# People kept in the Hub after Airtable deleted them: live, no Airtable
# record now, and the subject of such an answer.
KEPT_WHERE = (
    f"is_deleted IS FALSE AND airtable_record_id IS NULL AND id IN ("
    f"SELECT hub_id FROM {ITEMS} WHERE entity = 'user' AND kind = 'user_deleted' "
    f"AND status = 'resolved' AND resolution IN ({', '.join(repr(a) for a in KEPT_ANSWERS)}) AND hub_id IS NOT NULL)"
)
SET_KEPT_DML = f"UPDATE {USERS} SET {COLUMN} = FALSE WHERE {KEPT_WHERE}"

LOCK_TIMEOUT = "3s"
LOCK_ATTEMPTS = 20


def _refuse(msg: str) -> None:
    raise RuntimeError(f"REFUSING: {msg}")


def _scalar(conn: Connection, sql: str):
    return conn.execute(text(sql)).scalar()


def _column(conn: Connection):
    """(data_type, is_nullable, column_default) or None."""
    return conn.execute(
        text(
            "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t AND column_name = :c"
        ),
        {"t": USERS, "c": COLUMN},
    ).first()


def _has_items_table(conn: Connection) -> bool:
    return bool(
        conn.execute(
            text("SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = :t"),
            {"t": ITEMS},
        ).first()
    )


def _right_shape(col) -> bool:
    return col[0] == "boolean" and col[1] == "YES" and col[2] is None


def _lock_users(conn: Connection) -> None:
    """Wait at most LOCK_TIMEOUT per attempt; a miss gives the running app its
    table back and retries (see migrate_airtable_sync._lock_tables)."""
    conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    for attempt in range(1, LOCK_ATTEMPTS + 1):
        savepoint = conn.begin_nested()
        try:
            conn.execute(text(f"LOCK TABLE {USERS} IN ACCESS EXCLUSIVE MODE"))
        except OperationalError as exc:
            savepoint.rollback()
            if "lock timeout" not in str(exc).lower():
                raise
            print(f"    table busy (attempt {attempt}/{LOCK_ATTEMPTS}): retrying")
            time.sleep(1)
            continue
        savepoint.commit()
        conn.execute(text("SET LOCAL lock_timeout = 0"))
        print(f"    locked {USERS}")
        return
    _refuse(
        f"could not lock {USERS} after {LOCK_ATTEMPTS} attempts: a backend using this database "
        "keeps it busy. Try again, or stop that backend for a minute."
    )


def _values(conn: Connection) -> dict[bool | None, int]:
    return {row[0]: row[1] for row in conn.execute(text(f"SELECT {COLUMN}, count(*) FROM {USERS} GROUP BY 1"))}


def _verify(conn: Connection, count_before: int, extra: dict[str, bool]) -> None:
    print("\n[3] verification")
    col = _column(conn)
    checks = {
        f"{USERS}.{COLUMN} is BOOLEAN NULL with no default": col is not None and _right_shape(col),
        f"{USERS} row count unchanged ({count_before})": _scalar(conn, f"SELECT count(*) FROM {USERS}") == count_before,
        **extra,
    }
    for label, ok in checks.items():
        print(f"    {'OK  ' if ok else 'FAIL'} {label}")
    if not all(checks.values()):
        _refuse("verification failed")
    print("    verify OK")


def migrate(conn: Connection) -> bool:
    """Returns False when there was nothing to do. Verifies either way."""
    # ── 1. read ──────────────────────────────────────────────────────────
    print("\n[1] current state")
    col = _column(conn)
    print(f"    {USERS}.{COLUMN}: {tuple(col) if col else 'absent'}")
    if col is not None and not _right_shape(col):
        _refuse(f"{USERS}.{COLUMN} exists as {tuple(col)}, expected BOOLEAN NULL with no default")
    count_before = _scalar(conn, f"SELECT count(*) FROM {USERS}")
    print(f"    {USERS} rows: {count_before}")

    if col is not None:
        print(f"    values: {_values(conn)}")
        print("\nNothing to do: the column is present. Never setting FALSE again.")
        _verify(conn, count_before, {})
        return False

    # ── 2. work ──────────────────────────────────────────────────────────
    print("\n[2] add the column")
    _lock_users(conn)
    count_before = _scalar(conn, f"SELECT count(*) FROM {USERS}")
    conn.execute(text(ADD_COLUMN_DDL))
    print(f"    {ADD_COLUMN_DDL}")
    kept = 0
    if _has_items_table(conn):
        expected = _scalar(conn, f"SELECT count(*) FROM {USERS} WHERE {KEPT_WHERE}")
        kept = conn.execute(text(SET_KEPT_DML)).rowcount
        print(f"    people kept in the Hub after \"deleted from Airtable\": {expected}, set to FALSE: {kept}")
        if kept != expected:
            _refuse(f"{expected} people matched, but {kept} rows were changed")
    else:
        print(f"    no {ITEMS} table here: nobody to set to FALSE")

    # ── 3. verify ────────────────────────────────────────────────────────
    values = _values(conn)
    _verify(
        conn,
        count_before,
        {
            f"FALSE on exactly the {kept} kept people": values.get(False, 0) == kept,
            "nobody is TRUE": values.get(True, 0) == 0,
            "everyone else is NULL": values.get(None, 0) == count_before - kept,
        },
    )
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Add users.send_to_airtable (the person's \"Sync to Airtable\" setting).")
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Actually write changes. Omit for a dry run that executes everything and rolls back.",
    )
    args = parser.parse_args()

    print("=" * 70)
    print("COMMIT MODE: writes will be made" if args.commit else "DRY RUN: runs every step, then ROLLS BACK")
    print("=" * 70)
    host = (engine_v2.url.host or "").split(".")[0]
    print(f"Target host: {host or '(none)'}  database: {engine_v2.url.database}")

    if engine_v2.dialect.name != "postgresql":
        print(f"  REFUSING: dialect is {engine_v2.dialect.name!r}, not 'postgresql'.")
        raise SystemExit(1)

    with engine_v2.connect() as conn:
        trans = conn.begin()
        try:
            changed = migrate(conn)
        except Exception as exc:
            trans.rollback()
            print(f"\n{type(exc).__name__}: see above. Rolled back, nothing was written.")
            if isinstance(exc, RuntimeError):
                print(str(exc))
            raise SystemExit(1) from None
        if not changed:
            trans.rollback()
            return
        if args.commit:
            trans.commit()
            print("\n" + "=" * 70 + "\nChanges committed.\n" + "=" * 70)
        else:
            trans.rollback()
            print("\n" + "=" * 70 + "\nDRY RUN: rolled back, nothing was written. Re-run with --commit to apply.\n" + "=" * 70)


if __name__ == "__main__":
    main()
