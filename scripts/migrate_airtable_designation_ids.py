"""
One-shot migration: roles follow the Airtable Designation options (AI Docs/
plan_airtable_middleware_2026-12-10.md §4.1, phase B-1), in the database
referenced by DATABASE_URL_V2 / PG_V2_* env vars.

Needs every earlier sync migration first (scripts/migrate_airtable_sync.py);
refuses otherwise.

  airtable_designation_mappings.choice_id       VARCHAR(64) NULL: the
                                                Airtable option's id
    + uq_airtable_designation_mappings_choice_id  UNIQUE (choice_id)
  airtable_designation_mappings.last_seen_name  VARCHAR(255) NULL: the
                                                option's name at the last run
  uq_airtable_designation_mappings_role         UNIQUE (role_id) WHERE
                                                action = 'role' AND role_id
                                                IS NOT NULL (MW28: one to one)
  role_id's foreign key                         ON DELETE SET NULL -> CASCADE
                                                (MW31)
  ck_airtable_sync_items_entity,
  ck_airtable_sync_log_entity,
  ck_airtable_sync_records_entity               rebuilt with 'designation'
                                                (R13), only if they lack it

**Stops before changing anything** if a role is used by two or more `role`
mappings (MW28): it lists them, so an admin can split them first.

The CHECK texts come from the SQLAlchemy model, so a database migrated here
and one created fresh from the model carry the same definitions.

Backfill: NONE. `choice_id` and `last_seen_name` stay NULL: the runs fill
them by name once the options are read (middleware mode, options gate on).
Old rows with action 'role' and no role (MW34) are left as they are.

Steps, all in ONE transaction:
  1. Read the current state; refuse anything unexpected (a missing table, a
     column with the wrong type, a role mapped twice).
  2. Mappings: the two columns, the two unique indexes, the CASCADE key.
  3. The three entity CHECKs.
  4. Backfill: none.
  5. Verify. Also on a database that needed nothing.

Idempotent: a rerun on a migrated database reports "Nothing to do",
verifies, and exits 0. Locks only what it changes. Adding a CHECK validates
every existing row of that table (airtable_sync_log can be large: a few
seconds under an exclusive lock).

The backend code that maps these columns must not run against a database
without them (the models select them: every mapping query, and so every run
and the mapping screen, would fail). Run this on each database BEFORE the
code reaches it, whatever the options gate says.

Rollback:
  DROP INDEX uq_airtable_designation_mappings_role;
  DROP INDEX uq_airtable_designation_mappings_choice_id;
  ALTER TABLE airtable_designation_mappings DROP COLUMN choice_id, DROP COLUMN last_seen_name;
  ALTER TABLE airtable_designation_mappings DROP CONSTRAINT <fk name>,
    ADD CONSTRAINT <fk name> FOREIGN KEY (role_id) REFERENCES roles (id) ON DELETE SET NULL;
  -- the entity CHECKs only after deleting every row whose entity is 'designation'
  + revert the code.

Dry run (DEFAULT) runs every step for real inside the transaction, prints the
verification, then ROLLS BACK, so it tests the real data with no writes.

Run from renphil-hub-backend/, with the venv python:

  Dry run:   PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.migrate_airtable_designation_ids
  Real run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.migrate_airtable_designation_ids --commit
"""

from __future__ import annotations

import argparse
import time

from sqlalchemy import CheckConstraint, Table, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from app.db_v2.models.airtable_sync import (
    AirtableSyncItemV2,
    AirtableSyncLogV2,
    AirtableSyncRecordV2,
)

MAPPINGS = "airtable_designation_mappings"
ITEMS = "airtable_sync_items"
LOG = "airtable_sync_log"
RECORDS = "airtable_sync_records"
ROLES = "roles"

# (column, DDL, expected information_schema (data_type, character_maximum_length, is_nullable))
COLUMNS = [
    ("choice_id", "VARCHAR(64) NULL", ("character varying", 64, "YES")),
    ("last_seen_name", "VARCHAR(255) NULL", ("character varying", 255, "YES")),
]

CHOICE_INDEX = "uq_airtable_designation_mappings_choice_id"
ROLE_INDEX = "uq_airtable_designation_mappings_role"
# Must match the model's Index definitions.
INDEX_DDL = {
    CHOICE_INDEX: f"CREATE UNIQUE INDEX {CHOICE_INDEX} ON {MAPPINGS} (choice_id)",
    ROLE_INDEX: (
        f"CREATE UNIQUE INDEX {ROLE_INDEX} ON {MAPPINGS} (role_id) "
        "WHERE action = 'role' AND role_id IS NOT NULL"
    ),
}
# What pg_indexes.indexdef must contain.
INDEX_MARKERS = {
    CHOICE_INDEX: ("CREATE UNIQUE INDEX", "(choice_id)"),
    ROLE_INDEX: ("CREATE UNIQUE INDEX", "(role_id)", "'role'", "role_id IS NOT NULL"),
}

# (table, CHECK name): rebuilt from the model when 'designation' is missing.
ENTITY_CHECKS = [
    (ITEMS, "ck_airtable_sync_items_entity"),
    (LOG, "ck_airtable_sync_log_entity"),
    (RECORDS, "ck_airtable_sync_records_entity"),
]
ENTITY_MARKERS = ("'cluster'", "'program'", "'user'", "'program_role'", "'designation'")

_TABLES: dict[str, Table] = {
    ITEMS: AirtableSyncItemV2.__table__,
    LOG: AirtableSyncLogV2.__table__,
    RECORDS: AirtableSyncRecordV2.__table__,
}


def _model_check(table: str, name: str) -> str:
    for constraint in _TABLES[table].constraints:
        if isinstance(constraint, CheckConstraint) and constraint.name == name:
            return str(constraint.sqltext)
    raise RuntimeError(f"the model has no CHECK {name} on {table}: is the B-1 backend code in place?")


def _scalar(conn: Connection, sql: str, **params):
    return conn.execute(text(sql), params).scalar()


def _refuse(msg: str) -> None:
    raise RuntimeError(f"REFUSING: {msg}")


def roles_used_twice(conn: Connection) -> dict[int, list[str]]:
    """Every role used by two or more `role` mappings (MW28), with the
    Designations using it, in id order. Portable SQL (the tests run it on
    SQLite)."""
    seen: dict[int, list[str]] = {}
    for role_id, designation in conn.execute(
        text(
            f"SELECT role_id, designation FROM {MAPPINGS} "
            "WHERE action = 'role' AND role_id IS NOT NULL ORDER BY role_id, id"
        )
    ):
        seen.setdefault(role_id, []).append(designation)
    return {role_id: names for role_id, names in seen.items() if len(names) > 1}


def duplicate_report(conn: Connection, duplicates: dict[int, list[str]]) -> str:
    """One line per role used twice: its id, name and Designations."""
    lines = []
    for role_id, designations in duplicates.items():
        name = _scalar(conn, f"SELECT name FROM {ROLES} WHERE id = :i", i=role_id)
        listed = ", ".join(repr(d) for d in designations)
        lines.append(f"role {role_id} ({name!r}) is mapped from {listed}")
    return "\n    ".join(lines)


def _column(conn: Connection, table: str, column: str):
    """(data_type, character_maximum_length, is_nullable) or None."""
    return conn.execute(
        text(
            "SELECT data_type, character_maximum_length, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).first()


def _indexdef(conn: Connection, name: str) -> str | None:
    return _scalar(conn, "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = :n", n=name)


def _checkdef(conn: Connection, table: str, name: str) -> str | None:
    return _scalar(
        conn,
        "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
        "WHERE t.relname = :t AND c.conname = :n AND c.contype = 'c'",
        t=table,
        n=name,
    )


def _role_fks(conn: Connection) -> list[tuple[str, str]]:
    """(name, confdeltype) of every foreign key from the mappings to roles.
    confdeltype: 'c' CASCADE, 'n' SET NULL, 'a' NO ACTION, 'r' RESTRICT."""
    rows = conn.execute(
        text(
            "SELECT c.conname, c.confdeltype FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_class r ON r.oid = c.confrelid "
            "WHERE t.relname = :t AND r.relname = :r AND c.contype = 'f'"
        ),
        {"t": MAPPINGS, "r": ROLES},
    ).fetchall()
    return [(name, str(kind)) for name, kind in rows]


def _table_exists(conn: Connection, name: str) -> bool:
    return bool(
        _scalar(
            conn,
            "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = :t",
            t=name,
        )
    )


def _mapping_rows(conn: Connection):
    return [
        tuple(r)
        for r in conn.execute(text(f"SELECT id, designation, action, role_id FROM {MAPPINGS} ORDER BY id")).fetchall()
    ]


LOCK_TIMEOUT = "3s"
LOCK_ATTEMPTS = 20


def _lock_tables(conn: Connection, tables: tuple[str, ...]) -> None:
    """ACCESS EXCLUSIVE on every table, LOCK_TIMEOUT per attempt; a miss
    gives the running app its tables back and retries (see
    migrate_airtable_sync._lock_tables)."""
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
    """Returns False when there was nothing to do (already migrated).
    Verifies either way."""
    # ── 1. read ──────────────────────────────────────────────────────────
    print("\n[1] current state")
    for table in (MAPPINGS, ITEMS, LOG, RECORDS, ROLES):
        if not _table_exists(conn, table):
            _refuse(f"table {table!r} is missing: run scripts/migrate_airtable_sync.py first")

    duplicates = roles_used_twice(conn)
    if duplicates:
        _refuse(
            "a role is used by two or more Designation mappings (one to one, MW28). Give each Designation its "
            "own role, or set the extra ones to \"Don't sync\", then run this again:\n    "
            + duplicate_report(conn, duplicates)
        )
    print("    no role is used by two mappings")

    existing_cols = {c: _column(conn, MAPPINGS, c) for c, _, _ in COLUMNS}
    for c, _, (dtype, length, _nullable) in COLUMNS:
        col = existing_cols[c]
        print(f"    {MAPPINGS}.{c}: {tuple(col) if col else 'absent'}")
        if col is not None and (col[0], col[1]) != (dtype, length):
            _refuse(f"{MAPPINGS}.{c} exists as {col[0]}({col[1]}), expected {dtype}({length})")
    if existing_cols["choice_id"] is not None:
        dup_ids = _scalar(
            conn,
            f"SELECT count(*) FROM (SELECT choice_id FROM {MAPPINGS} WHERE choice_id IS NOT NULL "
            "GROUP BY choice_id HAVING count(*) > 1) d",
        )
        if dup_ids:
            _refuse(f"{dup_ids} choice id(s) are on two mappings; clear them first")

    indexes_before = {name: _indexdef(conn, name) for name in INDEX_DDL}
    for name, definition in indexes_before.items():
        print(f"    index {name}: {definition or 'absent'}")
    fks = _role_fks(conn)
    print(f"    foreign key(s) to {ROLES}: {fks or 'none'}")
    if len(fks) != 1:
        _refuse(f"expected exactly one foreign key from {MAPPINGS} to {ROLES}, found {len(fks)}")
    fk_name, fk_kind = fks[0]
    checks_before = {name: _checkdef(conn, t, name) for t, name in ENTITY_CHECKS}
    for name, definition in checks_before.items():
        print(f"    CHECK {name}: {definition or 'absent'}")

    missing_cols = [c for c, col in existing_cols.items() if col is None]
    missing_indexes = [name for name, d in indexes_before.items() if d is None]
    rebuild_fk = fk_kind != "c"
    rebuild_checks = [(t, name) for t, name in ENTITY_CHECKS if "'designation'" not in (checks_before[name] or "")]

    counts_before = {t: _scalar(conn, f"SELECT count(*) FROM {t}") for t in (MAPPINGS, ITEMS, LOG, RECORDS)}
    mappings_before = _mapping_rows(conn)
    print(f"    row counts: {counts_before}")

    mapping_work = bool(missing_cols or missing_indexes or rebuild_fk)
    changed = mapping_work or bool(rebuild_checks)
    if not changed:
        print("\nNothing to do: every column, index, key and CHECK is present (already migrated, or created fresh).")
    else:
        lock = ((MAPPINGS,) if mapping_work else ()) + tuple(t for t, _ in rebuild_checks)
        _lock_tables(conn, lock)

        # ── 2. mappings ──────────────────────────────────────────────────
        print(f"\n[2] {MAPPINGS}")
        if not mapping_work:
            print("    already done")
        for c, ddl, _ in COLUMNS:
            if c in missing_cols:
                conn.execute(text(f"ALTER TABLE {MAPPINGS} ADD COLUMN {c} {ddl}"))
                print(f"    added {c} {ddl}")
        for name in missing_indexes:
            conn.execute(text(INDEX_DDL[name]))
            print(f"    created index {name}")
        if rebuild_fk:
            conn.execute(text(f"ALTER TABLE {MAPPINGS} DROP CONSTRAINT {fk_name}"))
            conn.execute(
                text(
                    f"ALTER TABLE {MAPPINGS} ADD CONSTRAINT {fk_name} FOREIGN KEY (role_id) "
                    f"REFERENCES {ROLES} (id) ON DELETE CASCADE"
                )
            )
            print(f"    foreign key {fk_name}: ON DELETE CASCADE (was {fk_kind!r})")

        # ── 3. entity CHECKs ─────────────────────────────────────────────
        print("\n[3] entity CHECKs")
        if not rebuild_checks:
            print("    already done")
        for t, name in rebuild_checks:
            if checks_before[name] is not None:
                conn.execute(text(f"ALTER TABLE {t} DROP CONSTRAINT {name}"))
            sql = _model_check(t, name)
            conn.execute(text(f"ALTER TABLE {t} ADD CONSTRAINT {name} CHECK ({sql})"))
            print(f"    rebuilt CHECK {name} on {t}: {sql}")

        # ── 4. backfill ──────────────────────────────────────────────────
        print("\n[4] backfill")
        print("    none: the runs fill choice_id / last_seen_name by name")

    # ── 5. verify ────────────────────────────────────────────────────────
    print("\n[5] verification")
    checks: dict[str, bool] = {}
    for c, _, (dtype, length, nullable) in COLUMNS:
        col = _column(conn, MAPPINGS, c)
        checks[f"{MAPPINGS}.{c} is {dtype}({length}) nullable={nullable}"] = (
            col is not None and (col[0], col[1], col[2]) == (dtype, length, nullable)
        )
    for name, markers in INDEX_MARKERS.items():
        definition = _indexdef(conn, name) or ""
        checks[f"index {name} ({definition or 'absent'})"] = all(m in definition for m in markers)
    fks = _role_fks(conn)
    checks[f"one foreign key to {ROLES}, ON DELETE CASCADE ({fks})"] = len(fks) == 1 and fks[0][1] == "c"
    for t, name in ENTITY_CHECKS:
        definition = _checkdef(conn, t, name) or ""
        checks[f"CHECK {name} ({definition or 'absent'})"] = all(m in definition for m in ENTITY_MARKERS)
    for t, n in counts_before.items():
        checks[f"{t} row count unchanged ({n})"] = _scalar(conn, f"SELECT count(*) FROM {t}") == n
    checks["mapping rows unchanged (id, designation, action, role_id)"] = _mapping_rows(conn) == mappings_before
    checks["no role used by two mappings"] = not roles_used_twice(conn)
    for label, ok in checks.items():
        print(f"    {'OK  ' if ok else 'FAIL'} {label}")
    if not all(checks.values()):
        _refuse("verification failed")
    print("    verify OK")
    return changed


def main() -> None:
    from app.db_v2.database import engine_v2

    parser = argparse.ArgumentParser(description="Add the Designation option ids to the Airtable sync's mappings.")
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
            print(f"\n{exc}\nRolled back: nothing was written.")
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
