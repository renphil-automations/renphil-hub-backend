"""
One-shot migration: the Airtable sync's 2-way mode, in the database referenced
by DATABASE_URL_V2 / PG_V2_* env vars (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§6, phase 2W-1). Every column of the whole 2-way feature, in one go.

Needs every earlier sync migration first (scripts/migrate_airtable_sync.py,
incl. phase 10's airtable_sync_bulk_jobs, then
scripts/migrate_airtable_sync_retries_interval.py); refuses otherwise.

  airtable_sync_settings.sync_mode       VARCHAR(8) NOT NULL DEFAULT 'one_way'
    + ck_airtable_sync_settings_sync_mode  one_way / two_way
  airtable_sync_settings.sync_mode_updated_by_email  VARCHAR(320) NULL
  airtable_sync_settings.sync_mode_updated_at        TIMESTAMPTZ NULL
                                         who last changed the mode or a
                                         review setting, and when
  airtable_sync_settings.review_scopes      BOOLEAN NOT NULL DEFAULT false
  airtable_sync_settings.review_assignments BOOLEAN NOT NULL DEFAULT false
                                         "Review Airtable changes first"
                                         (§5.15); only in 2-way mode
  airtable_sync_settings.two_way_since   TIMESTAMPTZ NULL: when the mode last
                                         went from 1-way to 2-way; NULL in
                                         1-way (§5.17)
  airtable_sync_runs.sync_mode          VARCHAR(8) NULL: the mode at the
                                         run's start; NULL = a run from
                                         before (reads as 1-way)
    + ck_airtable_sync_runs_sync_mode      NULL, one_way or two_way
  airtable_sync_records.hub_sent         JSONB NULL (§5.3, Rule 2)
  airtable_sync_bulk_jobs.skipped        INTEGER NOT NULL DEFAULT 0
  airtable_sync_bulk_jobs.skipped_items  JSONB NULL
  airtable_sync_bulk_jobs.simulated      BOOLEAN NOT NULL DEFAULT false
  ck_airtable_sync_records_entity        (2W-3) widened to the `hub:` records'
                                         entities scope_hub / user_hub /
                                         assignment_hub (§5.3): dropped and
                                         re-added from the model when its
                                         text lacks them. Every existing row
                                         passes (the old set is a subset).

The CHECK texts are taken from the SQLAlchemy model, so a database migrated
here and one created fresh from the model carry the same definitions.

Backfill: NONE. The settings row reads 'one_way' with both review settings
off (the column defaults), which is exactly today's behaviour. Old runs keep
a NULL mode.

Steps, all in ONE transaction:
  1. Read the current state; refuse anything unexpected (a missing sync
     table, a missing earlier sync migration, a new column with the wrong
     type).
  2. Add the missing columns (each NOT NULL column with its DEFAULT, so the
     existing rows are filled in the same statement).
  3. Add the missing CHECKs; replace a CHECK the feature widened.
  4. Backfill: none.
  5. Verify. Also on a database that needed nothing (already migrated, or
     created fresh from the current model by migrate_airtable_sync.py).

Idempotent: a rerun on a migrated database reports "Nothing to do", verifies,
and exits 0. Locks only the tables it changes.

The backend code that maps these columns must not run against a database
without them (the models select them: every settings, run, record or bulk
job query 500s, and so does sign-in's sync check).

Rollback:
  ALTER TABLE airtable_sync_settings DROP CONSTRAINT ck_airtable_sync_settings_sync_mode,
    DROP COLUMN sync_mode, DROP COLUMN sync_mode_updated_by_email, DROP COLUMN sync_mode_updated_at,
    DROP COLUMN review_scopes, DROP COLUMN review_assignments, DROP COLUMN two_way_since;
  ALTER TABLE airtable_sync_runs DROP CONSTRAINT ck_airtable_sync_runs_sync_mode, DROP COLUMN sync_mode;
  ALTER TABLE airtable_sync_records DROP COLUMN hub_sent;
  ALTER TABLE airtable_sync_bulk_jobs DROP COLUMN skipped, DROP COLUMN skipped_items, DROP COLUMN simulated;
  ALTER TABLE airtable_sync_records DROP CONSTRAINT ck_airtable_sync_records_entity,
    ADD CONSTRAINT ck_airtable_sync_records_entity
    CHECK (entity IN ('cluster', 'program', 'user', 'program_role'));  -- after deleting any hub: rows
  + revert the code.

Dry run (DEFAULT) runs every step for real inside the transaction, prints the
verification, then ROLLS BACK, so it tests the real data with no writes.

Run from renphil-hub-backend/, with the venv python:

  Dry run:   PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.migrate_airtable_sync_two_way
  Real run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.migrate_airtable_sync_two_way --commit
"""

from __future__ import annotations

import argparse
import time

from sqlalchemy import CheckConstraint, Table, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from app.db_v2.database import engine_v2
from app.db_v2.models.airtable_sync import (
    AirtableSyncBulkJobV2,
    AirtableSyncRecordV2,
    AirtableSyncRunV2,
    AirtableSyncSettingsV2,
)

SETTINGS = "airtable_sync_settings"
RUNS = "airtable_sync_runs"
RECORDS = "airtable_sync_records"
BULK_JOBS = "airtable_sync_bulk_jobs"
TABLES = (SETTINGS, RUNS, RECORDS, BULK_JOBS)

# (table, column, DDL, expected information_schema (data_type, max length, is_nullable, default marker)).
# The default marker is a substring of information_schema.columns.column_default (None = no default).
COLUMNS = [
    (SETTINGS, "sync_mode", "VARCHAR(8) NOT NULL DEFAULT 'one_way'", ("character varying", 8, "NO", "'one_way'")),
    (SETTINGS, "sync_mode_updated_by_email", "VARCHAR(320) NULL", ("character varying", 320, "YES", None)),
    (SETTINGS, "sync_mode_updated_at", "TIMESTAMPTZ NULL", ("timestamp with time zone", None, "YES", None)),
    (SETTINGS, "review_scopes", "BOOLEAN NOT NULL DEFAULT false", ("boolean", None, "NO", "false")),
    (SETTINGS, "review_assignments", "BOOLEAN NOT NULL DEFAULT false", ("boolean", None, "NO", "false")),
    (SETTINGS, "two_way_since", "TIMESTAMPTZ NULL", ("timestamp with time zone", None, "YES", None)),
    (RUNS, "sync_mode", "VARCHAR(8) NULL", ("character varying", 8, "YES", None)),
    (RECORDS, "hub_sent", "JSONB NULL", ("jsonb", None, "YES", None)),
    (BULK_JOBS, "skipped", "INTEGER NOT NULL DEFAULT 0", ("integer", None, "NO", "0")),
    (BULK_JOBS, "skipped_items", "JSONB NULL", ("jsonb", None, "YES", None)),
    (BULK_JOBS, "simulated", "BOOLEAN NOT NULL DEFAULT false", ("boolean", None, "NO", "false")),
]

# Columns the earlier sync migrations add; their absence means one was skipped.
EARLIER = [
    (RUNS, "scheduled_slot", "scripts/migrate_airtable_sync_retries_interval.py"),
    (SETTINGS, "interval_minutes", "scripts/migrate_airtable_sync_retries_interval.py"),
]

# (table, name); the text comes from the model.
NEW_CHECKS = [
    (SETTINGS, "ck_airtable_sync_settings_sync_mode"),
    (RUNS, "ck_airtable_sync_runs_sync_mode"),
]
# What each CHECK's pg_get_constraintdef must contain (Postgres rewrites the
# text: casts, parentheses, IN → = ANY (ARRAY[...])).
CHECK_MARKERS = {
    "ck_airtable_sync_settings_sync_mode": ("sync_mode", "'one_way'", "'two_way'"),
    "ck_airtable_sync_runs_sync_mode": ("sync_mode IS NULL", "'one_way'", "'two_way'"),
}
# CHECKs that exist since the first sync migration and that this feature
# WIDENS (2W-3: the `hub:` records, §5.3). Replaced from the model when their
# text lacks a marker; a widened CHECK never refuses an existing row.
REPLACED_CHECKS = [
    (RECORDS, "ck_airtable_sync_records_entity"),
]
REPLACED_MARKERS = {
    "ck_airtable_sync_records_entity": (
        "'cluster'", "'program'", "'user'", "'program_role'", "'scope_hub'", "'user_hub'", "'assignment_hub'",
    ),
}
_ALL_MARKERS = {**CHECK_MARKERS, **REPLACED_MARKERS}

SETTINGS_COLUMNS = (
    "id, schedule_enabled, frequency, run_time, run_weekday, interval_minutes, timezone, "
    "last_scheduled_slot, updated_by_email, updated_at"
)

_TABLES: dict[str, Table] = {
    SETTINGS: AirtableSyncSettingsV2.__table__,
    RUNS: AirtableSyncRunV2.__table__,
    RECORDS: AirtableSyncRecordV2.__table__,
    BULK_JOBS: AirtableSyncBulkJobV2.__table__,
}


def _model_check(table: str, name: str) -> str:
    for constraint in _TABLES[table].constraints:
        if isinstance(constraint, CheckConstraint) and constraint.name == name:
            return str(constraint.sqltext)
    raise RuntimeError(f"the model has no CHECK {name} on {table}. Is the 2W-1 backend code in place?")


def _scalar(conn: Connection, sql: str, **params):
    return conn.execute(text(sql), params).scalar()


def _refuse(msg: str) -> None:
    raise RuntimeError(f"REFUSING: {msg}")


def _column(conn: Connection, table: str, column: str):
    """(data_type, character_maximum_length, is_nullable, column_default) or None."""
    return conn.execute(
        text(
            "SELECT data_type, character_maximum_length, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).first()


def _checkdef(conn: Connection, table: str, name: str) -> str | None:
    return _scalar(
        conn,
        "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
        "WHERE t.relname = :t AND c.conname = :n AND c.contype = 'c'",
        t=table,
        n=name,
    )


def _table_exists(conn: Connection, name: str) -> bool:
    return bool(
        _scalar(
            conn,
            "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = :t",
            t=name,
        )
    )


def _settings_row(conn: Connection):
    rows = conn.execute(text(f"SELECT {SETTINGS_COLUMNS} FROM {SETTINGS} ORDER BY id")).fetchall()
    return [tuple(r) for r in rows]


def _column_ok(col, expected) -> bool:
    dtype, length, nullable, default = expected
    if col is None or col[0] != dtype or col[2] != nullable:
        return False
    if length is not None and col[1] != length:
        return False
    if default is None:
        return col[3] is None
    return col[3] is not None and default in col[3]


LOCK_TIMEOUT = "3s"
LOCK_ATTEMPTS = 20


def _lock_tables(conn: Connection, tables: tuple[str, ...]) -> None:
    """Take ACCESS EXCLUSIVE on every table (ALTER TABLE needs it anyway),
    waiting at most LOCK_TIMEOUT per attempt; a miss gives the running app
    its tables back and retries (see migrate_airtable_sync._lock_tables for
    why one unbounded LOCK stalled Dev on 2026-10-22)."""
    conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    for attempt in range(1, LOCK_ATTEMPTS + 1):
        savepoint = conn.begin_nested()
        try:
            conn.execute(text(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE"))
        except OperationalError as exc:
            savepoint.rollback()
            if "lock timeout" not in str(exc).lower():
                raise
            print(f"    tables busy (attempt {attempt}/{LOCK_ATTEMPTS}), retrying")
            time.sleep(1)
            continue
        savepoint.commit()
        conn.execute(text("SET LOCAL lock_timeout = 0"))
        print(f"    locked {', '.join(tables)}")
        return
    _refuse(
        f"could not lock {', '.join(tables)} after {LOCK_ATTEMPTS} attempts: a backend using this "
        "database keeps them busy. Try again, or stop that backend for a minute."
    )


def migrate(conn: Connection) -> bool:
    """Returns False when there was nothing to do (already migrated). Verifies
    either way."""
    # ── 1. read ──────────────────────────────────────────────────────────
    print("\n[1] current state")
    for table in TABLES:
        if not _table_exists(conn, table):
            _refuse(f"table {table!r} is missing: run scripts/migrate_airtable_sync.py first")
    for table, column, script in EARLIER:
        if _column(conn, table, column) is None:
            _refuse(f"{table}.{column} is missing: run {script} first")

    existing_cols = {(t, c): _column(conn, t, c) for t, c, _, _ in COLUMNS}
    for t, c, _, expected in COLUMNS:
        col = existing_cols[(t, c)]
        print(f"    {t}.{c}: {tuple(col) if col else 'absent'}")
        if col is not None and not _column_ok(col, expected):
            _refuse(f"{t}.{c} exists as {tuple(col)}, expected {expected[:3]} default {expected[3]}")

    checks_before = {name: _checkdef(conn, t, name) for t, name in NEW_CHECKS + REPLACED_CHECKS}
    for name, definition in checks_before.items():
        print(f"    CHECK {name}: {definition or 'absent'}")

    missing_cols = [(t, c, ddl) for t, c, ddl, _ in COLUMNS if existing_cols[(t, c)] is None]
    missing_checks = [(t, name) for t, name in NEW_CHECKS if checks_before[name] is None]
    narrow_checks = [
        (t, name)
        for t, name in REPLACED_CHECKS
        if not all(m in (checks_before[name] or "") for m in REPLACED_MARKERS[name])
    ]

    # A CHECK added below validates every existing row; say which rows would
    # break it rather than fail on Postgres's error. Only possible where the
    # column already existed (a half-applied run, or a hand edit).
    if existing_cols[(SETTINGS, "sync_mode")] is not None and checks_before["ck_airtable_sync_settings_sync_mode"] is None:
        bad = _scalar(conn, f"SELECT count(*) FROM {SETTINGS} WHERE sync_mode NOT IN ('one_way', 'two_way')")
        if bad:
            _refuse(f"{bad} settings row(s) have an unknown sync_mode; fix them first")
    if existing_cols[(RUNS, "sync_mode")] is not None and checks_before["ck_airtable_sync_runs_sync_mode"] is None:
        bad = _scalar(
            conn, f"SELECT count(*) FROM {RUNS} WHERE sync_mode IS NOT NULL AND sync_mode NOT IN ('one_way', 'two_way')"
        )
        if bad:
            _refuse(f"{bad} run(s) have an unknown sync_mode; fix them first")

    counts_before = {t: _scalar(conn, f"SELECT count(*) FROM {t}") for t in TABLES}
    settings_before = _settings_row(conn)
    print(f"    row counts: {counts_before}")
    print(f"    settings row: {settings_before}")

    work_tables = tuple(
        t
        for t in TABLES
        if any(mt == t for mt, _, _ in missing_cols) or any(ct == t for ct, _ in missing_checks + narrow_checks)
    )
    changed = bool(work_tables)
    # The "nothing changed yet" checks below hold only where the 2W-1 columns
    # are being added now; a database that only needs the widened CHECK (one
    # migrated before 2W-3, e.g. Dev) may already be in use in 2-way.
    fresh = bool(missing_cols or missing_checks)
    if not changed:
        print("\nNothing to do: every column and CHECK is present (already migrated, or created fresh).")
    else:
        _lock_tables(conn, work_tables)

        # ── 2. columns ───────────────────────────────────────────────────
        print("\n[2] columns")
        if not missing_cols:
            print("    already done")
        for t, c, ddl in missing_cols:
            conn.execute(text(f"ALTER TABLE {t} ADD COLUMN {c} {ddl}"))
            print(f"    added {t}.{c} {ddl}")

        # ── 3. CHECKs ────────────────────────────────────────────────────
        print("\n[3] CHECKs")
        if not missing_checks and not narrow_checks:
            print("    already done")
        for t, name in missing_checks:
            sql = _model_check(t, name)
            conn.execute(text(f"ALTER TABLE {t} ADD CONSTRAINT {name} CHECK ({sql})"))
            print(f"    added CHECK {name} on {t}: {sql}")
        for t, name in narrow_checks:
            sql = _model_check(t, name)
            conn.execute(text(f"ALTER TABLE {t} DROP CONSTRAINT IF EXISTS {name}, ADD CONSTRAINT {name} CHECK ({sql})"))
            print(f"    replaced CHECK {name} on {t}: {sql}")

        # ── 4. backfill ──────────────────────────────────────────────────
        print("\n[4] backfill")
        print("    none: the settings row reads one_way with both review settings off; old runs keep a NULL mode")

    # ── 5. verify ────────────────────────────────────────────────────────
    print("\n[5] verification")
    checks: dict[str, bool] = {}
    for t, c, ddl, expected in COLUMNS:
        checks[f"{t}.{c} is {ddl}"] = _column_ok(_column(conn, t, c), expected)
    for t, name in NEW_CHECKS + REPLACED_CHECKS:
        definition = _checkdef(conn, t, name) or ""
        checks[f"CHECK {name} ({definition or 'absent'})"] = all(m in definition for m in _ALL_MARKERS[name])
    for t, n in counts_before.items():
        checks[f"{t} row count unchanged ({n})"] = _scalar(conn, f"SELECT count(*) FROM {t}") == n
    checks["settings row unchanged"] = _settings_row(conn) == settings_before
    checks["settings: every row one_way, both review settings off, never changed"] = (
        _scalar(
            conn,
            f"SELECT count(*) FROM {SETTINGS} WHERE sync_mode <> 'one_way' OR review_scopes OR review_assignments "
            "OR sync_mode_updated_by_email IS NOT NULL OR sync_mode_updated_at IS NOT NULL "
            "OR two_way_since IS NOT NULL",
        )
        == 0
        if fresh
        else True  # an already-migrated database may legitimately be in 2-way
    )
    if fresh:
        checks["every run has a NULL sync_mode"] = (
            _scalar(conn, f"SELECT count(*) FROM {RUNS} WHERE sync_mode IS NOT NULL") == 0
        )
        checks["every record has a NULL hub_sent"] = (
            _scalar(conn, f"SELECT count(*) FROM {RECORDS} WHERE hub_sent IS NOT NULL") == 0
        )
        checks["every bulk job: skipped 0, no skipped_items, not simulated"] = (
            _scalar(
                conn,
                f"SELECT count(*) FROM {BULK_JOBS} WHERE skipped <> 0 OR skipped_items IS NOT NULL OR simulated",
            )
            == 0
        )
    for label, ok in checks.items():
        print(f"    {'OK  ' if ok else 'FAIL'} {label}")
    if not all(checks.values()):
        _refuse("verification failed")
    print("    verify OK")
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description="Add the Airtable sync's 2-way mode schema.")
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
