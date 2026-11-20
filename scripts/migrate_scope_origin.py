"""
One-shot migration: `scopes.origin`, in the database referenced by
DATABASE_URL_V2 / PG_V2_* env vars (AI Docs/plan_scope_types_revert_2026-11-20.md,
step R-2; decisions R8, R9).

  origin  VARCHAR(64) NULL, no default
          CHECK ck_scopes_origin: origin IS NULL OR origin IN ('Hub', 'Airtable')

Where a scope was made: 'Hub' (an admin) or 'Airtable' (the sync). The R-2
backend sets it on every new scope; this script fills the rows made before.

What a run does:
  Column absent        add it (Sandbox, prod).
  Column present       accepted when it already has the right shape (Dev has
                       it from the shelved PS-1 migration, kept by the R-1
                       revert); any other shape is REFUSED.
  Values               a value other than 'Hub' / 'Airtable' is REFUSED (the
                       scope ids are listed): fix it by hand first.
  Backfill (R9)        every NULL: 'Airtable' when the scope has an
                       airtable_record_id, else 'Hub'. Rows that already hold
                       a value are never changed.
  CHECK                added when missing. One already there under the same
                       name is accepted when its definition names both values.
  All done             "Nothing to do"; still verified.

Safe to run again: a scope an older backend created after a first run (NULL
origin) is filled by the next run the same way.

Steps, all in ONE transaction:
  1. Read the current state; refuse a wrong shape or a bad value.
  2. Only when there is work: lock `scopes` (bounded ACCESS EXCLUSIVE, retried,
     as migrate_scope_program_fields), read again under the lock, add the
     column, backfill, add the CHECK.
  3. Verify: the column has the right shape, the row count is unchanged, no
     NULL is left, every value is 'Hub' or 'Airtable', the backfill added
     exactly the linked / unlinked NULL counts read before, and the CHECK is
     there.

Order (plan §5): run this BEFORE the R-2 backend reaches a database. The R-2
code maps `origin`, so every scope query would 500 without the column.

Dry run (DEFAULT) runs every step for real inside the transaction, prints the
verification, then ROLLS BACK, so it tests the real data with no writes. It
still takes the lock when there is work to do.

Run from renphil-hub-backend/, with the venv python:

  Dry run:   PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.migrate_scope_origin
  Real run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.migrate_scope_origin --commit

Manual rollback (revert the R-2 code FIRST, it maps the column):
  ALTER TABLE scopes DROP CONSTRAINT IF EXISTS ck_scopes_origin;
  ALTER TABLE scopes DROP COLUMN origin;
On Dev the column predates this script (PS-1): to go back to that state, drop
only the constraint and set the column back to NULL.
"""

from __future__ import annotations

import argparse
import time

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from app.db_v2.database import engine_v2
from app.db_v2.models.scope import ORIGIN_AIRTABLE, ORIGIN_HUB, ORIGINS, ScopeV2

SCOPES = "scopes"
COLUMN = "origin"
CONSTRAINT = "ck_scopes_origin"
LOCK_TIMEOUT = "3s"
LOCK_ATTEMPTS = 20
LIST_LIMIT = 20

# Read from the model so the two can't drift.
LENGTH = ScopeV2.__table__.c[COLUMN].type.length
DDL_TYPE = f"VARCHAR({LENGTH})"
SHAPE = ("character varying", LENGTH, "YES", None)  # data_type, max length, nullable, default
CHECK_SQL = f"{COLUMN} IS NULL OR {COLUMN} IN ({', '.join(repr(v) for v in ORIGINS)})"

ADD_COLUMN = f"ALTER TABLE {SCOPES} ADD COLUMN {COLUMN} {DDL_TYPE} NULL"
ADD_CHECK = f"ALTER TABLE {SCOPES} ADD CONSTRAINT {CONSTRAINT} CHECK ({CHECK_SQL})"
FILL_LINKED = (
    f"UPDATE {SCOPES} SET {COLUMN} = '{ORIGIN_AIRTABLE}' WHERE {COLUMN} IS NULL AND airtable_record_id IS NOT NULL"
)
FILL_HUB = f"UPDATE {SCOPES} SET {COLUMN} = '{ORIGIN_HUB}' WHERE {COLUMN} IS NULL AND airtable_record_id IS NULL"
COUNT_ROWS = f"SELECT count(*) FROM {SCOPES}"
COUNT_NULL_LINKED = f"SELECT count(*) FROM {SCOPES} WHERE {COLUMN} IS NULL AND airtable_record_id IS NOT NULL"
COUNT_NULL_HUB = f"SELECT count(*) FROM {SCOPES} WHERE {COLUMN} IS NULL AND airtable_record_id IS NULL"
COUNT_VALUES = f"SELECT {COLUMN}, count(*) FROM {SCOPES} WHERE {COLUMN} IS NOT NULL GROUP BY {COLUMN} ORDER BY {COLUMN}"
BAD_IDS = (
    f"SELECT id FROM {SCOPES} WHERE {COLUMN} IS NOT NULL AND {COLUMN} NOT IN "
    f"({', '.join(repr(v) for v in ORIGINS)}) ORDER BY id LIMIT {LIST_LIMIT + 1}"
)


def _refuse(msg: str) -> None:
    raise RuntimeError(f"REFUSING: {msg}")


def _scalar(conn: Connection, sql: str):
    return conn.execute(text(sql)).scalar()


def _columns(conn: Connection) -> dict[str, tuple]:
    """name -> (data_type, character_maximum_length, is_nullable, column_default)."""
    rows = conn.execute(
        text(
            "SELECT column_name, data_type, character_maximum_length, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"
        ),
        {"t": SCOPES},
    ).all()
    return {r[0]: tuple(r[1:]) for r in rows}


def _constraint(conn: Connection) -> str | None:
    """The CHECK's definition (pg_get_constraintdef), or None when absent."""
    return conn.execute(
        text(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = 'public' AND t.relname = :t AND c.conname = :c"
        ),
        {"t": SCOPES, "c": CONSTRAINT},
    ).scalar()


def _constraint_ok(definition: str | None) -> bool:
    return (
        definition is not None
        and definition.upper().startswith("CHECK")
        and COLUMN in definition
        and all(f"'{v}'" in definition for v in ORIGINS)
    )


def _values(conn: Connection) -> dict[str, int]:
    return {r[0]: r[1] for r in conn.execute(text(COUNT_VALUES)).all()}


def _refuse_bad_values(conn: Connection, values: dict[str, int]) -> None:
    bad = {v: n for v, n in values.items() if v not in ORIGINS}
    if not bad:
        return
    ids = [r[0] for r in conn.execute(text(BAD_IDS)).all()]
    more = ", ..." if len(ids) > LIST_LIMIT else ""
    _refuse(
        f"{SCOPES}.{COLUMN} holds value(s) other than {' / '.join(ORIGINS)}: "
        + ", ".join(f"{v!r} ({n})" for v, n in sorted(bad.items()))
        + f". Scope id {', '.join(str(i) for i in ids[:LIST_LIMIT])}{more}. Fix them by hand, then run this again."
    )


def _lock_scopes(conn: Connection) -> None:
    """Wait at most LOCK_TIMEOUT per attempt; a miss gives the running app its
    table back and retries (see migrate_airtable_sync._lock_tables)."""
    conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    for attempt in range(1, LOCK_ATTEMPTS + 1):
        savepoint = conn.begin_nested()
        try:
            conn.execute(text(f"LOCK TABLE {SCOPES} IN ACCESS EXCLUSIVE MODE"))
        except OperationalError as exc:
            savepoint.rollback()
            if "lock timeout" not in str(exc).lower():
                raise
            print(f"    table busy (attempt {attempt}/{LOCK_ATTEMPTS}), retrying")
            time.sleep(1)
            continue
        savepoint.commit()
        conn.execute(text("SET LOCAL lock_timeout = 0"))
        print(f"    locked {SCOPES}")
        return
    _refuse(
        f"could not lock {SCOPES} after {LOCK_ATTEMPTS} attempts: a backend using this database "
        "keeps it busy. Try again, or stop that backend for a minute."
    )


class _State:
    """What step 1 (and step 2, again under the lock) reads."""

    def __init__(self, conn: Connection) -> None:
        present = _columns(conn)
        if not present:
            _refuse(f"table {SCOPES} not found in schema public")
        self.column = present.get(COLUMN)
        if self.column is not None and self.column != SHAPE:
            _refuse(f"{SCOPES}.{COLUMN} exists as {self.column}, expected {DDL_TYPE} NULL with no default")
        self.constraint = _constraint(conn)
        if self.constraint is not None and not _constraint_ok(self.constraint):
            _refuse(f"a constraint named {CONSTRAINT} exists but reads {self.constraint!r}, expected CHECK ({CHECK_SQL})")
        self.rows = _scalar(conn, COUNT_ROWS)
        if self.column is None:
            self.values: dict[str, int] = {}
            self.null_linked = _scalar(conn, f"SELECT count(*) FROM {SCOPES} WHERE airtable_record_id IS NOT NULL")
            self.null_hub = self.rows - self.null_linked
        else:
            self.values = _values(conn)
            _refuse_bad_values(conn, self.values)
            self.null_linked = _scalar(conn, COUNT_NULL_LINKED)
            self.null_hub = _scalar(conn, COUNT_NULL_HUB)

    @property
    def work(self) -> bool:
        return self.column is None or self.constraint is None or bool(self.null_linked or self.null_hub)

    def print(self) -> None:
        print(f"    {COLUMN}: " + ("absent" if self.column is None else f"present {self.column}"))
        print(f"    {CONSTRAINT}: " + ("absent" if self.constraint is None else self.constraint))
        print(f"    {SCOPES} rows: {self.rows}")
        for v in ORIGINS:
            print(f"    {COLUMN} = {v!r}: {self.values.get(v, 0)}")
        print(f"    {COLUMN} NULL, linked to Airtable (to fill with {ORIGIN_AIRTABLE!r}): {self.null_linked}")
        print(f"    {COLUMN} NULL, not linked (to fill with {ORIGIN_HUB!r}): {self.null_hub}")


def _verify(conn: Connection, before: _State) -> None:
    print("\n[3] verification")
    col = _columns(conn).get(COLUMN)
    values = _values(conn)
    checks = {
        f"{SCOPES}.{COLUMN} is {DDL_TYPE} NULL with no default": col == SHAPE,
        f"{SCOPES} row count unchanged ({before.rows})": _scalar(conn, COUNT_ROWS) == before.rows,
        f"no NULL {COLUMN} left": col is not None
        and _scalar(conn, f"SELECT count(*) FROM {SCOPES} WHERE {COLUMN} IS NULL") == 0,
        f"every {COLUMN} is one of {' / '.join(ORIGINS)}": set(values) <= set(ORIGINS),
        f"{ORIGIN_AIRTABLE!r}: {before.values.get(ORIGIN_AIRTABLE, 0)} + {before.null_linked} filled": values.get(
            ORIGIN_AIRTABLE, 0
        )
        == before.values.get(ORIGIN_AIRTABLE, 0) + before.null_linked,
        f"{ORIGIN_HUB!r}: {before.values.get(ORIGIN_HUB, 0)} + {before.null_hub} filled": values.get(ORIGIN_HUB, 0)
        == before.values.get(ORIGIN_HUB, 0) + before.null_hub,
        f"{CONSTRAINT} present": _constraint_ok(_constraint(conn)),
    }
    for label, ok in checks.items():
        print(f"    {'OK  ' if ok else 'FAIL'} {label}")
    if not all(checks.values()):
        _refuse("verification failed")
    print("    verify OK")


def migrate(conn: Connection) -> bool:
    """Returns False when there was nothing to do. Verifies either way."""
    print("\n[1] current state")
    state = _State(conn)
    state.print()
    if not state.work:
        print(f"\nNothing to do: {COLUMN} is present and filled, {CONSTRAINT} is in place.")
        _verify(conn, state)
        return False

    print("\n[2] migrate")
    _lock_scopes(conn)
    # Read again under the lock: the app or another run may have changed things.
    state = _State(conn)
    if state.column is None:
        conn.execute(text(ADD_COLUMN))
        print(f"    {ADD_COLUMN}")
    for sql, n in ((FILL_LINKED, state.null_linked), (FILL_HUB, state.null_hub)):
        if n:
            conn.execute(text(sql))
            print(f"    {sql}  ({n} row(s))")
    if state.constraint is None:
        conn.execute(text(ADD_CHECK))
        print(f"    {ADD_CHECK}")
    _verify(conn, state)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Add and backfill scopes.origin (Hub / Airtable).")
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
            print(f"\n{exc}\nRolled back, nothing was written.")
            raise SystemExit(1) from exc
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
