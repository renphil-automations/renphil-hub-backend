"""Planning (pure) and, with a disposable PostgreSQL, applying Drive link merges."""

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg2://validation:validation@localhost/validation")
os.environ.setdefault("DATABASE_URL_V2", "postgresql+psycopg2://validation:validation@localhost/validation_v2")

from scripts.merge_duplicate_drive_links import _apply, _load, format_report, plan_merges  # noqa: E402

FILE_ID = "1AbC-dEf_GhIjKlMnOp"
CANONICAL = f"https://drive.google.com/file/d/{FILE_ID}/view"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def row(id, normalized_url, *, reviewed=False, enabled=False, ingested=False, deleted=False, folder_parent_id=None, age=0):
    return {
        "id": id, "normalized_url": normalized_url, "folder_parent_id": folder_parent_id, "deleted": deleted,
        "reviewed_at": T0 if reviewed else None, "ingestion_enabled": enabled, "ingested": ingested,
        "created_at": T0 + timedelta(days=age),
    }


def test_no_plan_without_collisions_and_non_google_rows_are_ignored():
    rows = [row(1, CANONICAL), row(2, "https://example.org/a.pdf"), row(3, "https://example.org/a.pdf?x=1")]
    assert plan_merges(rows, []) == []
    assert format_report([], applied=False) == "No duplicate Google links found."


def test_survivor_prefers_reviewed_then_ingested_then_oldest():
    rows = [
        row(1, f"https://drive.google.com/open?id={FILE_ID}", age=0),
        row(2, f"https://drive.google.com/file/d/{FILE_ID}/edit", reviewed=True, enabled=True, age=5),
        row(3, f"https://drive.google.com/uc?id={FILE_ID}&export=download", reviewed=True, enabled=True, ingested=True, age=9),
    ]
    [plan] = plan_merges(rows, [])
    assert plan.canonical_key == CANONICAL
    assert plan.survivor_id == 3 and plan.loser_ids == [2, 1]
    assert plan.survivor_rekey and plan.retire_keys == {}
    assert not plan.decision_conflict and plan.survivor_ingestion_enabled is None
    # Equal on decision and ingestion: the oldest wins.
    [plan] = plan_merges([row(4, CANONICAL, age=3), row(5, f"{CANONICAL}?usp=sharing", age=1)], [])
    assert plan.survivor_id == 5 and plan.retire_keys == {4: f"{CANONICAL}#hub-merged-into-5"}


def test_conflicting_decisions_choose_the_restrictive_one_and_are_flagged():
    rows = [
        row(1, CANONICAL, reviewed=True, enabled=True, ingested=True),
        row(2, f"{CANONICAL}?usp=sharing", reviewed=True, enabled=False),
    ]
    [plan] = plan_merges(rows, [])
    assert plan.survivor_id == 1 and plan.decisions == {1: True, 2: False}
    assert plan.decision_conflict and plan.survivor_ingestion_enabled is False
    report = format_report([plan], applied=False)
    assert "NEEDS REVIEW" in report and "#1=enabled" in report and "#2=disabled" in report
    assert "usp=sharing" not in report


def test_component_maps_are_moved_without_duplicate_pairs():
    rows = [row(1, CANONICAL, reviewed=True), row(2, f"https://drive.google.com/open?id={FILE_ID}"),
            row(3, f"https://drive.google.com/u/0/file/d/{FILE_ID}/edit")]
    maps = [(10, 1), (10, 2), (11, 2), (11, 3), (12, 3)]
    [plan] = plan_merges(rows, maps)
    assert plan.drop == [(10, 2), (11, 3)]
    assert plan.repoint == [(11, 2), (12, 3)]


def test_folder_children_merged_and_deleted_rows_are_not_merged():
    rows = [
        row(1, CANONICAL),
        row(2, f"{CANONICAL}#hub-folder-50", folder_parent_id=50),
        row(3, f"{CANONICAL}#hub-folder-60"),  # marker alone also excludes it
        row(4, f"https://drive.google.com/open?id={FILE_ID}#hub-merged-into-1", deleted=True),
        row(5, f"https://drive.google.com/open?id={FILE_ID}", deleted=True),
    ]
    assert plan_merges(rows, []) == []


def test_a_deleted_row_holding_the_canonical_key_is_retired():
    rows = [row(1, CANONICAL, deleted=True), row(2, f"{CANONICAL}?usp=sharing"),
            row(3, f"https://drive.google.com/open?id={FILE_ID}")]
    [plan] = plan_merges(rows, [])
    assert plan.survivor_id == 2 and plan.loser_ids == [3]
    assert plan.retire_keys == {1: f"{CANONICAL}#hub-merged-into-2"} and plan.survivor_rekey


def test_docs_and_drive_spellings_of_one_id_are_not_merged():
    rows = [row(1, f"https://docs.google.com/document/d/{FILE_ID}/edit"), row(2, CANONICAL)]
    assert plan_merges(rows, []) == []
    docs = [row(1, f"https://docs.google.com/document/d/{FILE_ID}/edit"),
            row(2, f"https://docs.google.com/document/u/1/d/{FILE_ID}/edit#heading=h.x")]
    [plan] = plan_merges(docs, [])
    assert plan.canonical_key == f"https://docs.google.com/document/d/{FILE_ID}/edit"


@pytest.fixture()
def pg_connection():
    dsn = os.getenv("EXTERNAL_RESOURCES_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set EXTERNAL_RESOURCES_TEST_DATABASE_URL to a disposable PostgreSQL.")
    from sqlalchemy import create_engine, text

    engine = create_engine(dsn)
    with engine.connect() as connection, connection.begin() as transaction:
        schema = f"merge_drive_links_test_{uuid4().hex}"
        connection.execute(text(f"CREATE SCHEMA {schema}"))
        connection.execute(text(f"SET LOCAL search_path TO {schema}"))
        connection.execute(text("""
            CREATE TABLE content_links (
                id INTEGER PRIMARY KEY, normalized_url TEXT NOT NULL UNIQUE, folder_parent_id INTEGER,
                deleted BOOLEAN NOT NULL DEFAULT FALSE, deleted_at TIMESTAMPTZ, reviewed_at TIMESTAMPTZ,
                ingestion_enabled BOOLEAN NOT NULL DEFAULT FALSE, ingested BOOLEAN NOT NULL DEFAULT FALSE,
                acl_refresh_required BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )"""))
        connection.execute(text("""
            CREATE TABLE component_link_map (component_id INTEGER NOT NULL, link_id INTEGER NOT NULL,
                                             UNIQUE (component_id, link_id))"""))
        connection.execute(text("""
            CREATE TABLE content_link_events (id BIGSERIAL PRIMARY KEY, link_id INTEGER NOT NULL, source VARCHAR(16),
                action VARCHAR(64), actor_email VARCHAR(320), reason TEXT, environment VARCHAR(16))"""))
        yield connection
        transaction.rollback()
    engine.dispose()


def test_apply_merges_idempotently_on_postgres(pg_connection):
    from sqlalchemy import text

    pg_connection.execute(text("""
        INSERT INTO content_links (id, normalized_url, folder_parent_id, reviewed_at, ingestion_enabled, ingested, created_at)
        VALUES (1, :canonical, NULL, NOW(), TRUE, TRUE, '2026-01-02'),
               (2, :sharing, NULL, NOW(), FALSE, FALSE, '2026-01-01'),
               (3, :open, NULL, NULL, FALSE, FALSE, '2026-01-03'),
               (4, :child, 1, NULL, FALSE, FALSE, '2026-01-04'),
               (5, 'https://example.org/a.pdf', NULL, NULL, FALSE, FALSE, '2026-01-05')
    """), {"canonical": f"{CANONICAL}?usp=drive_link", "sharing": f"{CANONICAL}?usp=sharing",
           "open": f"https://drive.google.com/open?id={FILE_ID}", "child": f"{CANONICAL}#hub-folder-1"})
    pg_connection.execute(text("INSERT INTO component_link_map VALUES (10, 1), (10, 2), (11, 2), (12, 3)"))

    rows, maps = _load(pg_connection, lock=True)
    plans = plan_merges(rows, maps)
    assert [(plan.survivor_id, plan.loser_ids, plan.decision_conflict) for plan in plans] == [(1, [2, 3], True)]
    _apply(pg_connection, plans, environment="local", actor_email="admin@example.test")

    links = {r.id: r for r in pg_connection.execute(text("SELECT * FROM content_links ORDER BY id"))}
    assert links[1].normalized_url == CANONICAL and not links[1].deleted
    assert links[1].ingestion_enabled is False and links[1].reviewed_at is not None and links[1].acl_refresh_required
    assert links[2].deleted and links[3].deleted and links[2].deleted_at is not None
    assert not links[4].deleted and links[4].normalized_url == f"{CANONICAL}#hub-folder-1"
    assert not links[5].deleted
    assert sorted(tuple(m) for m in pg_connection.execute(text("SELECT component_id, link_id FROM component_link_map"))) == [
        (10, 1), (11, 1), (12, 1)]
    events = pg_connection.execute(text("SELECT link_id, source, action, actor_email FROM content_link_events ORDER BY id")).all()
    assert [tuple(e) for e in events] == [
        (1, "admin", "merged_duplicate_links", "admin@example.test"),
        (2, "admin", "merged_into_link", "admin@example.test"),
        (3, "admin", "merged_into_link", "admin@example.test"),
    ]
    # Second run: nothing left to merge.
    rows, maps = _load(pg_connection, lock=True)
    assert plan_merges(rows, maps) == []
