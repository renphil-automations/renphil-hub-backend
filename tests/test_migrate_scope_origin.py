"""scripts/migrate_scope_origin.py (AI Docs/plan_scope_types_revert_2026-11-20.md,
step R-2; R8, R9).

  - column absent (Sandbox, prod): added, backfilled, CHECK added
  - column present with the right shape (Dev, from PS-1): accepted, backfilled
  - a wrong shape, a bad value, or a different constraint under the name: refused
  - backfill: linked -> 'Airtable', others -> 'Hub'; values already there kept
  - everything done: "Nothing to do", no lock, still verified
  - work found again under the lock (a second run, the app writing)

The SQL runs against a small in-memory stand-in for the scopes table (the
script is Postgres-only: information_schema, pg_constraint, LOCK TABLE).
Same approach as tests/test_scope_program_fields_revert.py on the archive
branch. No database.
"""

from __future__ import annotations

import io
import os
import re
import unittest
from contextlib import redirect_stdout
from unittest import mock

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg2://validation:validation@localhost/validation")
os.environ.setdefault("DATABASE_URL_V2", "postgresql+psycopg2://validation:validation@localhost/validation_v2")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-migrate-scope-origin-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")

from scripts import migrate_scope_origin as migration  # noqa: E402

PG_CHECK = (
    "CHECK (((origin IS NULL) OR ((origin)::text = ANY ((ARRAY['Hub'::character varying, "
    "'Airtable'::character varying])::text[]))))"
)


class _Result:
    def __init__(self, value=None, rows=None) -> None:
        self._value = value
        self._rows = rows or []

    def scalar(self):
        return self._value

    def all(self):
        return self._rows


class FakeScopes:
    """Answers exactly the statements the migration sends; anything else
    fails the test, so a new statement can't slip in unnoticed."""

    def __init__(self, linked: int = 2, unlinked: int = 3, *, column: bool = False, constraint: str | None = None) -> None:
        self.columns: dict[str, tuple] = {
            "id": ("integer", None, "NO", None),
            "airtable_record_id": ("character varying", 32, "YES", None),
        }
        if column:
            self.columns["origin"] = migration.SHAPE
        self.rows = [{"id": i + 1, "airtable_record_id": f"rec{i}" if i < linked else None} for i in range(linked + unlinked)]
        if column:
            for r in self.rows:
                r["origin"] = None
        self.constraint = constraint
        self.statements: list[str] = []

    def set(self, scope_id: int, value) -> None:
        self.rows[scope_id - 1]["origin"] = value

    def _where(self, row: dict, clause: str) -> bool:
        checks = {
            "origin IS NULL": lambda r: r.get("origin") is None,
            "origin IS NOT NULL": lambda r: r.get("origin") is not None,
            "airtable_record_id IS NOT NULL": lambda r: r["airtable_record_id"] is not None,
            "airtable_record_id IS NULL": lambda r: r["airtable_record_id"] is None,
            "origin NOT IN ('Hub', 'Airtable')": lambda r: r.get("origin") not in ("Hub", "Airtable"),
        }
        return all(checks[part](row) for part in clause.split(" AND "))

    # ── the Connection surface used by the script ──
    def execute(self, clause, params=None):
        sql = str(clause).strip()
        self.statements.append(sql)
        if sql == migration.COUNT_ROWS:
            return _Result(len(self.rows))
        m = re.fullmatch(r"SELECT count\(\*\) FROM scopes WHERE (.+)", sql)
        if m:
            return _Result(sum(1 for r in self.rows if self._where(r, m.group(1))))
        if sql == migration.COUNT_VALUES:
            counts: dict[str, int] = {}
            for r in self.rows:
                if r.get("origin") is not None:
                    counts[r["origin"]] = counts.get(r["origin"], 0) + 1
            return _Result(rows=sorted(counts.items()))
        m = re.fullmatch(r"SELECT id FROM scopes WHERE (.+) ORDER BY id LIMIT (\d+)", sql)
        if m:
            ids = [r["id"] for r in self.rows if self._where(r, m.group(1))]
            return _Result(rows=[(i,) for i in ids[: int(m.group(2))]])
        if sql == migration.ADD_COLUMN:
            assert "origin" not in self.columns, "column added twice"
            self.columns["origin"] = migration.SHAPE
            for r in self.rows:
                r["origin"] = None
            return _Result()
        m = re.fullmatch(r"UPDATE scopes SET origin = '(\w+)' WHERE (.+)", sql)
        if m:
            for r in self.rows:
                if self._where(r, m.group(2)):
                    r["origin"] = m.group(1)
            return _Result()
        if sql == migration.ADD_CHECK:
            assert self.constraint is None, "constraint added twice"
            if any(r.get("origin") not in (None, "Hub", "Airtable") for r in self.rows):
                raise AssertionError("CHECK would fail")
            self.constraint = PG_CHECK
            return _Result()
        raise AssertionError(f"unexpected SQL: {sql}")


class MigrateTest(unittest.TestCase):
    def run_migration(self, db: FakeScopes, *, on_lock=None) -> tuple[bool, str, list]:
        locks = []

        def lock(_conn) -> None:
            locks.append(True)
            if on_lock:
                on_lock()

        out = io.StringIO()
        with (
            mock.patch.object(migration, "_columns", lambda _conn: dict(db.columns)),
            mock.patch.object(migration, "_constraint", lambda _conn: db.constraint),
            mock.patch.object(migration, "_lock_scopes", lock),
            redirect_stdout(out),
        ):
            changed = migration.migrate(db)
        return changed, out.getvalue(), locks

    def writes(self, db: FakeScopes) -> list[str]:
        return [s for s in db.statements if s.startswith(("ALTER", "UPDATE"))]

    def origins(self, db: FakeScopes) -> list:
        return [r.get("origin") for r in db.rows]

    # ── the statements ──

    def test_ddl_matches_the_model(self) -> None:
        self.assertEqual(migration.ADD_COLUMN, "ALTER TABLE scopes ADD COLUMN origin VARCHAR(64) NULL")
        self.assertEqual(
            migration.ADD_CHECK,
            "ALTER TABLE scopes ADD CONSTRAINT ck_scopes_origin CHECK (origin IS NULL OR origin IN ('Hub', 'Airtable'))",
        )
        from app.db_v2.models.scope import ScopeV2

        [check] = [c for c in ScopeV2.__table__.constraints if getattr(c, "name", None) == "ck_scopes_origin"]
        self.assertEqual(str(check.sqltext), migration.CHECK_SQL)

    def test_constraint_ok(self) -> None:
        self.assertTrue(migration._constraint_ok(PG_CHECK))
        self.assertFalse(migration._constraint_ok("CHECK (((origin)::text = 'Hub'::text))"))
        self.assertFalse(migration._constraint_ok(None))

    # ── the runs ──

    def test_absent_column_is_added_filled_and_checked(self) -> None:
        db = FakeScopes(linked=2, unlinked=3)
        changed, out, locks = self.run_migration(db)
        self.assertTrue(changed)
        self.assertEqual(locks, [True])
        self.assertEqual(self.writes(db), [migration.ADD_COLUMN, migration.FILL_LINKED, migration.FILL_HUB, migration.ADD_CHECK])
        self.assertEqual(self.origins(db), ["Airtable", "Airtable", "Hub", "Hub", "Hub"])
        self.assertIn("verify OK", out)

    def test_devs_existing_column_is_accepted(self) -> None:
        db = FakeScopes(linked=1, unlinked=2, column=True)
        changed, out, _ = self.run_migration(db)
        self.assertTrue(changed)
        self.assertEqual(self.writes(db), [migration.FILL_LINKED, migration.FILL_HUB, migration.ADD_CHECK])
        self.assertEqual(self.origins(db), ["Airtable", "Hub", "Hub"])
        self.assertIn("present", out)

    def test_values_already_there_are_kept(self) -> None:
        db = FakeScopes(linked=2, unlinked=2, column=True)
        db.set(1, "Hub")  # a linked Hub-made scope keeps Hub (plan §6)
        db.set(3, "Airtable")
        changed, out, _ = self.run_migration(db)
        self.assertTrue(changed)
        self.assertEqual(self.origins(db), ["Hub", "Airtable", "Airtable", "Hub"])
        self.assertIn("'Airtable': 1 + 1 filled", out)
        self.assertIn("'Hub': 1 + 1 filled", out)

    def test_only_unlinked_left_skips_the_linked_update(self) -> None:
        db = FakeScopes(linked=1, unlinked=1, column=True, constraint=PG_CHECK)
        db.set(1, "Airtable")
        changed, _, _ = self.run_migration(db)
        self.assertTrue(changed)
        self.assertEqual(self.writes(db), [migration.FILL_HUB])

    def test_nothing_to_do(self) -> None:
        db = FakeScopes(linked=1, unlinked=1, column=True, constraint=PG_CHECK)
        db.set(1, "Airtable")
        db.set(2, "Hub")
        changed, out, locks = self.run_migration(db)
        self.assertFalse(changed)
        self.assertEqual((locks, self.writes(db)), ([], []))
        self.assertIn("Nothing to do", out)
        self.assertIn("verify OK", out)

    def test_only_the_check_missing(self) -> None:
        db = FakeScopes(linked=0, unlinked=1, column=True)
        db.set(1, "Hub")
        changed, _, _ = self.run_migration(db)
        self.assertTrue(changed)
        self.assertEqual(self.writes(db), [migration.ADD_CHECK])

    def test_empty_table(self) -> None:
        db = FakeScopes(linked=0, unlinked=0)
        changed, out, _ = self.run_migration(db)
        self.assertTrue(changed)
        self.assertEqual(self.writes(db), [migration.ADD_COLUMN, migration.ADD_CHECK])
        self.assertIn("verify OK", out)

    # ── refusals ──

    def test_wrong_shape_refuses(self) -> None:
        for shape in [("text", None, "YES", None), ("character varying", 32, "YES", None),
                      ("character varying", 64, "NO", None), ("character varying", 64, "YES", "'Hub'::character varying")]:
            with self.subTest(shape=shape):
                db = FakeScopes(column=True)
                db.columns["origin"] = shape
                with self.assertRaises(RuntimeError) as ctx:
                    self.run_migration(db)
                self.assertTrue(str(ctx.exception).startswith("REFUSING"))
                self.assertEqual(self.writes(db), [])

    def test_a_bad_value_refuses_and_lists_ids(self) -> None:
        db = FakeScopes(linked=1, unlinked=2, column=True)
        db.set(2, "Program origin")
        with self.assertRaises(RuntimeError) as ctx:
            self.run_migration(db)
        msg = str(ctx.exception)
        self.assertIn("'Program origin' (1)", msg)
        self.assertIn("Scope id 2", msg)
        self.assertEqual(self.writes(db), [])

    def test_a_different_constraint_under_the_name_refuses(self) -> None:
        db = FakeScopes(column=True, constraint="CHECK (((origin)::text = 'Hub'::text))")
        with self.assertRaises(RuntimeError):
            self.run_migration(db)
        self.assertEqual(self.writes(db), [])

    def test_no_table_refuses(self) -> None:
        db = FakeScopes()
        db.columns = {}
        with self.assertRaises(RuntimeError):
            self.run_migration(db)

    # ── under the lock ──

    def test_state_is_read_again_under_the_lock(self) -> None:
        db = FakeScopes(linked=1, unlinked=1)

        def another_run_added_the_column() -> None:
            db.columns["origin"] = migration.SHAPE
            for r in db.rows:
                r["origin"] = None
            db.rows[0]["origin"] = "Airtable"

        changed, out, _ = self.run_migration(db, on_lock=another_run_added_the_column)
        self.assertTrue(changed)
        self.assertEqual(self.writes(db), [migration.FILL_HUB, migration.ADD_CHECK])
        self.assertEqual(self.origins(db), ["Airtable", "Hub"])
        self.assertIn("verify OK", out)

    def test_a_bad_value_written_before_the_lock_refuses(self) -> None:
        db = FakeScopes(linked=1, unlinked=1, column=True)
        with self.assertRaises(RuntimeError):
            self.run_migration(db, on_lock=lambda: db.set(2, "Elsewhere"))
        self.assertEqual(self.writes(db), [])

    def test_verification_catches_a_lost_row(self) -> None:
        db = FakeScopes(linked=1, unlinked=1)
        real = db.execute

        def losing(clause, params=None):
            result = real(clause, params)
            if str(clause).strip() == migration.ADD_CHECK:
                db.rows.pop()
            return result

        db.execute = losing
        with self.assertRaises(RuntimeError) as ctx:
            self.run_migration(db)
        self.assertIn("verification failed", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
