"""
One-shot helper: create the Task Manager tables (tasks,
task_assignee_relationship) in the database referenced by DATABASE_URL_V2 /
PG_V2_* env vars (see docker-compose.yml's db_v2 service).

Run from the project root:

    python -m scripts.create_task_manager_tables

Safe to run multiple times — uses CREATE TABLE IF NOT EXISTS semantics via
SQLAlchemy's checkfirst=True. It only creates missing tables; it never drops
or alters existing ones. Nothing runs it automatically.
"""

from __future__ import annotations

from app.db_v2.database import BaseV2, engine_v2
from app.db_v2.models.task import TaskAssigneeV2, TaskV2

# Imported only so the FK targets (users, components) are registered on
# BaseV2.metadata; they are NOT in TARGET_TABLES and are never created here.
from app.db_v2.models.component import ComponentV2  # noqa: F401
from app.db_v2.models.user import UserV2  # noqa: F401

# Order matters for a fresh create_all only in that FK targets should exist
# first; SQLAlchemy's metadata sorts this out automatically from the
# ForeignKey declarations, so this list order is just for readable log output.
TARGET_TABLES = [
    TaskV2.__table__,
    TaskAssigneeV2.__table__,
]


def main() -> None:
    print(f"Connecting to: {engine_v2.url.render_as_string(hide_password=True)}")

    with engine_v2.connect() as conn:
        for table in TARGET_TABLES:
            exists = engine_v2.dialect.has_table(conn, table.name)
            print(f"  - {table.name}: {'already exists' if exists else 'will be created'}")

    BaseV2.metadata.create_all(bind=engine_v2, tables=TARGET_TABLES, checkfirst=True)
    print("Done.")


if __name__ == "__main__":
    main()
