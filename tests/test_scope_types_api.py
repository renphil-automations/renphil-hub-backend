"""Scope types, Origin and the edge type rules on the Access Management API
(AI Docs/plan_scope_types_revert_2026-11-20.md, step R-2; R1, R2, R8, R10).

  - `type` on create only (Scope = null, Cluster, Program); never on update
  - `type` with is_universal / is_public: 409 `scope_type_locked`, nothing made
  - `origin` is server-set ("Hub"), on the open reads, in no request body
  - GET /scopes/linked-ids is admin-only
  - the edge matrix: Cluster -> Cluster, Program -> Program and
    Program -> Cluster refused (409 `scope_edge_type_not_allowed`), through
    the edge endpoint and `parent_ids` on create; everything else allowed,
    a Program under several Clusters included
  - edges from before the rule stay readable and removable (R11)

Same in-memory SQLite router fixture as tests/test_rbac_api.py.
"""

from __future__ import annotations

import itertools
import unittest
from datetime import datetime, timezone

from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2
from app.services import rbac_service
from app.services.rbac_graph_service import (
    REFUSED_SCOPE_EDGE_TYPES,
    RbacGraphError,
    create_scope_edge,
    scope_edge_type_allowed,
)
from tests.test_rbac_api import RbacApiFixture

TYPES = (None, "cluster", "program")
EM_DASH = "—"


class Fixture(RbacApiFixture):
    _n = 0

    def create(self, name: str, scope_type: str | None = None, **extra):
        body = {"key": name.lower().replace(" ", "_"), "name": name, **extra}
        if scope_type is not None or "type" in extra:
            body.setdefault("type", scope_type)
        return self.client.post("/v2/rbac/scopes", json=body, headers=self.admin)

    def make(self, scope_type: str | None, name: str | None = None) -> int:
        Fixture._n += 1
        name = name or f"{scope_type or 'scope'} {Fixture._n}"
        res = self.create(name, scope_type)
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()["data"]["id"]

    def row(self, scope_id: int) -> ScopeV2:
        self.db.expire_all()
        return self.db.get(ScopeV2, scope_id)

    def add_edge(self, parent: int, child: int):
        return self.client.post(f"/v2/rbac/scopes/{parent}/children/{child}", headers=self.admin)


# ---------------------------------------------------------
# Create / update
# ---------------------------------------------------------


class TestCreateWithType(Fixture):
    def test_each_type(self) -> None:
        for scope_type in TYPES:
            with self.subTest(type=scope_type):
                res = self.create(f"New {scope_type}", scope_type)
                self.assertEqual(res.status_code, 201, res.text)
                data = res.json()["data"]
                self.assertEqual((data["type"], data["origin"]), (scope_type, "Hub"))
                row = self.row(data["id"])
                self.assertEqual((row.type, row.origin), (scope_type, "Hub"))

    def test_type_omitted_is_a_plain_scope(self) -> None:
        res = self.client.post("/v2/rbac/scopes", json={"key": "plain", "name": "Plain"}, headers=self.admin)
        self.assertEqual(res.status_code, 201, res.text)
        self.assertEqual((res.json()["data"]["type"], res.json()["data"]["origin"]), (None, "Hub"))

    def test_unknown_type_is_a_422(self) -> None:
        for bad in ("fund", "Cluster", "", 1):
            with self.subTest(type=bad):
                res = self.client.post(
                    "/v2/rbac/scopes", json={"key": "bad", "name": "Bad", "type": bad}, headers=self.admin
                )
                self.assertEqual(res.status_code, 422, res.text)
        self.assertEqual(self.db.query(ScopeV2).filter(ScopeV2.key == "bad").count(), 0)

    def test_type_with_universal_is_locked_and_makes_nothing(self) -> None:
        res = self.create("Top", "cluster", is_universal=True)
        self.assertEqual(res.status_code, 409, res.text)
        detail = res.json()["detail"]
        self.assertEqual((detail["code"], detail["reason"], detail["type"]), ("scope_type_locked", "universal", "cluster"))
        self.assertNotIn(EM_DASH, detail["message"])
        self.assertEqual(self.db.query(ScopeV2).filter(ScopeV2.key == "top").count(), 0)

    def test_type_with_public_is_locked_and_makes_nothing(self) -> None:
        res = self.create("Bottom", "program", is_public=True)
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual((self.code_of(res), res.json()["detail"]["reason"]), ("scope_type_locked", "public"))
        self.assertEqual(self.db.query(ScopeV2).filter(ScopeV2.key == "bottom").count(), 0)

    def test_null_type_with_public_is_fine(self) -> None:
        res = self.create("Bottom", None, is_public=True, type=None)
        self.assertEqual(res.status_code, 201, res.text)
        self.assertEqual((res.json()["data"]["type"], res.json()["data"]["origin"]), (None, "Hub"))

    def test_origin_is_not_accepted_on_create(self) -> None:
        for origin in ("Hub", "Airtable"):
            with self.subTest(origin=origin):
                res = self.client.post(
                    "/v2/rbac/scopes", json={"key": "o", "name": "O", "origin": origin}, headers=self.admin
                )
                self.assertEqual(res.status_code, 422, res.text)

    def test_non_admin_cannot_create_a_typed_scope(self) -> None:
        res = self.client.post(
            "/v2/rbac/scopes", json={"key": "c", "name": "C", "type": "cluster"}, headers=self.member
        )
        self.assertEqual(res.status_code, 403, res.text)


class TestTypeIsNeverUpdated(Fixture):
    def test_type_on_update_is_a_422_for_every_value(self) -> None:
        sid = self.make("cluster")
        for value in TYPES:
            with self.subTest(type=value):
                res = self.client.patch(f"/v2/rbac/scopes/{sid}", json={"type": value}, headers=self.admin)
                self.assertEqual(res.status_code, 422, res.text)
        self.assertEqual(self.row(sid).type, "cluster")

    def test_origin_on_update_is_a_422(self) -> None:
        sid = self.make(None)
        res = self.client.patch(f"/v2/rbac/scopes/{sid}", json={"origin": "Airtable"}, headers=self.admin)
        self.assertEqual(res.status_code, 422, res.text)
        self.assertEqual(self.row(sid).origin, "Hub")

    def test_rename_keeps_type_and_origin(self) -> None:
        sid = self.make("program")
        res = self.client.patch(f"/v2/rbac/scopes/{sid}", json={"name": "Renamed"}, headers=self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()["data"]
        self.assertEqual((data["name"], data["type"], data["origin"]), ("Renamed", "program", "Hub"))


class TestOriginOnReads(Fixture):
    def test_list_and_get_carry_origin(self) -> None:
        hub = self.make("cluster")
        now = datetime.now(timezone.utc)
        synced = ScopeV2(key="synced", name="Synced", type="program", origin="Airtable", airtable_record_id="recX",
                         is_universal=False, is_public=False, is_system=False, created_at=now)
        legacy = ScopeV2(key="legacy", name="Legacy", is_universal=False, is_public=False, is_system=False, created_at=now)
        self.db.add_all([synced, legacy])
        self.db.commit()
        res = self.client.get("/v2/rbac/scopes", headers=self.member)
        self.assertEqual(res.status_code, 200, res.text)
        origins = {s["id"]: s["origin"] for s in res.json()["data"]}
        self.assertEqual((origins[hub], origins[synced.id], origins[legacy.id]), ("Hub", "Airtable", None))
        one = self.client.get(f"/v2/rbac/scopes/{synced.id}", headers=self.member).json()["data"]
        self.assertEqual(one["origin"], "Airtable")
        # `linked` stays admin-only (plan §6): not on the open reads.
        self.assertNotIn("linked", one)
        self.assertNotIn("airtable_record_id", one)


class TestLinkedIds(Fixture):
    def test_lists_linked_scopes_of_any_type(self) -> None:
        now = datetime.now(timezone.utc)
        rows = [
            ScopeV2(key=f"s{i}", name=f"S{i}", type=t, airtable_record_id=rid, is_universal=False, is_public=False,
                    is_system=False, created_at=now)
            for i, (t, rid) in enumerate([("cluster", "recC"), ("program", "recP"), (None, "recHand"), ("program", None)])
        ]
        self.db.add_all(rows)
        self.db.commit()
        res = self.client.get("/v2/rbac/scopes/linked-ids", headers=self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["data"], sorted(r.id for r in rows[:3]))

    def test_empty(self) -> None:
        res = self.client.get("/v2/rbac/scopes/linked-ids", headers=self.admin)
        self.assertEqual((res.status_code, res.json()["data"]), (200, []))

    def test_is_admin_only(self) -> None:
        self.assertEqual(self.client.get("/v2/rbac/scopes/linked-ids", headers=self.member).status_code, 403)
        self.assertIn(self.client.get("/v2/rbac/scopes/linked-ids").status_code, (401, 403))

    def test_does_not_shadow_get_scope(self) -> None:
        sid = self.make(None)
        self.assertEqual(self.client.get(f"/v2/rbac/scopes/{sid}", headers=self.member).status_code, 200)


# ---------------------------------------------------------
# Edge rules (R10)
# ---------------------------------------------------------


class TestEdgeRule(unittest.TestCase):
    def test_the_refused_set(self) -> None:
        self.assertEqual(
            REFUSED_SCOPE_EDGE_TYPES,
            {("cluster", "cluster"), ("program", "program"), ("program", "cluster")},
        )

    def test_matrix(self) -> None:
        for parent, child in itertools.product(TYPES, TYPES):
            with self.subTest(parent=parent, child=child):
                expected = (parent, child) not in {("cluster", "cluster"), ("program", "program"), ("program", "cluster")}
                self.assertIs(scope_edge_type_allowed(parent, child), expected)


class TestEdgeEndpoint(Fixture):
    def test_matrix(self) -> None:
        for parent_type, child_type in itertools.product(TYPES, TYPES):
            with self.subTest(parent=parent_type, child=child_type):
                parent, child = self.make(parent_type), self.make(child_type)
                res = self.add_edge(parent, child)
                if scope_edge_type_allowed(parent_type, child_type):
                    self.assertEqual(res.status_code, 204, res.text)
                    self.assertEqual(self.client.get(f"/v2/rbac/scopes/{child}", headers=self.admin).json()["data"]["parent_ids"], [parent])
                else:
                    self.assertEqual(res.status_code, 409, res.text)
                    detail = res.json()["detail"]
                    self.assertEqual(detail["code"], "scope_edge_type_not_allowed")
                    self.assertEqual(
                        (detail["parent_scope_id"], detail["child_scope_id"], detail["parent_type"], detail["child_type"]),
                        (parent, child, parent_type, child_type),
                    )
                    self.assertNotIn(EM_DASH, detail["message"])
                    self.assertEqual(self.db.query(ScopeEdgeV2).filter_by(child_scope_id=child).count(), 0)

    def test_messages_name_the_rule(self) -> None:
        cluster, program = self.make("cluster", "Space"), self.make("program", "Space Science")
        other_cluster, other_program = self.make("cluster", "Climate"), self.make("program", "Lone")
        cases = {
            (cluster, other_cluster): "a Cluster cannot contain another Cluster",
            (program, other_program): "a Program cannot contain another Program",
            (program, cluster): "a Program cannot contain a Cluster",
        }
        for (p, c), text in cases.items():
            with self.subTest(text=text):
                self.assertIn(text, self.add_edge(p, c).json()["detail"]["message"])

    def test_a_program_under_several_clusters(self) -> None:
        program = self.make("program")
        clusters = [self.make("cluster") for _ in range(3)]
        for c in clusters:
            self.assertEqual(self.add_edge(c, program).status_code, 204)
        data = self.client.get(f"/v2/rbac/scopes/{program}", headers=self.admin).json()["data"]
        self.assertEqual(data["parent_ids"], sorted(clusters))

    def test_plain_scopes_go_anywhere(self) -> None:
        outer, inner = self.make(None), self.make(None)
        cluster, program = self.make("cluster"), self.make("program")
        for p, c in [(outer, cluster), (cluster, inner), (outer, program), (program, inner), (outer, inner)]:
            self.assertEqual(self.add_edge(p, c).status_code, 204, (p, c))

    def test_type_rule_comes_before_the_cycle_check(self) -> None:
        a, b = self.make("cluster"), self.make("cluster")
        # An edge from before the rule (R11), inserted directly.
        self.db.add(ScopeEdgeV2(parent_scope_id=a, child_scope_id=b, source="manual", created_at=datetime.now(timezone.utc)))
        self.db.commit()
        self.assertEqual(self.code_of(self.add_edge(b, a)), "scope_edge_type_not_allowed")  # also a cycle
        self.assertEqual(self.code_of(self.add_edge(a, b)), "scope_edge_type_not_allowed")  # also a duplicate

    def test_universal_and_public_guards_still_win(self) -> None:
        cluster = self.make("cluster")
        universal = self.make_scope("all", "All", universal=True)
        self.assertEqual(self.code_of(self.add_edge(universal, cluster)), "universal_scope_edge")

    def test_an_edge_from_before_the_rule_stays_and_can_be_removed(self) -> None:
        program, cluster = self.make("program"), self.make("cluster")
        self.db.add(ScopeEdgeV2(parent_scope_id=program, child_scope_id=cluster, source="manual", created_at=datetime.now(timezone.utc)))
        self.db.commit()
        data = self.client.get(f"/v2/rbac/scopes/{cluster}", headers=self.member).json()["data"]
        self.assertEqual(data["parent_ids"], [program])
        res = self.client.delete(f"/v2/rbac/scopes/{program}/children/{cluster}", headers=self.admin)
        self.assertEqual(res.status_code, 204, res.text)
        self.assertEqual(self.db.query(ScopeEdgeV2).count(), 0)


class TestParentIdsOnCreate(Fixture):
    def test_program_under_clusters(self) -> None:
        c1, c2 = self.make("cluster"), self.make("cluster")
        res = self.create("Program With Parents", "program", parent_ids=[c1, c2])
        self.assertEqual(res.status_code, 201, res.text)
        self.assertEqual(res.json()["data"]["parent_ids"], sorted([c1, c2]))

    def test_refused_pairs_make_nothing(self) -> None:
        cluster, program = self.make("cluster"), self.make("program")
        for new_type, parent in [("cluster", cluster), ("program", program), ("cluster", program)]:
            with self.subTest(new=new_type, parent=parent):
                name = f"Refused {new_type} {parent}"
                res = self.create(name, new_type, parent_ids=[parent])
                self.assertEqual(res.status_code, 409, res.text)
                self.assertEqual(self.code_of(res), "scope_edge_type_not_allowed")
                self.assertEqual(res.json()["detail"]["child_type"], new_type)
                self.assertEqual(self.db.query(ScopeV2).filter(ScopeV2.name == name).count(), 0)

    def test_one_refused_parent_refuses_the_whole_create(self) -> None:
        plain, cluster = self.make(None), self.make("cluster")
        res = self.create("Half", "cluster", parent_ids=[plain, cluster])
        self.assertEqual(self.code_of(res), "scope_edge_type_not_allowed")
        self.assertEqual(self.db.query(ScopeV2).filter(ScopeV2.name == "Half").count(), 0)
        self.assertEqual(self.db.query(ScopeEdgeV2).filter_by(parent_scope_id=plain).count(), 0)

    def test_plain_scope_under_anything(self) -> None:
        cluster, program = self.make("cluster"), self.make("program")
        res = self.create("Plain Child", None, parent_ids=[cluster, program], type=None)
        self.assertEqual(res.status_code, 201, res.text)


class TestService(Fixture):
    """The service-level contract the sync relies on."""

    def test_create_scope_origin_and_type(self) -> None:
        data = rbac_service.create_scope(
            self.db, key="synced", name="Synced", description=None, is_universal=False, scope_type="program", origin="Airtable"
        )
        self.assertEqual((data["type"], data["origin"]), ("program", "Airtable"))

    def test_create_scope_defaults_to_hub(self) -> None:
        data = rbac_service.create_scope(self.db, key="d", name="D", description=None, is_universal=False)
        self.assertEqual((data["type"], data["origin"]), (None, "Hub"))

    def test_create_scope_refuses_unknown_values(self) -> None:
        with self.assertRaises(ValueError):
            rbac_service.create_scope(self.db, key="x", name="X", description=None, is_universal=False, scope_type="fund")
        with self.assertRaises(ValueError):
            rbac_service.create_scope(self.db, key="x", name="X", description=None, is_universal=False, origin="Elsewhere")

    def test_sync_edge_source_is_checked_too(self) -> None:
        a, b = self.make("program"), self.make("program")
        with self.assertRaises(RbacGraphError) as ctx:
            create_scope_edge(self.db, a, b, source="airtable_sync")
        self.assertEqual(ctx.exception.code, "scope_edge_type_not_allowed")


if __name__ == "__main__":
    unittest.main()
