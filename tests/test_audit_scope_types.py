"""scripts/audit_scope_types.py (AI Docs/plan_scope_types_revert_2026-11-20.md,
step R-2; R7, R10, R11): a read-only report.

Runs `audit()` and `print_report()` against an in-memory SQLite v2 schema
and checks that nothing is written.
"""

from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone

from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg2://validation:validation@localhost/validation")
os.environ.setdefault("DATABASE_URL_V2", "postgresql+psycopg2://validation:validation@localhost/validation_v2")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-audit-scope-types-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.db_v2.database import BaseV2  # noqa: E402
from app.db_v2.models.airtable_sync import AirtableSyncRecordV2  # noqa: E402
from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2  # noqa: E402
from scripts import audit_scope_types as audit  # noqa: E402


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AuditTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

        @event.listens_for(self.engine, "connect")
        def _fk(dbapi_connection, _record):
            cur = dbapi_connection.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        BaseV2.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def scope(self, name: str, scope_type: str | None = None, **kw) -> int:
        row = ScopeV2(key=name.lower().replace(" ", "_"), name=name, type=scope_type, is_universal=False,
                      is_public=False, is_system=False, created_at=_now(), **kw)
        self.db.add(row)
        self.db.flush()
        return row.id

    def edge(self, parent: int, child: int, source: str = "manual") -> int:
        row = ScopeEdgeV2(parent_scope_id=parent, child_scope_id=child, source=source, created_at=_now())
        self.db.add(row)
        self.db.flush()
        return row.id

    def record(self, entity: str, rid: str, name: str | None, hub_id: int | None = None) -> None:
        self.db.add(AirtableSyncRecordV2(entity=entity, airtable_record_id=rid, hub_id=hub_id,
                                         latest_airtable={"record_id": rid, "name": name} if name is not None else None))
        self.db.flush()

    def counts(self) -> tuple[int, int, int]:
        return (
            self.db.query(ScopeV2).count(),
            self.db.query(ScopeEdgeV2).count(),
            self.db.query(AirtableSyncRecordV2).count(),
        )

    def test_bad_edges(self) -> None:
        c1, c2 = self.scope("C1", "cluster", origin="Hub"), self.scope("C2", "cluster", origin="Hub")
        p1, p2 = self.scope("P1", "program", origin="Hub"), self.scope("P2", "program", origin="Hub")
        plain = self.scope("Plain", origin="Hub")
        bad = {self.edge(c1, c2), self.edge(p1, p2), self.edge(p1, c1, "airtable_sync")}
        for p, c in [(c1, p1), (c2, p1), (plain, c1), (p2, plain), (plain, p2)]:
            self.edge(p, c)
        self.db.commit()
        report = audit.audit(self.db)
        self.assertEqual({e["edge_id"] for e in report["bad_edges"]}, bad)
        [sync_edge] = [e for e in report["bad_edges"] if e["source"] == "airtable_sync"]
        self.assertEqual((sync_edge["parent"]["type"], sync_edge["child"]["type"]), ("program", "cluster"))

    def test_plain_scopes_named_like_records(self) -> None:
        plain = self.scope("space", origin="Hub")
        self.scope("Climate", "cluster", origin="Hub")  # typed: not held
        linked_plain = self.scope("Lone", origin="Hub", airtable_record_id="recHAND")
        self.record("cluster", "recC1", " Space ")
        self.record("cluster", "recC2", "Climate")
        self.record("program", "recP1", "Lone")
        self.record("program", "recP2", None)
        self.record("user", "recU1", "space")  # not a scope entity
        self.db.commit()
        report = audit.audit(self.db)
        self.assertEqual(
            [(h["scope_id"], h["entity"], h["airtable_record_id"]) for h in report["plain_scopes_named_like_records"]],
            [(plain, "cluster", "recC1")],
        )
        self.assertEqual([h["scope_id"] for h in report["plain_scopes_with_record_id"]], [linked_plain])

    def test_scopes_without_origin(self) -> None:
        a = self.scope("A")
        b = self.scope("B", "cluster", airtable_record_id="recB")
        self.scope("C", origin="Hub")
        self.db.commit()
        report = audit.audit(self.db)
        self.assertEqual([(m["scope_id"], m["linked"]) for m in report["scopes_without_origin"]], [(a, False), (b, True)])

    def test_clean_database(self) -> None:
        c, p = self.scope("C", "cluster", origin="Airtable"), self.scope("P", "program", origin="Airtable")
        self.edge(c, p, "airtable_sync")
        self.db.commit()
        report = audit.audit(self.db)
        self.assertEqual(report, {k: [] for k in report})
        out = io.StringIO()
        with redirect_stdout(out):
            audit.print_report(report)
        self.assertIn("type rules: 0", out.getvalue())

    def test_report_prints_and_writes_nothing(self) -> None:
        c1, c2 = self.scope("C1", "cluster"), self.scope("C2", "cluster")
        self.edge(c1, c2)
        self.scope("Space")
        self.record("cluster", "recC", "Space")
        self.db.commit()
        before = self.counts()
        out = io.StringIO()
        with redirect_stdout(out):
            audit.print_report(audit.audit(self.db))
        text = out.getvalue()
        self.assertIn("'C1' (id 1, cluster) contains 'C2' (id 2, cluster)", text)
        self.assertIn("vs cluster 'Space' (Record ID recC)", text)
        self.assertIn("migrate_scope_origin", text)
        self.assertFalse(self.db.new or self.db.dirty or self.db.deleted)
        self.assertEqual(self.counts(), before)
        self.assertNotIn("—", text)


if __name__ == "__main__":
    unittest.main()
