"""
One-shot migration: create the Task Flows schema, in the database referenced
by DATABASE_URL_V2 / PG_V2_* env vars.

Three steps, in this order, in ONE transaction:

  1. Create the new tables, from the models, with
     create_all(checkfirst=True):
       flow_blueprints, blueprint_tasks, blueprint_task_prerequisites,
       task_flows, flow_assignee_relationship, categories,
       flow_categories_relationship, task_categories_relationship

  2. Add the new columns to the existing `tasks` table, each only if missing,
     and each foreign key only if a constraint with that name is missing:
       ALTER TABLE tasks ADD COLUMN abstract_task INTEGER NULL
       ALTER TABLE tasks ADD CONSTRAINT abstract_task_constraint
           FOREIGN KEY (abstract_task) REFERENCES tasks (id)
       ALTER TABLE tasks ADD COLUMN flow_id INTEGER NULL
       ALTER TABLE tasks ADD CONSTRAINT flow_id_constraint
           FOREIGN KEY (flow_id) REFERENCES task_flows (id)
       ALTER TABLE tasks ADD COLUMN blueprint_task_id INTEGER NULL
       ALTER TABLE tasks ADD CONSTRAINT blueprint_task_id_constraint
           FOREIGN KEY (blueprint_task_id) REFERENCES blueprint_tasks (id)
       ALTER TABLE tasks ADD COLUMN is_on_hold BOOLEAN NOT NULL DEFAULT false
       ALTER TABLE tasks ADD COLUMN is_enabled BOOLEAN NOT NULL DEFAULT false

  3. Create `task_prerequisites` with create_all(checkfirst=True). It comes
     after step 1 only because it references `tasks`.

WHY A MIGRATION AND NOT JUST A MODEL CHANGE. `tasks` already exists in the
live database (`scripts/create_task_manager_tables.py` created it), and
`create_all(checkfirst=True)` only ever creates whole tables — it will not
add a column to one that is already there. `TaskV2` already declares the
columns above, so without this script the model and the live schema silently
disagree, and the first request that touches them fails with
UndefinedColumn. Same pattern as `migrate_tab_locked_at.py` (ALTERs) and
`create_v2_schema_tables.py` (create_all).

NO BACKFILL. Every existing `tasks` row gets abstract_task / flow_id /
blueprint_task_id = NULL and is_on_hold / is_enabled = false (the column
DEFAULT). Nothing is dropped, renamed or modified; no data is written.

ONE TRANSACTION. Postgres DDL is transactional, so every step runs on the
same connection inside `engine_v2.begin()`: a failure anywhere rolls back
everything, leaving nothing half-applied.

SAFE TO RUN MULTIPLE TIMES. Tables are created with checkfirst=True, and
every column and foreign key is probed in the catalog first and only added
if missing, so a re-run converges rather than erroring.

POSTGRES ONLY, matching scripts/migrate_tab_locked_at.py. The test suite
builds its schema from the models via `create_all` on in-memory SQLite and
never runs this script; the script refuses on any other dialect rather than
emitting SQL that would fail halfway.

Run from renphil-hub-backend/, with the venv python:

  Dry run (default, no writes):
    PYTHONPATH=. python -m scripts.migrate_task_flows

  Real run (writes, against DATABASE_URL_V2):
    PYTHONPATH=. python -m scripts.migrate_task_flows --commit
"""

from __future__ import annotations

import argparse

from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.db_v2.database import BaseV2, engine_v2
from app.db_v2.models.category import CategoryV2, FlowCategoryV2, TaskCategoryV2
from app.db_v2.models.task import TaskPrerequisiteV2
from app.db_v2.models.task_flow import (
    BlueprintTaskPrerequisiteV2,
    BlueprintTaskV2,
    FlowAssigneeV2,
    FlowBlueprintV2,
    TaskFlowV2,
)

# Imported only so the FK targets (users, components) are registered on
# BaseV2.metadata; they are never created or altered here.
from app.db_v2.models.component import ComponentV2  # noqa: F401
from app.db_v2.models.user import UserV2  # noqa: F401

TABLE = "tasks"

# Step 1. create_all orders these by their ForeignKey declarations, so this
# list order is just for readable log output.
STEP1_TABLES = [
    FlowBlueprintV2.__table__,
    BlueprintTaskV2.__table__,
    BlueprintTaskPrerequisiteV2.__table__,
    TaskFlowV2.__table__,
    FlowAssigneeV2.__table__,
    CategoryV2.__table__,
    FlowCategoryV2.__table__,
    TaskCategoryV2.__table__,
]

# Step 2, taken from TaskV2: (column, column DDL, FK constraint name, FK DDL).
STEP2_COLUMNS = [
    (
        "abstract_task",
        f"ALTER TABLE {TABLE} ADD COLUMN abstract_task INTEGER NULL",
        "abstract_task_constraint",
        f"ALTER TABLE {TABLE} ADD CONSTRAINT abstract_task_constraint "
        "FOREIGN KEY (abstract_task) REFERENCES tasks (id)",
    ),
    (
        "flow_id",
        f"ALTER TABLE {TABLE} ADD COLUMN flow_id INTEGER NULL",
        "flow_id_constraint",
        f"ALTER TABLE {TABLE} ADD CONSTRAINT flow_id_constraint "
        "FOREIGN KEY (flow_id) REFERENCES task_flows (id)",
    ),
    (
        "blueprint_task_id",
        f"ALTER TABLE {TABLE} ADD COLUMN blueprint_task_id INTEGER NULL",
        "blueprint_task_id_constraint",
        f"ALTER TABLE {TABLE} ADD CONSTRAINT blueprint_task_id_constraint "
        "FOREIGN KEY (blueprint_task_id) REFERENCES blueprint_tasks (id)",
    ),
    (
        "is_on_hold",
        f"ALTER TABLE {TABLE} ADD COLUMN is_on_hold BOOLEAN NOT NULL DEFAULT false",
        None,
        None,
    ),
    (
        "is_enabled",
        f"ALTER TABLE {TABLE} ADD COLUMN is_enabled BOOLEAN NOT NULL DEFAULT false",
        None,
        None,
    ),
]

# Step 3.
STEP3_TABLES = [TaskPrerequisiteV2.__table__]

COLUMN_EXISTS_SQL = text(
    """
    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = current_schema()
           AND table_name = :table AND column_name = :column
    )
    """
)

CONSTRAINT_EXISTS_SQL = text(
    """
    SELECT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = to_regclass(:table) AND conname = :name
    )
    """
)


def _column_exists(conn: Connection, column: str) -> bool:
    return bool(conn.execute(COLUMN_EXISTS_SQL, {"table": TABLE, "column": column}).scalar())


def _constraint_exists(conn: Connection, name: str) -> bool:
    return bool(conn.execute(CONSTRAINT_EXISTS_SQL, {"table": TABLE, "name": name}).scalar())


def _plan(conn: Connection) -> tuple[list[str], list[str]]:
    """Print the per-object status and return (tables to create, ALTERs to run)."""
    to_create: list[str] = []
    alters: list[str] = []

    print("\nPlan:")
    print("  Step 1 - new tables:")
    for table in STEP1_TABLES:
        exists = engine_v2.dialect.has_table(conn, table.name)
        print(f"    - {table.name}: {'already exists' if exists else 'will be created'}")
        if not exists:
            to_create.append(table.name)

    print(f"  Step 2 - new columns on {TABLE}:")
    for column, column_sql, fk_name, fk_sql in STEP2_COLUMNS:
        exists = _column_exists(conn, column)
        print(f"    - {TABLE}.{column} column: {'already exists' if exists else 'will be added'}")
        if not exists:
            alters.append(column_sql)
        if fk_name is not None:
            fk_exists = _constraint_exists(conn, fk_name)
            print(f"    - {fk_name} constraint: {'already exists' if fk_exists else 'will be added'}")
            if not fk_exists:
                alters.append(fk_sql)

    print("  Step 3 - new tables:")
    for table in STEP3_TABLES:
        exists = engine_v2.dialect.has_table(conn, table.name)
        print(f"    - {table.name}: {'already exists' if exists else 'will be created'}")
        if not exists:
            to_create.append(table.name)

    return to_create, alters


def main() -> None:
    parser = argparse.ArgumentParser(description="Create the Task Flows schema.")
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

    # In commit mode the plan is read inside the same transaction that applies
    # it, so nothing can change between the check and the write. A dry run
    # uses a plain connection, which is rolled back when it closes.
    with (engine_v2.connect() if dry_run else engine_v2.begin()) as conn:
        # Guard against pointing this at the wrong database entirely: if
        # `tasks` is not here, the Task Manager release has not been applied.
        if not engine_v2.dialect.has_table(conn, TABLE):
            print(f"  REFUSING: table {TABLE!r} does not exist. Is this the right database?")
            print("  Run scripts/create_task_manager_tables.py first.")
            raise SystemExit(1)

        to_create, alters = _plan(conn)

        if not to_create and not alters:
            print("\nNothing to do — already up to date.")
            return

        if dry_run:
            print("\nWould create tables:")
            for name in to_create:
                print(f"    {name}")
            print("\nWould run:")
            for sql in alters:
                print(f"    {sql};")
            print("\n" + "=" * 70)
            print("This was a DRY RUN — nothing was written. Re-run with --commit to apply.")
            print("=" * 70)
            return

        BaseV2.metadata.create_all(bind=conn, tables=STEP1_TABLES, checkfirst=True)
        print("\n    step 1: new tables created")

        for sql in alters:
            conn.execute(text(sql))
            print(f"    ran: {sql}")

        BaseV2.metadata.create_all(bind=conn, tables=STEP3_TABLES, checkfirst=True)
        print("    step 3: task_prerequisites created")

    with engine_v2.connect() as conn:
        print("\nVerified:")
        for table in STEP1_TABLES + STEP3_TABLES:
            print(f"  - {table.name} present = {engine_v2.dialect.has_table(conn, table.name)}")
        for column, _, fk_name, _ in STEP2_COLUMNS:
            print(f"  - {TABLE}.{column} present = {_column_exists(conn, column)}")
            if fk_name is not None:
                print(f"  - {fk_name} present = {_constraint_exists(conn, fk_name)}")

    print("\n" + "=" * 70)
    print("Changes committed.")
    print("=" * 70)


if __name__ == "__main__":
    main()
