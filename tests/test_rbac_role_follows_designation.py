"""`follows_designation` on the role API shape.

A role named by an Airtable Designation mapping (action 'role') carries that
Designation's text, so the Roles and Scopes page can lock the name field
before the admin saves. Same fixture as tests/test_rbac_api.py (TestClient
over in-memory SQLite); the mappings are seeded straight into the table.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from sqlalchemy import event

import tests.test_rbac_api as rbac_api  # sets the placeholder DB env first

from app.db_v2.models.airtable_sync import AirtableDesignationMappingV2  # noqa: E402
from app.services import rbac_service  # noqa: E402


class FollowsDesignationFixture(rbac_api.RbacApiFixture):
    def add_mapping(self, designation: str, action: str = "role", role_id: int | None = None) -> int:
        row = AirtableDesignationMappingV2(
            designation=designation, action=action, role_id=role_id, updated_at=datetime.now(timezone.utc)
        )
        self.db.add(row)
        self.db.commit()
        return row.id

    def listed(self, headers: dict | None = None) -> dict[int, dict]:
        res = self.client.get("/v2/rbac/roles", headers=headers or self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        return {r["id"]: r for r in res.json()["data"]}

    def one(self, role_id: int) -> dict:
        res = self.client.get(f"/v2/rbac/roles/{role_id}", headers=self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["data"]


class TestFollowsDesignation(FollowsDesignationFixture):
    def test_unmapped_role_is_null_in_list_and_single(self) -> None:
        fellow = self.make_role("fellow", "Fellow")
        row = self.listed()[fellow]
        self.assertIn("follows_designation", row)
        self.assertIsNone(row["follows_designation"])
        single = self.one(fellow)
        self.assertIn("follows_designation", single)
        self.assertIsNone(single["follows_designation"])

    def test_create_answer_is_null(self) -> None:
        res = self.client.post("/v2/rbac/roles", json={"key": "fellow", "name": "Fellow"}, headers=self.admin)
        self.assertEqual(res.status_code, 201, res.text)
        self.assertIn("follows_designation", res.json()["data"])
        self.assertIsNone(res.json()["data"]["follows_designation"])

    def test_mapped_role_shows_the_designation_in_list_single_and_update(self) -> None:
        fellow = self.make_role("fellow", "Fellow")
        other = self.make_role("advisor", "Advisor")
        self.add_mapping("Program Fellow", role_id=fellow)

        rows = self.listed()
        self.assertEqual(rows[fellow]["follows_designation"], "Program Fellow")
        self.assertIsNone(rows[other]["follows_designation"])
        self.assertEqual(self.one(fellow)["follows_designation"], "Program Fellow")
        self.assertIsNone(self.one(other)["follows_designation"])

        res = self.client.patch(f"/v2/rbac/roles/{fellow}", json={"description": "New text"}, headers=self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()["data"]
        self.assertEqual(data["description"], "New text")
        self.assertEqual(data["name"], "Fellow")
        self.assertEqual(data["follows_designation"], "Program Fellow")

        res = self.client.patch(f"/v2/rbac/roles/{other}", json={"description": "Other"}, headers=self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIsNone(res.json()["data"]["follows_designation"])

    def test_each_role_gets_its_own_designation(self) -> None:
        fellow = self.make_role("fellow", "Fellow")
        advisor = self.make_role("advisor", "Advisor")
        self.add_mapping("Program Fellow", role_id=fellow)
        self.add_mapping("Senior Advisor", role_id=advisor)
        rows = self.listed()
        self.assertEqual(rows[fellow]["follows_designation"], "Program Fellow")
        self.assertEqual(rows[advisor]["follows_designation"], "Senior Advisor")

    def test_dont_sync_mapping_names_no_role(self) -> None:
        fellow = self.make_role("fellow", "Fellow")
        self.add_mapping("Ghost", action="dont_sync")
        self.assertTrue(all(r["follows_designation"] is None for r in self.listed().values()))
        self.assertIsNone(self.one(fellow)["follows_designation"])

    def test_old_role_row_without_a_role_is_ignored(self) -> None:
        fellow = self.make_role("fellow", "Fellow")
        self.add_mapping("Wizard", action="role", role_id=None)
        self.assertTrue(all(r["follows_designation"] is None for r in self.listed().values()))
        self.assertIsNone(self.one(fellow)["follows_designation"])
        # And the service's own map holds no None key for it.
        self.assertEqual(rbac_service._designation_by_role(self.db), {})

    def test_null_again_after_the_mapping_is_deleted(self) -> None:
        fellow = self.make_role("fellow", "Fellow")
        mapping_id = self.add_mapping("Program Fellow", role_id=fellow)
        self.assertEqual(self.listed()[fellow]["follows_designation"], "Program Fellow")

        self.db.query(AirtableDesignationMappingV2).filter(AirtableDesignationMappingV2.id == mapping_id).delete()
        self.db.commit()
        self.assertIsNone(self.listed()[fellow]["follows_designation"])
        self.assertIsNone(self.one(fellow)["follows_designation"])
        # With the mapping gone the name is free to change again.
        res = self.client.patch(f"/v2/rbac/roles/{fellow}", json={"name": "Scholar"}, headers=self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIsNone(res.json()["data"]["follows_designation"])

    def test_rename_guard_still_fires_and_names_the_same_designation(self) -> None:
        fellow = self.make_role("fellow", "Fellow")
        self.add_mapping("Program Fellow", role_id=fellow)
        shown = self.one(fellow)["follows_designation"]

        res = self.client.patch(f"/v2/rbac/roles/{fellow}", json={"name": "Scholar"}, headers=self.admin)
        self.assertEqual(res.status_code, 409, res.text)
        detail = res.json()["detail"]
        self.assertEqual(detail["code"], "role_name_follows_designation")
        self.assertEqual(detail["designation"], shown)
        self.assertEqual(detail["designation"], "Program Fellow")
        self.assertEqual(detail["role_id"], fellow)
        # Nothing changed.
        after = self.one(fellow)
        self.assertEqual((after["name"], after["follows_designation"]), ("Fellow", "Program Fellow"))

    def test_sending_the_same_name_is_still_not_a_rename(self) -> None:
        fellow = self.make_role("fellow", "Fellow")
        self.add_mapping("Program Fellow", role_id=fellow)
        res = self.client.patch(
            f"/v2/rbac/roles/{fellow}", json={"name": "Fellow", "description": "d"}, headers=self.admin
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["data"]["follows_designation"], "Program Fellow")

    def test_a_non_admin_never_reads_the_designation(self) -> None:
        """The role reads stay open to any signed-in user, but which
        Designation a role follows is for Hub Admins only (owner,
        2026-12-12): everyone else gets null, in the list and the single read."""
        fellow = self.make_role("fellow", "Fellow")
        self.add_mapping("Program Fellow", role_id=fellow)
        listed = self.listed(self.member)
        self.assertEqual(listed[fellow]["name"], "Fellow")  # the role itself is still readable
        self.assertEqual({r["follows_designation"] for r in listed.values()}, {None})
        res = self.client.get(f"/v2/rbac/roles/{fellow}", headers=self.member)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIsNone(res.json()["data"]["follows_designation"])
        # The admin still reads it, from both.
        self.assertEqual(self.listed(self.admin)[fellow]["follows_designation"], "Program Fellow")
        res = self.client.get(f"/v2/rbac/roles/{fellow}", headers=self.admin)
        self.assertEqual(res.json()["data"]["follows_designation"], "Program Fellow")


class TestListQueryCount(FollowsDesignationFixture):
    def _count_list_queries(self) -> int:
        statements: list[str] = []

        def _on_execute(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        headers = self.admin
        self.listed(headers)  # warm-up: anything done once per user is done
        event.listen(self.engine, "before_cursor_execute", _on_execute)
        try:
            self.listed(headers)
        finally:
            event.remove(self.engine, "before_cursor_execute", _on_execute)
        return len(statements)

    def test_list_queries_do_not_grow_with_the_number_of_roles(self) -> None:
        first = self.make_role("role_0", "Role 0")
        self.add_mapping("Designation 0", role_id=first)
        few = self._count_list_queries()

        for i in range(1, 13):
            role_id = self.make_role(f"role_{i}", f"Role {i}")
            self.add_mapping(f"Designation {i}", role_id=role_id)
        many = self._count_list_queries()

        self.assertEqual(many, few)
        rows = self.listed()
        self.assertEqual(sum(1 for r in rows.values() if r["follows_designation"]), 13)

    def test_service_list_adds_exactly_one_mapping_query(self) -> None:
        for i in range(5):
            role_id = self.make_role(f"role_{i}", f"Role {i}")
            self.add_mapping(f"Designation {i}", role_id=role_id)
        self.db.rollback()

        statements: list[str] = []

        def _on_execute(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        event.listen(self.engine, "before_cursor_execute", _on_execute)
        try:
            rbac_service.list_roles(self.db)
        finally:
            event.remove(self.engine, "before_cursor_execute", _on_execute)
        mapping_queries = [s for s in statements if "airtable_designation_mappings" in s]
        self.assertEqual(len(mapping_queries), 1, statements)
        # Edges, mappings, roles.
        self.assertEqual(len(statements), 3, statements)


if __name__ == "__main__":
    unittest.main()
