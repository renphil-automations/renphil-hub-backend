"""The Airtable sync and scope types / Origin
(AI Docs/plan_scope_types_revert_2026-11-20.md, step R-2; R6, R7, R8, §6).

  - a plain Scope (type NULL) is never matched by name: a Cluster or Program
    record named like one is held as `scope_name_taken` (case-insensitively),
    and goes through once the Hub scope is renamed
  - typed scopes keep today's matching (same type links, other type is a
    `scope_type_mismatch`), and win over a plain scope of the same name
  - a Record ID set by hand on a plain scope still links it
  - Origin: "Airtable" on every scope the sync creates; on link only when the
    scope has none, so a Hub-made Cluster / Program keeps "Hub"
  - the edges the sync adds (Cluster -> Program) pass the R10 rule
  - an old ambiguous-match item can't link a plain scope (R2, R6)

Reuses the phase 3 (clusters + programs) and phase 4 (items API) fixtures.
Airtable is never called.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2
from tests import test_airtable_sync_phase3 as p3
from tests import test_airtable_sync_phase4 as p4


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Phase3(p3.SyncFixture):
    def add_scope(self, key: str, name: str, **kw) -> int:
        row = ScopeV2(key=key, name=name, is_universal=False, is_public=False, is_system=False, created_at=_now(), **kw)
        self.db.add(row)
        self.db.commit()
        return row.id

    def row(self, scope_id: int) -> ScopeV2:
        self.db.expire_all()
        return self.db.get(ScopeV2, scope_id)


class TestPlainScopesAreNeverMatchedByName(Phase3):
    def test_a_cluster_named_like_a_plain_scope_is_held(self) -> None:
        plain = self.add_scope("space_hub", "Space", origin="Hub")
        run = self.run_sync(steps=["clusters"])
        self.assertIsNone(self.scope_by_rid(p3.SPACE))
        s = self.row(plain)
        self.assertEqual((s.airtable_record_id, s.type, s.origin), (None, None, "Hub"))
        [item] = self.items("scope_name_taken")
        self.assertEqual((item.entity, item.airtable_record_id), ("cluster", p3.SPACE))
        self.assertEqual((item.payload["reason"], item.payload["taken_by"]["scope_id"]), ("create", plain))
        self.assertIsNone(item.payload["taken_by"]["type"])
        self.assertIsNone(self.record("cluster", p3.SPACE).hub_id)
        self.assertEqual(self.logs(run, "linked"), [])
        self.assertEqual(run.summary["steps"]["clusters"]["held"], 1)

    def test_case_and_spaces_do_not_matter(self) -> None:
        plain = self.add_scope("climate_hub", "climate")  # the record is " Climate "
        self.run_sync(steps=["clusters"])
        self.assertIsNone(self.scope_by_rid(p3.CLIMATE))
        [item] = self.items("scope_name_taken")
        self.assertEqual((item.airtable_record_id, item.payload["taken_by"]["scope_id"]), (p3.CLIMATE, plain))

    def test_a_program_named_like_a_plain_scope_is_held(self) -> None:
        plain = self.add_scope("lone", "Lone Program")
        self.run_sync()
        self.assertIsNone(self.scope_by_rid(p3.P_LONE))
        self.assertIsNone(self.row(plain).airtable_record_id)
        [item] = self.items("scope_name_taken")
        self.assertEqual((item.entity, item.airtable_record_id, item.payload["taken_by"]["scope_id"]), ("program", p3.P_LONE, plain))

    def test_renaming_the_hub_scope_lets_the_record_through(self) -> None:
        plain = self.add_scope("space_hub", "Space")
        self.run_sync(steps=["clusters"])
        self.assertEqual(len(self.items("scope_name_taken")), 1)
        self.rename_in_hub(plain, "Space (Hub team)")
        self.run_sync(steps=["clusters"])
        self.assertEqual(self.items("scope_name_taken"), [])
        created = self.scope_by_rid(p3.SPACE)
        self.assertNotEqual(created.id, plain)
        self.assertEqual((created.name, created.type, created.origin), ("Space", "cluster", "Airtable"))
        self.assertIsNone(self.row(plain).type)

    def test_two_plain_scopes_are_not_ambiguous_but_taken(self) -> None:
        self.add_scope("ocean_a", "Ocean")
        self.add_scope("ocean_b", "ocean")
        self.tables[p3.T_CLUSTERS]["records"].append(p3.cluster("recAPIc8", "OCEAN", "recCOCEAN"))
        self.run_sync(steps=["clusters"])
        self.assertEqual(self.items("scope_ambiguous_match"), [])
        [item] = self.items("scope_name_taken")
        self.assertEqual(item.airtable_record_id, "recCOCEAN")

    def test_a_typed_scope_wins_over_a_plain_one_of_the_same_name(self) -> None:
        plain = self.add_scope("space_plain", "space")
        typed = self.add_scope("space_cluster", "Space", type="cluster", origin="Hub")
        self.run_sync(steps=["clusters"])
        self.assertEqual(self.scope_by_rid(p3.SPACE).id, typed)
        self.assertIsNone(self.row(plain).airtable_record_id)
        self.assertEqual(self.items("scope_ambiguous_match"), [])

    def test_a_typed_scope_of_the_other_type_is_still_a_mismatch(self) -> None:
        program = self.add_scope("space_prog", "Space", type="program")
        self.run_sync(steps=["clusters"])
        self.assertIsNone(self.scope_by_rid(p3.SPACE))
        [item] = self.items("scope_type_mismatch")
        self.assertEqual(item.hub_id, program)

    def test_a_hand_set_record_id_still_links_a_plain_scope(self) -> None:
        plain = self.add_scope("space_hand", "Space by hand", airtable_record_id=p3.SPACE, origin="Hub")
        run = self.run_sync(steps=["clusters"])
        s = self.row(plain)
        self.assertEqual((s.airtable_record_id, s.type, s.origin), (p3.SPACE, "cluster", "Hub"))
        self.assertEqual([l.hub_id for l in self.logs(run, "linked")], [plain])
        self.assertEqual(self.items("scope_name_taken"), [])

    def test_preview_holds_the_same_way(self) -> None:
        plain = self.add_scope("space_hub", "Space")
        run = self.run_sync(steps=["clusters"], preview=True)
        self.assertEqual(run.summary["steps"]["clusters"]["held"], 1)
        self.assertIsNone(self.row(plain).airtable_record_id)


class TestOrigin(Phase3):
    def test_created_scopes_are_airtable(self) -> None:
        self.run_sync()
        for rid, scope_type in [(p3.SPACE, "cluster"), (p3.CLIMATE, "cluster"), (p3.P_SPACE_SCI, "program"), (p3.P_LONE, "program")]:
            with self.subTest(rid=rid):
                s = self.scope_by_rid(rid)
                self.assertEqual((s.type, s.origin), (scope_type, "Airtable"))

    def test_a_linked_hub_made_program_keeps_hub(self) -> None:
        self.row(self.math).origin = "Hub"
        self.db.commit()
        self.run_sync()
        m = self.row(self.math)
        self.assertEqual((m.airtable_record_id, m.type, m.origin), (p3.P_MATH, "program", "Hub"))

    def test_a_linked_scope_with_no_origin_gets_airtable(self) -> None:
        self.assertIsNone(self.row(self.math).origin)  # a row from before the migration
        self.run_sync()
        self.assertEqual(self.row(self.math).origin, "Airtable")

    def test_a_linked_hub_made_cluster_keeps_hub(self) -> None:
        cluster = self.add_scope("space_c", "space", type="cluster", origin="Hub")
        self.run_sync(steps=["clusters"])
        c = self.row(cluster)
        self.assertEqual((c.airtable_record_id, c.origin), (p3.SPACE, "Hub"))

    def test_origin_never_changes_on_later_runs(self) -> None:
        self.run_sync()
        self.at_record(p3.T_CLUSTERS, p3.SPACE)["Name"] = "Deep Space"
        self.at_record(p3.T_CLUSTERS, p3.SPACE)["Origin"] = "Hub"  # an Airtable field is never read
        self.run_sync()
        s = self.scope_by_rid(p3.SPACE)
        self.assertEqual((s.name, s.origin), ("Deep Space", "Airtable"))

    def test_hub_only_scopes_keep_their_origin(self) -> None:
        self.row(self.studio).origin = "Hub"
        self.db.commit()
        self.run_sync()
        self.assertEqual(self.row(self.studio).origin, "Hub")


class TestSyncEdgesPassTheRule(Phase3):
    def test_cluster_to_program_edges_are_added(self) -> None:
        self.run_sync()
        tertiary = self.scope_by_rid(p3.P_TERTIARY).id
        parents = {self.scope_by_rid(p3.CLIMATE).id, self.scope_by_rid(p3.AIS).id}
        self.assertEqual(self.edges(tertiary), {p: "airtable_sync" for p in parents})
        self.assertEqual(
            {(e.parent_scope_id, e.child_scope_id) for e in self.db.query(ScopeEdgeV2).filter_by(source="airtable_sync")},
            {(p, tertiary) for p in parents}
            | {(self.scope_by_rid(p3.SPACE).id, self.scope_by_rid(p3.P_SPACE_SCI).id), (self.scope_by_rid(p3.AIS).id, self.math)},
        )


class Phase4(p4.SyncFixture):
    def ambiguous(self) -> tuple:
        now = _now()
        a = ScopeV2(key="climate_a", name="Climate", type="cluster", is_universal=False, is_public=False, is_system=False, created_at=now)
        b = ScopeV2(key="climate_b", name="climate", type="cluster", origin="Hub", is_universal=False, is_public=False, is_system=False, created_at=now)
        self.db.add_all([a, b])
        self.db.commit()
        self.run_sync(("clusters",))
        return self.item("scope_ambiguous_match", p4.CLIMATE), a.id, b.id

    def scope(self, scope_id: int) -> ScopeV2:
        self.db.expire_all()
        return self.db.get(ScopeV2, scope_id)


class TestAmbiguousResolution(Phase4):
    def test_link_keeps_a_hub_origin(self) -> None:
        item, _a, b = self.ambiguous()
        self.resolved_ok(item.id, "link", {"scope_id": b})
        s = self.scope(b)
        self.assertEqual((s.airtable_record_id, s.type, s.origin), (p4.CLIMATE, "cluster", "Hub"))

    def test_link_fills_an_empty_origin(self) -> None:
        item, a, _b = self.ambiguous()
        self.resolved_ok(item.id, "link", {"scope_id": a})
        self.assertEqual(self.scope(a).origin, "Airtable")

    def test_an_old_item_cannot_link_a_plain_scope(self) -> None:
        item, a, _b = self.ambiguous()
        # As if the item were raised before R-2, when plain scopes were candidates.
        self.scope(a).type = None
        self.db.commit()
        res = self.resolve(item.id, "link", {"scope_id": a})
        self.assertEqual((res.status_code, res.json()["detail"]["code"]), (409, "scope_unavailable"))
        s = self.scope(a)
        self.assertEqual((s.airtable_record_id, s.type), (None, None))


if __name__ == "__main__":
    unittest.main()
