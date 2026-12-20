"""`scripts/migrate_users_send_to_airtable.py` (middleware plan §5.9, phase
C-4): what can be checked without Postgres.

The script's `migrate()` reads `information_schema` and takes `LOCK TABLE`,
so it runs on Postgres only and is NOT run here. Covered instead:

* `ConstantsTests`: the SQL names the right table, column and answers;
  `KEPT_ANSWERS` are exactly the "deleted from Airtable" answers that
  `resolutions._user_deleted` unlinks the person on; the model column has the
  shape the script adds and verifies.
* `KeptRowsTests`: `SET_KEPT_DML` itself, run on in-memory SQLite over the
  app's own tables, sets FALSE on exactly the people kept in the Hub.
* `ResolutionTests`: the live code path the migration backfills for,
  `resolutions._user_deleted`, leaves a kept person off and unlinked.
* `GuardTests`: `main()` refuses a dialect that is not Postgres before it
  opens a connection.

Never reaches a real database: `engine_v2` is only ever read for its dialect,
and is replaced by a stand-in.
"""

from __future__ import annotations

import contextlib
import io
import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import Boolean, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg2://validation:validation@localhost/validation",
)
os.environ.setdefault(
    "DATABASE_URL_V2",
    "postgresql+psycopg2://validation:validation@localhost/validation_v2",
)
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-send-to-airtable-migration-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.db_v2.database import BaseV2  # noqa: E402
from app.db_v2.models.airtable_sync import AirtableSyncItemV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.services.airtable_sync import resolutions  # noqa: E402
from scripts import migrate_users_send_to_airtable as script  # noqa: E402

RECORD_ID = "recAAAAAAAAAAAAAA"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ConstantsTests(unittest.TestCase):
    def test_the_names_match_the_models(self) -> None:
        self.assertEqual(script.USERS, UserV2.__tablename__)
        self.assertEqual(script.ITEMS, AirtableSyncItemV2.__tablename__)
        self.assertIn(script.COLUMN, UserV2.__table__.columns)

    def test_the_model_column_is_a_nullable_boolean_with_no_default(self) -> None:
        column = UserV2.__table__.columns[script.COLUMN]
        self.assertIsInstance(column.type, Boolean)
        self.assertTrue(column.nullable)
        self.assertIsNone(column.default)
        self.assertIsNone(column.server_default)

    def test_the_ddl_adds_that_column_and_nothing_else(self) -> None:
        self.assertEqual(script.ADD_COLUMN_DDL, "ALTER TABLE users ADD COLUMN send_to_airtable BOOLEAN NULL")

    def test_kept_answers_are_the_user_deleted_answers_that_keep_the_person(self) -> None:
        self.assertEqual(set(script.KEPT_ANSWERS), set(resolutions.CHOICES["user_deleted"]) - {"delete_user"})
        self.assertEqual(set(script.KEPT_ANSWERS), {"keep", "remove_synced_access"})

    def test_the_update_only_ever_sets_false_on_users(self) -> None:
        self.assertTrue(script.SET_KEPT_DML.startswith("UPDATE users SET send_to_airtable = FALSE WHERE "))
        for fragment in (
            "is_deleted IS FALSE",
            "airtable_record_id IS NULL",
            "FROM airtable_sync_items",
            "entity = 'user'",
            "kind = 'user_deleted'",
            "status = 'resolved'",
            "resolution IN ('keep', 'remove_synced_access')",
            "hub_id IS NOT NULL",
        ):
            self.assertIn(fragment, script.KEPT_WHERE)

    def test_right_shape_accepts_only_boolean_null_no_default(self) -> None:
        self.assertTrue(script._right_shape(("boolean", "YES", None)))
        for column in (("boolean", "NO", None), ("boolean", "YES", "false"), ("text", "YES", None)):
            self.assertFalse(script._right_shape(column), column)


class _Database(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        BaseV2.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def person(self, key: str, **columns) -> int:
        row = UserV2(work_email=f"{key}@renphil.org", name=key, created_at=_now(), updated_at=_now(), **columns)
        self.db.add(row)
        self.db.flush()
        return row.id

    def item(self, hub_id: int | None, *, resolution: str | None, **columns) -> AirtableSyncItemV2:
        columns.setdefault("entity", "user")
        columns.setdefault("kind", "user_deleted")
        columns.setdefault("status", "resolved" if resolution else "open")
        row = AirtableSyncItemV2(
            airtable_record_id=f"rec{len(self.db.new) + self.db.query(AirtableSyncItemV2).count():014d}",
            hub_id=hub_id,
            fingerprint="f",
            resolution=resolution,
            **columns,
        )
        self.db.add(row)
        self.db.flush()
        return row

    def setting(self, user_id: int):
        self.db.expire_all()
        return self.db.get(UserV2, user_id).send_to_airtable


class KeptRowsTests(_Database):
    def run_update(self) -> int:
        self.db.commit()
        count = self.db.execute(text(script.SET_KEPT_DML)).rowcount
        self.db.commit()
        return count

    def test_people_kept_after_deleted_from_airtable_are_set_to_false(self) -> None:
        kept = self.person("kept")
        removed = self.person("removed")
        self.item(kept, resolution="keep")
        self.item(removed, resolution="remove_synced_access")
        self.assertEqual(self.run_update(), 2)
        self.assertIs(self.setting(kept), False)
        self.assertIs(self.setting(removed), False)

    def test_everyone_else_stays_not_decided(self) -> None:
        people = {
            "made in the Hub, no item": self.person("plain"),
            "linked again since": self.person("linked", airtable_record_id=RECORD_ID),
            "soft-deleted since": self.person("gone", is_deleted=True),
            "item still open": self.person("open"),
            "answered delete_user": self.person("deleted"),
            "another kind answered keep": self.person("otherkind"),
            "another entity with the same id": self.person("otherentity"),
            "item skipped, not resolved": self.person("skipped"),
        }
        self.item(people["linked again since"], resolution="keep")
        self.item(people["soft-deleted since"], resolution="remove_synced_access")
        self.item(people["item still open"], resolution=None)
        self.item(people["answered delete_user"], resolution="delete_user")
        self.item(people["another kind answered keep"], resolution="keep", kind="assignment_removed")
        self.item(people["another entity with the same id"], resolution="keep", entity="cluster")
        self.item(people["item skipped, not resolved"], resolution="keep", status="superseded")
        self.item(None, resolution="keep")
        self.assertEqual(self.run_update(), 0)
        for label, user_id in people.items():
            self.assertIsNone(self.setting(user_id), label)

    def test_the_count_query_agrees_with_the_update(self) -> None:
        for key, resolution in (("a", "keep"), ("b", "remove_synced_access"), ("c", "delete_user")):
            self.item(self.person(key), resolution=resolution)
        self.db.commit()
        expected = self.db.execute(text(f"SELECT count(*) FROM {script.USERS} WHERE {script.KEPT_WHERE}")).scalar()
        self.assertEqual(expected, 2)
        self.assertEqual(self.run_update(), expected)

    def test_a_person_with_two_such_items_is_one_row(self) -> None:
        kept = self.person("twice")
        self.item(kept, resolution="keep")
        self.item(kept, resolution="remove_synced_access")
        self.assertEqual(self.run_update(), 1)
        self.assertIs(self.setting(kept), False)


class ResolutionTests(_Database):
    """New answers need no backfill: `_user_deleted` itself turns the
    setting off on the two answers the migration looks for."""

    def answer(self, choice: str, *, setting=None) -> UserV2:
        user_id = self.person("subject", airtable_record_id=RECORD_ID, send_to_airtable=setting)
        self.db.commit()
        written: list[tuple] = []
        res = SimpleNamespace(
            db=self.db,
            rid=RECORD_ID,
            choice=choice,
            item=SimpleNamespace(hub_id=user_id),
            record=lambda _entity: None,
            write=lambda action, **details: written.append((action, details)),
            current=None,
        )
        with mock.patch.object(resolutions, "retire_person_pairs"):
            result = resolutions._user_deleted(res)
        self.assertEqual(result, {"applied": True, "user_id": user_id})
        self.db.commit()
        self.db.expire_all()
        return self.db.get(UserV2, user_id)

    def test_keep_and_remove_synced_access_unlink_and_turn_the_setting_off(self) -> None:
        for choice in script.KEPT_ANSWERS:
            for setting in (None, True):
                with self.subTest(choice=choice, setting=setting):
                    user = self.answer(choice, setting=setting)
                    self.assertIsNone(user.airtable_record_id)
                    self.assertIs(user.send_to_airtable, False)
                    self.assertFalse(user.is_deleted)
                    self.db.delete(user)
                    self.db.commit()


class GuardTests(unittest.TestCase):
    def run_main(self, engine, *argv: str) -> tuple[object, str]:
        out = io.StringIO()
        with mock.patch.object(script, "engine_v2", engine), mock.patch(
            "sys.argv", ["migrate_users_send_to_airtable", *argv]
        ), contextlib.redirect_stdout(out):
            try:
                script.main()
            except SystemExit as exc:
                return exc.code, out.getvalue()
        return None, out.getvalue()

    def engine(self, dialect: str) -> mock.MagicMock:
        engine = mock.MagicMock()
        engine.dialect.name = dialect
        engine.url.host = "localhost"
        engine.url.database = "validation"
        engine.connect.side_effect = AssertionError("the script opened a connection")
        return engine

    def test_a_non_postgres_dialect_is_refused_before_any_connection(self) -> None:
        for argv in ((), ("--commit",)):
            engine = self.engine("sqlite")
            code, output = self.run_main(engine, *argv)
            self.assertEqual(code, 1)
            self.assertIn("REFUSING", output)
            engine.connect.assert_not_called()

    def test_the_default_is_a_dry_run(self) -> None:
        _code, output = self.run_main(self.engine("sqlite"))
        self.assertIn("DRY RUN", output)
        self.assertNotIn("COMMIT MODE", output)
        _code, output = self.run_main(self.engine("sqlite"), "--commit")
        self.assertIn("COMMIT MODE", output)


if __name__ == "__main__":
    unittest.main()
