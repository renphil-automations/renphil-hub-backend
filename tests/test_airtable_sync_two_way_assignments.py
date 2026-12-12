"""Airtable sync, 2-way phase 2W-7 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.3, §5.4, §5.7 "Role → Designation", §5.7.1, §5.7.2, §5.8 (D30), §9 rows
"Assignments" and "Remembered answers"; owner calls of 2026-11-23: Keep in Hub
only remembers the pair + the Hub role, D30 built here, the picker preselects
nothing): assignments, the Designation cell and the row delete.

  - `assignment_hub_changed` (the managed row on the SAME scope with another
    role) and `assignment_hub_removed` (the managed row gone): 2-way only,
    raised where `hub_differs` is logged (the log row stays), on the pair,
    holding nothing; Accept Hub first + Keep in Hub only; a moved assignment
    (another scope) is never raised, only counted; closed by a 1-way run; a
    preview logs `would_raise_…`; a held person's pair waits
  - role → Designation: one (used), several (`data.designation`, else
    `pick_needed`; another value `invalid_data`), none (no Accept Hub, the
    reason in the payload); `invalid_option` never typecast
  - Accept Hub on `assignment_conflict` (with a Hub row: the Designation;
    without: the delete) and on both new kinds: the stale checks on both
    sides, already equal, the delete's confirmation / only-match /
    Designation checks, nothing committed on a refusal, the mode gate
  - Rule 1 (the base: Airtable's CURRENT pair on a conflict, unchanged on
    the Hub-only kinds) and Rule 2 (pending / confirmed / superseded for both
    writes; the confirmed delete retires the pair quietly); `kept` on a
    2-way Keep current; the remembered branches (conflict → Keep current,
    the new kinds → spent)
  - D30: `delete` refused outside the Program Roles target, before any call

Reuses phase 6's fixture (real runner, steps and router, a fake reader). The
write side is a fake sink over the SAME rows the reader serves, so a live
write (or delete) is what the next run reads. Airtable is never called.
"""

from __future__ import annotations

import re

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import ADMIN_EMAIL, T_CLUSTERS, T_PROGRAMS, T_ROLES, T_USERS, U  # noqa: E402
from tests.test_airtable_sync_two_way_hr import R, TablesSink, http_error  # noqa: E402

from app.db_v2.models.airtable_sync import (  # noqa: E402
    AirtableDesignationMappingV2,
    AirtableSyncItemV2,
    AirtableSyncLogV2,
    AirtableSyncRecordV2,
)
from app.db_v2.models.role import RoleV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.scope import ScopeV2  # noqa: E402
from app.services import rbac_assignment_service  # noqa: E402
from app.services.airtable_sync import airtable_writer as w, notifications, two_way  # noqa: E402
from app.services.airtable_sync.airtable_writer import AirtableWriter, FieldInfo, Locator, build_write_config  # noqa: E402
from app.services.airtable_sync.program_roles_step import designations_by_role  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError, get_settings_row  # noqa: E402

CHANGED = "assignment_hub_changed"
REMOVED = "assignment_hub_removed"
CONFLICT = "assignment_conflict"
NEW_KINDS = (CHANGED, REMOVED)

C1 = "recCLUSTERSPACE01"  # cluster "Space"
P1 = "recPROGSPACESCI01"  # program "Space Science"
P2 = "recPROGOCEANLAB01"  # program "Ocean Lab"
DESIGNATIONS = ("Member", "Program Lead", "Advisor", "Senior Advisor")

ROLES_SCHEMA = {
    "Employee Record ID": FieldInfo("Employee Record ID", "multipleLookupValues"),
    "Original Program Record ID": FieldInfo("Original Program Record ID", "multipleLookupValues"),
    "Designation": FieldInfo("Designation", "singleSelect", DESIGNATIONS),
}
_PAIR = re.compile(
    r"^AND\(\{(?P<f1>[^}]+)\} = '(?P<v1>[^']*)', \{(?P<f2>[^}]+)\} = '(?P<v2>[^']*)'\)$"
)


def key(n: int, program: str = P1) -> str:
    return f"{R(n)}|{program}"


class RolesSink(TablesSink):
    """TablesSink plus the pair formula, deletes, and the Program Roles
    schema (Designation a single select)."""

    def find(self, table, formula):
        m = _PAIR.match(formula)
        if m is None:
            return super().find(table, formula)
        self.calls.append(("find", table.table_id, formula))
        if "find" in self.fail:
            raise self.fail["find"]
        hits = [
            r for r in self._rows(table)
            if r["fields"].get(m["f1"]) == m["v1"] and r["fields"].get(m["f2"]) == m["v2"]
        ]
        return [{"id": r["id"], "fields": dict(r["fields"])} for r in hits]

    def delete(self, table, row_id):
        self.calls.append(("delete", table.table_id, row_id))
        if "delete" in self.fail:
            raise self.fail["delete"]
        rows = self._rows(table)
        before = len(rows)
        rows[:] = [r for r in rows if r["id"] != row_id]
        if len(rows) == before:
            raise AssertionError(f"no row {row_id}")

    def field_schema(self, table):
        if table.table_id == T_ROLES:
            self.calls.append(("schema", table.table_id))
            return dict(ROLES_SCHEMA)
        return super().field_schema(table)


class AssignmentFixture(phase6.SyncFixture):
    """Phase 6's people with record ids the writer accepts (Ada linked and
    agreeing; Bo held by HR conflicts until answered; Cy created), Space
    Science (P1) and Ocean Lab (P2) under Space, everyone Member on P1. Roles:
    Member ("Member"), Program Lead ("Program Lead"), Advisor ("Advisor"),
    Senior Advisor ("Senior Advisor"), Observer (no Designation), Admin, User."""

    def setUp(self) -> None:
        super().setUp()
        for r in self.tables[T_USERS]["records"]:
            r["fields"]["Record ID"] = R(int(r["fields"]["Record ID"][len("recU"):]))
        self.tables[T_CLUSTERS]["records"] = [{"id": "recAPIc1", "fields": {"Name": "Space", "Record Id": C1}}]
        self.tables[T_PROGRAMS]["records"] = [
            {"id": "recAPIp1", "fields": {"Name": "Space Science", "Record ID": P1, "Cluster Record Id": C1}},
            {"id": "recAPIp2", "fields": {"Name": "Ocean Lab", "Record ID": P2, "Cluster Record Id": C1}},
        ]
        for r in self.tables[T_ROLES]["records"]:
            n = int(r["fields"]["Employee Record ID"][len("recU"):])
            r["fields"]["Employee Record ID"] = R(n)
            r["fields"]["Original Program Record ID"] = P1
        # Ada is also Advisor on Ocean Lab, so deleting her Space Science row
        # doesn't leave her with no Program Roles row (A5's person-level
        # `no_program_roles` would hold her pairs; see DeleteClickTests).
        self.tables[T_ROLES]["records"].append(
            {"id": "recAPIr1b", "fields": {"Employee Record ID": R(1), "Original Program Record ID": P2, "Designation": "Advisor"}}
        )
        now = phase6._now()
        self.advisor_role = self._role("advisor", "Advisor")
        self.observer_role = self._role("observer", "Observer")
        # One Designation per role (middleware plan MW28): Senior Advisor has
        # a role of its own.
        self.senior_advisor_role = self._role("senior_advisor", "Senior Advisor")
        for designation, role_id in (("Advisor", self.advisor_role), ("Senior Advisor", self.senior_advisor_role)):
            self.db.add(AirtableDesignationMappingV2(designation=designation, action="role", role_id=role_id, updated_at=now))
        self.db.commit()
        self.sink = RolesSink(self.tables)
        previous = two_way.SINK_FACTORY
        two_way.SINK_FACTORY = lambda _config: self.sink
        self.addCleanup(setattr, two_way, "SINK_FACTORY", previous)

    def _role(self, k: str, name: str) -> int:
        row = RoleV2(key=k, name=name, is_public=False, is_system=False, created_at=phase6._now())
        self.db.add(row)
        self.db.flush()
        return row.id

    # ── setup ────────────────────────────────────────────────────────────

    def set_mode(self, mode: str = "two_way") -> None:
        self.db.expire_all()
        get_settings_row(self.db).sync_mode = mode
        self.db.commit()

    def switch(self, on: bool = True) -> None:
        self.settings.AIRTABLE_SYNC_WRITE_PROGRAM_ROLES = on

    def sync(self, preview: bool = False):
        return self.run_sync(preview=preview)

    def ready(self, mode: str = "two_way") -> None:
        """Synced in 1-way (Bo's HR conflicts answered, a second run gives his
        pair), then the mode."""
        self.sync()
        self.answer_fields(R(2), "keep_current")
        self.sync()
        self.set_mode(mode)
        self.sink.calls.clear()

    def scope_of(self, rid: str) -> int:
        self.db.expire_all()
        return self.db.query(ScopeV2.id).filter(ScopeV2.airtable_record_id == rid).one()[0]

    def rec(self, n: int, program: str = P1) -> AirtableSyncRecordV2:
        self.db.expire_all()
        return self.db.query(AirtableSyncRecordV2).filter_by(entity="program_role", airtable_record_id=key(n, program)).one()

    def managed(self, n: int) -> RoleAssignmentV2 | None:
        rec = self.rec(n)
        return self.db.get(RoleAssignmentV2, rec.managed_assignment_id) if rec.managed_assignment_id else None

    def user_id(self, n: int) -> int:
        return self.by_rid(R(n)).id

    def set_hub_role(self, n: int, role_id: int) -> int:
        row = self.managed(n)
        rbac_assignment_service.update_assignment(self.db, row.id, role_id=role_id, scope_id=None)
        self.db.commit()
        return row.id

    def move_hub_row(self, n: int, program: str) -> None:
        row = self.managed(n)
        rbac_assignment_service.update_assignment(self.db, row.id, role_id=None, scope_id=self.scope_of(program))
        self.db.commit()

    def delete_hub_row(self, n: int) -> None:
        rbac_assignment_service.delete_assignment(self.db, self.managed(n).id)
        self.db.commit()

    def give_by_hand(self, n: int, role_id: int, program: str = P1) -> int:
        row = RoleAssignmentV2(user_id=self.user_id(n), role_id=role_id, scope_id=self.scope_of(program), source="manual", created_at=phase6._now())
        self.db.add(row)
        self.db.commit()
        return row.id

    def air(self, n: int, program: str = P1) -> dict:
        for r in self.tables[T_ROLES]["records"]:
            f = r["fields"]
            if f.get("Employee Record ID") == R(n) and f.get("Original Program Record ID") == program:
                return f
        raise KeyError((n, program))

    def air_rows(self, n: int, program: str = P1) -> list[dict]:
        return [
            r for r in self.tables[T_ROLES]["records"]
            if r["fields"].get("Employee Record ID") == R(n) and r["fields"].get("Original Program Record ID") == program
        ]

    def set_air(self, n: int, designation: str) -> None:
        self.air(n)["Designation"] = designation

    def map_designation(self, designation: str, role_id: int | None, action: str = "role") -> None:
        self.db.add(AirtableDesignationMappingV2(designation=designation, action=action, role_id=role_id, updated_at=phase6._now()))
        self.db.commit()

    # ── reading ──────────────────────────────────────────────────────────

    def pr(self, run) -> dict:
        return run.summary["steps"]["program_roles"]

    def logs(self, run=None, action: str | None = None, rid: str | None = None, entity: str | None = "program_role"):  # type: ignore[override]
        """Phase 6's `logs`, the pair's entity only (the Users step logs its
        own `hub_differs` for Bo's kept HR fields)."""
        rows = super().logs(run, action, rid)
        return [r for r in rows if entity is None or r.entity == entity]

    def air_user(self, n: int) -> dict:
        for r in self.tables[T_USERS]["records"]:
            if r["fields"].get("Record ID") == R(n):
                return r["fields"]
        raise KeyError(n)

    def entry(self, n: int, name: str) -> dict | None:
        return (self.rec(n).hub_sent or {}).get(name)

    def base_role(self, n: int) -> int:
        return self.rec(n).base["role_id"]

    def new_items(self) -> list[AirtableSyncItemV2]:
        return [i for k in NEW_KINDS for i in self.items(k)]

    def writes(self) -> list[tuple]:
        return self.sink.writes()

    def click_logs(self, item_id: int) -> list[str]:
        self.db.expire_all()
        return [
            r.action
            for r in self.db.query(AirtableSyncLogV2)
            .filter(AirtableSyncLogV2.resolution_item_id == item_id, AirtableSyncLogV2.action.like("airtable_%"))
            .order_by(AirtableSyncLogV2.id)
        ]

    # ── answering ────────────────────────────────────────────────────────

    def resolve_with(self, item_id: int, choice: str, data: dict | None = None):
        body = {"choice": choice} if data is None else {"choice": choice, "data": data}
        return self.client.post(f"/v2/airtable-sync/items/{item_id}/resolve", json=body, headers=self.auth(ADMIN_EMAIL))

    def answer_ok(self, item_id: int, choice: str = "accept_hub", data: dict | None = None) -> dict:
        res = self.resolve_with(item_id, choice, data)
        self.assertEqual(res.status_code, 200, res.text)
        self.db.expire_all()
        return res.json()["data"]

    def refused(self, item_id: int, code: str, data: dict | None = None, choice: str = "accept_hub") -> dict:
        res = self.resolve_with(item_id, choice, data)
        self.assertEqual(res.status_code, 409, res.text)
        detail = res.json()["detail"]
        self.assertEqual(detail["code"], code, detail)
        self.db.expire_all()
        return detail

    def listed_choices(self, item_id: int) -> list[str]:
        res = self.client.get("/v2/airtable-sync/items", params={"status": "all"}, headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 200, res.text)
        return next(i["choices"] for i in res.json()["data"]["items"] if i["id"] == item_id)

    def assert_nothing_committed(self, item_id: int, n: int = 1) -> None:
        self.db.expire_all()
        item = self.db.get(AirtableSyncItemV2, item_id)
        self.assertEqual((item.status, item.resolution), ("open", None))
        self.assertIsNone(self.rec(n).hub_sent)
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item_id).count(), 0)

    # ── common setups ────────────────────────────────────────────────────

    def changed_item(self, n: int = 1, role_id: int | None = None) -> AirtableSyncItemV2:
        self.ready()
        self.set_hub_role(n, role_id if role_id is not None else self.lead_role)
        self.sync()
        self.sink.calls.clear()
        return self.item(CHANGED, key(n))

    def removed_item(self, n: int = 1) -> AirtableSyncItemV2:
        self.ready()
        self.delete_hub_row(n)
        self.sync()
        self.sink.calls.clear()
        return self.item(REMOVED, key(n))


# ─────────────────────────────────────────────────────────────────────────────
# Role → Designation
# ─────────────────────────────────────────────────────────────────────────────


class DesignationLookupTests(AssignmentFixture):
    def test_the_mapping_read_backwards(self) -> None:
        self.map_designation("member ", self.member_role)  # another spelling of Member: one entry
        self.map_designation("Don't Sync Me", None, action="dont_sync")
        by_role = designations_by_role(self.db)
        self.assertEqual(by_role[self.member_role], ["Member"])
        self.assertEqual(by_role[self.lead_role], ["Program Lead"])
        self.assertEqual(by_role[self.advisor_role], ["Advisor", "Senior Advisor"])
        for role in (self.observer_role, self.admin_role, self.user_role):
            self.assertNotIn(role, by_role)

    def test_pick_designation(self) -> None:
        self.assertEqual(two_way.pick_designation(["Member"], {}), "Member")
        self.assertEqual(two_way.pick_designation(["Member"], {"designation": "MEMBER"}), "Member")
        self.assertEqual(two_way.pick_designation(["Advisor", "Senior Advisor"], {"designation": "senior advisor"}), "Senior Advisor")
        for designations, data, code in (
            (["Advisor", "Senior Advisor"], {}, "pick_needed"),
            (["Advisor", "Senior Advisor"], {"designation": "Member"}, "invalid_data"),
            (["Member"], {"designation": "Program Lead"}, "invalid_data"),
            (["Member"], {"designation": 3}, "invalid_data"),
            ([], {}, "no_designation_mapped"),
        ):
            with self.assertRaises(AirtableSyncError) as ctx:
                two_way.pick_designation(designations, data)
            self.assertEqual(ctx.exception.code, code, (designations, data))
        with self.assertRaises(AirtableSyncError) as ctx:
            two_way.pick_designation(["Advisor", "Senior Advisor"], {})
        self.assertEqual(ctx.exception.details["designations"], ["Advisor", "Senior Advisor"])


# ─────────────────────────────────────────────────────────────────────────────
# Raising
# ─────────────────────────────────────────────────────────────────────────────


class RaiseTests(AssignmentFixture):
    def test_one_way_raises_none_of_the_new_kinds(self) -> None:
        self.ready(mode="one_way")
        self.set_hub_role(1, self.lead_role)
        self.delete_hub_row(3)
        run = self.sync()
        self.assertEqual(self.new_items(), [])
        self.assertEqual(sorted(l.airtable_record_id for l in self.logs(run, "hub_differs")), [key(1), key(3)])
        self.assertEqual(self.logs(run, f"would_raise_{CHANGED}"), [])
        self.assertEqual(self.sink.calls, [])

    def test_a_role_change_on_the_same_scope_is_raised_and_holds_nothing(self) -> None:
        self.ready()
        row_id = self.set_hub_role(1, self.lead_role)
        run = self.sync()
        item = self.item(CHANGED, key(1))
        self.assertEqual((item.entity, item.hub_id, item.subject), ("program_role", self.user_id(1), "Ada · Space Science"))
        p = item.payload
        self.assertEqual((p["base"]["role_id"], p["airtable"]["role_id"], p["hub"]["role_id"]), (self.member_role, self.member_role, self.lead_role))
        self.assertEqual(p["hub"]["assignment_id"], row_id)
        self.assertEqual(p["airtable"]["designation"], "Member")
        self.assertEqual(p["designations"], ["Program Lead"])
        self.assertNotIn("reason", p)
        self.assertEqual((p["person_name"], p["program_name"]), ("Ada", "Space Science"))
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "hub_differs")], [key(1)])  # stays
        self.assertEqual(self.pr(run)["hub_assignments_changed"], 1)
        self.assertEqual(self.base_role(1), self.member_role)  # nothing agreed
        self.assertEqual(self.managed(1).role_id, self.lead_role)  # the Hub untouched
        self.assertEqual(self.sink.calls, [])

    def test_a_role_with_several_designations_lists_them(self) -> None:
        item = self.changed_item(role_id=self.advisor_role)
        self.assertEqual(item.payload["designations"], ["Advisor", "Senior Advisor"])
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])

    def test_a_role_with_no_designation_offers_keep_only_and_says_why(self) -> None:
        item = self.changed_item(role_id=self.observer_role)
        self.assertEqual((item.payload["designations"], item.payload["reason"]), ([], "no_designation_mapped"))
        self.assertEqual(self.listed_choices(item.id), ["keep_hub"])
        self.refused(item.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])

    def test_the_admin_role_has_no_designation(self) -> None:
        item = self.changed_item(role_id=self.admin_role)
        self.assertEqual(item.payload["reason"], "no_designation_mapped")
        self.assertFalse(two_way.offers_accept_hub(item))

    def test_a_removed_assignment_is_raised_and_hub_differs_stays(self) -> None:
        self.ready()
        self.delete_hub_row(1)
        run = self.sync()
        item = self.item(REMOVED, key(1))
        p = item.payload
        self.assertIsNone(p["hub"])
        self.assertEqual((p["designation"], p["airtable"]["designation"]), ("Member", "Member"))
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "hub_differs")], [key(1)])
        self.assertEqual(self.pr(run)["hub_assignments_removed"], 1)
        self.assertEqual(self.base_role(1), self.member_role)
        self.assertEqual(self.sink.calls, [])

    def test_a_removed_row_given_back_by_hand_is_not_raised(self) -> None:
        self.ready()
        self.delete_hub_row(1)
        self.give_by_hand(1, self.member_role)
        run = self.sync()
        self.assertEqual(self.new_items(), [])
        self.assertEqual(self.pr(run)["hub_removed_still_held"], 1)

    def test_a_moved_assignment_is_not_raised_only_counted(self) -> None:
        self.ready()
        self.move_hub_row(1, P2)
        run = self.sync()
        self.assertEqual(self.new_items(), [])
        self.assertEqual(self.pr(run)["hub_assignments_moved"], 1)
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "hub_differs")], [key(1)])

    def test_a_preview_logs_would_raise_and_raises_nothing(self) -> None:
        self.ready()
        self.set_hub_role(1, self.lead_role)
        self.delete_hub_row(3)
        run = self.sync(preview=True)
        self.assertEqual(self.new_items(), [])
        self.assertEqual([l.airtable_record_id for l in self.logs(run, f"would_raise_{CHANGED}")], [key(1)])
        self.assertEqual([l.airtable_record_id for l in self.logs(run, f"would_raise_{REMOVED}")], [key(3)])

    def test_the_next_one_way_run_closes_them(self) -> None:
        self.ready()
        self.set_hub_role(1, self.lead_role)
        self.delete_hub_row(3)
        self.sync()
        ids = [i.id for i in self.new_items()]
        self.assertEqual(len(ids), 2)
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(ids[0]), ["keep_hub"])  # Accept Hub only in 2-way
        self.sync()
        self.db.expire_all()
        self.assertEqual({self.db.get(AirtableSyncItemV2, i).resolution for i in ids}, {"auto_closed"})

    def test_keep_in_hub_only_is_remembered_and_a_new_role_asks_again(self) -> None:
        item = self.changed_item()
        out = self.answer_ok(item.id, "keep_hub")
        self.assertTrue(out["outcome"]["applied"])
        self.assertIsNone(self.rec(1).hub_sent)
        run = self.sync()
        self.assertEqual(self.new_items(), [])
        self.assertEqual(self.pr(run)["items_remembered"], 1)
        self.set_hub_role(1, self.advisor_role)  # the pair + the Hub role (owner)
        self.sync()
        self.assertEqual(self.item(CHANGED, key(1)).payload["hub"]["role_id"], self.advisor_role)
        self.assertEqual(self.sink.calls, [])

    def test_keep_in_hub_only_on_a_removal_is_remembered(self) -> None:
        item = self.removed_item()
        self.answer_ok(item.id, "keep_hub")
        run = self.sync()
        self.assertEqual(self.new_items(), [])
        self.assertEqual(self.pr(run)["items_remembered"], 1)
        self.assertEqual(self.sink.calls, [])

    def test_a_held_person_waits_and_the_item_is_carried(self) -> None:
        item = self.changed_item()
        # Ada now differs on First Name on both sides: a person-level item holds her.
        self.edit_user(self.user_id(1), first_name="Adele")
        self.air_user(1)["First Name"] = "Adda"
        self.set_hub_role(1, self.advisor_role)
        run = self.sync()
        self.assertEqual(self.pr(run)["user_not_synced"], 2)  # both her pairs wait
        carried = self.item(CHANGED, key(1))
        self.assertEqual(carried.id, item.id)  # carried as it was, not refreshed
        self.assertEqual(carried.payload["hub"]["role_id"], self.lead_role)

    def test_the_default_user_hub_pair_is_never_touched(self) -> None:
        self.ready()
        default = rbac_assignment_service.add_default_assignment(self.db, self.user_id(1))
        self.db.commit()
        self.set_hub_role(1, self.lead_role)
        self.sync()
        self.db.expire_all()
        row = self.db.get(RoleAssignmentV2, default.id)
        self.assertEqual((row.role_id, row.scope_id), (self.user_role, self.hub_scope))
        self.assertEqual([i.airtable_record_id for i in self.new_items()], [key(1)])
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter_by(managed_assignment_id=default.id).count(), 0)

    def test_the_run_note_counts_them_as_hub_changes(self) -> None:
        for kind in NEW_KINDS:
            self.assertIn(kind, notifications.HUB_CHANGE_KINDS)
        self.assertNotIn(CONFLICT, notifications.HUB_CHANGE_KINDS)


# ─────────────────────────────────────────────────────────────────────────────
# Accept Hub: the Designation
# ─────────────────────────────────────────────────────────────────────────────


class DesignationClickTests(AssignmentFixture):
    def test_simulated_with_the_switch_off(self) -> None:
        item = self.changed_item()
        out = self.answer_ok(item.id)
        a = out["outcome"]["airtable"]
        self.assertEqual((a["write"], a["op"], a["sent"], a["table"]), ("simulated", "designation", "Program Lead", "Program Roles"))
        self.assertEqual(self.air(1)["Designation"], "Member")  # nothing written
        self.assertEqual([c[0] for c in self.sink.calls], ["find", "schema"])
        entry = self.entry(1, "designation")
        self.assertEqual((entry["value"], entry["airtable_before"], entry["simulated"]), ("Program Lead", "Member", True))
        self.assertEqual((entry["role_id"], entry["assignment_id"], entry["item_id"], entry["by"]), (self.lead_role, item.payload["hub"]["assignment_id"], item.id, ADMIN_EMAIL))
        self.assertEqual(self.click_logs(item.id), ["airtable_write_simulated"])
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution, "accept_hub")

    def test_written_with_the_switch_on_on_the_one_row(self) -> None:
        item = self.changed_item()
        self.switch()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(self.air(1)["Designation"], "Program Lead")
        self.assertEqual(self.air(2)["Designation"], "Member")  # only the pair's row
        updates = [c for c in self.writes() if c[0] == "update"]
        self.assertEqual(updates, [("update", T_ROLES, "recAPIr1", {"Designation": "Program Lead"})])
        find = next(c for c in self.sink.calls if c[0] == "find")
        self.assertEqual(find[2], f"AND({{Employee Record ID}} = '{R(1)}', {{Original Program Record ID}} = '{P1}')")
        self.assertEqual(self.click_logs(item.id), ["airtable_written"])
        self.assertFalse(self.entry(1, "designation")["simulated"])

    def test_rule_1_the_base_stays_on_a_hub_only_item(self) -> None:
        item = self.changed_item()
        self.switch()
        self.answer_ok(item.id)
        self.assertEqual(self.base_role(1), self.member_role)
        self.assertEqual(self.managed(1).role_id, self.lead_role)

    def test_several_designations_need_a_pick(self) -> None:
        item = self.changed_item(role_id=self.advisor_role)
        self.switch()
        detail = self.refused(item.id, "pick_needed")
        self.assertEqual(detail["designations"], ["Advisor", "Senior Advisor"])
        self.assertEqual(self.sink.calls, [])  # nothing asked of Airtable
        self.assert_nothing_committed(item.id)
        self.refused(item.id, "invalid_data", {"designation": "Member"})
        self.assertEqual(self.sink.calls, [])
        out = self.answer_ok(item.id, data={"designation": "Senior Advisor"})
        self.assertEqual(out["outcome"]["airtable"]["sent"], "Senior Advisor")
        self.assertEqual(self.air(1)["Designation"], "Senior Advisor")

    def test_one_designation_needs_no_pick_and_refuses_another(self) -> None:
        item = self.changed_item()
        self.refused(item.id, "invalid_data", {"designation": "Advisor"})
        self.assert_nothing_committed(item.id)
        self.answer_ok(item.id, data={"designation": "program lead"})
        self.assertEqual(self.entry(1, "designation")["value"], "Program Lead")

    def test_a_designation_not_among_the_field_choices_is_invalid_option(self) -> None:
        self.map_designation("Observer Plus", self.observer_role)  # mapped, not a choice
        item = self.changed_item(role_id=self.observer_role)
        self.switch()
        self.refused(item.id, "invalid_option")
        self.assertEqual(self.writes(), [])
        self.assert_nothing_committed(item.id)

    def test_the_mapping_removed_since_the_run(self) -> None:
        item = self.changed_item()
        self.db.query(AirtableDesignationMappingV2).filter_by(designation="Program Lead").delete()
        self.db.commit()
        self.refused(item.id, "no_designation_mapped")
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_a_hub_change_since_the_run_is_stale(self) -> None:
        item = self.changed_item()
        self.set_hub_role(1, self.advisor_role)
        detail = self.refused(item.id, "item_stale")
        self.assertEqual(detail["side"], "hub")
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_the_hub_row_deleted_or_the_person_deleted_since_is_stale(self) -> None:
        self.ready()
        self.set_hub_role(1, self.lead_role)
        self.set_hub_role(3, self.lead_role)
        self.sync()
        self.sink.calls.clear()
        ada, cy = self.item(CHANGED, key(1)), self.item(CHANGED, key(3))
        self.delete_hub_row(1)
        self.assertEqual(self.refused(ada.id, "item_stale")["side"], "hub")
        self.edit_user(self.user_id(3), is_deleted=True)
        self.assertEqual(self.refused(cy.id, "item_stale")["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_an_airtable_change_since_the_run_is_stale(self) -> None:
        item = self.changed_item()
        self.switch()
        self.set_air(1, "Advisor")
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["shown"], detail["now"]), ("airtable", "Member", "Advisor"))
        self.assertEqual(self.writes(), [])
        self.assert_nothing_committed(item.id)

    def test_already_the_hubs_designation_is_not_written(self) -> None:
        item = self.changed_item()
        self.switch()
        self.set_air(1, "Program Lead")
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "already_equal")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.click_logs(item.id), ["airtable_already_equal"])
        self.assertIsNone(self.entry(1, "designation"))
        run = self.sync()  # both sides changed the same way: agreed
        self.assertEqual(self.base_role(1), self.lead_role)
        self.assertEqual(self.new_items(), [])
        self.assertNotIn("airtable_writes_pending", self.pr(run))

    def test_zero_and_two_matching_rows(self) -> None:
        item = self.changed_item()
        self.switch()
        rows = self.tables[T_ROLES]["records"]
        mine = self.air_rows(1)[0]
        rows.remove(mine)
        self.refused(item.id, "airtable_record_not_found")
        rows.append(mine)
        rows.append({"id": "recAPIdup", "fields": dict(mine["fields"])})
        detail = self.refused(item.id, "airtable_record_ambiguous")
        self.assertEqual(detail["row_ids"], ["recAPIr1", "recAPIdup"])
        self.assertEqual(self.writes(), [])
        self.assert_nothing_committed(item.id)

    def test_a_failed_write_commits_nothing(self) -> None:
        item = self.changed_item()
        self.switch()
        self.sink.fail["update"] = http_error(422, "INVALID_VALUE_FOR_COLUMN")
        self.refused(item.id, "airtable_write_failed")
        self.assert_nothing_committed(item.id)

    def test_the_write_happens_before_the_commit(self) -> None:
        # The fixture's sessions share one connection (StaticPool) and see
        # each other's uncommitted rows, so the ORDER is recorded (2W-3's way).
        item = self.changed_item()
        self.switch()
        events: list[str] = []
        self.sink.on_update = lambda: events.append("airtable_write")
        listener = lambda _conn: events.append("db_commit")  # noqa: E731
        phase6.event.listen(self.engine, "commit", listener)
        self.addCleanup(phase6.event.remove, self.engine, "commit", listener)
        self.answer_ok(item.id)
        self.assertEqual(events[0], "airtable_write")
        self.assertIn("db_commit", events[1:])

    def test_one_way_never_offers_or_accepts_it(self) -> None:
        item = self.changed_item()
        self.set_mode("one_way")
        self.refused(item.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)


# ─────────────────────────────────────────────────────────────────────────────
# Accept Hub: the delete
# ─────────────────────────────────────────────────────────────────────────────


class DeleteClickTests(AssignmentFixture):
    def test_confirmation_needed_before_any_call(self) -> None:
        item = self.removed_item()
        self.switch()
        detail = self.refused(item.id, "confirm_needed")
        self.assertEqual(detail["op"], "delete")
        self.refused(item.id, "confirm_needed", {"confirm_delete": False})
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_simulated_with_the_switch_off(self) -> None:
        item = self.removed_item()
        out = self.answer_ok(item.id, data={"confirm_delete": True})
        a = out["outcome"]["airtable"]
        self.assertEqual((a["write"], a["op"], a["deleted"]), ("simulated", "delete", True))
        self.assertEqual(len(self.air_rows(1)), 1)  # still there
        entry = self.entry(1, "delete")
        self.assertEqual((entry["designation"], entry["simulated"], entry["row_id"]), ("Member", True, "recAPIr1"))
        self.assertEqual(entry["airtable_before"]["Designation"], "Member")
        self.assertEqual(self.click_logs(item.id), ["airtable_write_simulated"])

    def test_written_deletes_the_one_row_and_logs_its_fields(self) -> None:
        item = self.removed_item()
        self.switch()
        self.answer_ok(item.id, data={"confirm_delete": True})
        self.assertEqual(self.air_rows(1), [])
        self.assertEqual(len(self.air_rows(2)), 1)
        self.assertEqual([c[:3] for c in self.writes()], [("delete", T_ROLES, "recAPIr1")])
        self.db.expire_all()
        written = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id, action="airtable_written").one()
        self.assertIn("Designation", written.old_value)
        self.assertEqual(written.field, "row")
        self.assertEqual(self.base_role(1), self.member_role)  # Rule 1: the base stays

    def test_the_next_run_confirms_it_and_retires_the_pair_quietly(self) -> None:
        item = self.removed_item()
        self.switch()
        self.answer_ok(item.id, data={"confirm_delete": True})
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_confirmed", key(1))], ["row"])
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "pair_retired")], [key(1)])
        rec = self.rec(1)
        self.assertEqual((rec.base, rec.managed_assignment_id, rec.hub_sent), (None, None, None))
        self.assertEqual(self.items(rid=key(1)), [])
        self.assertEqual(self.db.query(RoleAssignmentV2).filter_by(user_id=self.user_id(1), scope_id=self.scope_of(P1)).count(), 0)

    def test_deleting_a_persons_last_row_waits_for_no_program_roles(self) -> None:
        # Cy's only Program Roles row: once it's gone, A5 raises the
        # person-level `no_program_roles`, which holds Cy's pairs; the
        # delete is confirmed once Cy is no longer held (Assign default; a
        # remembered Skip keeps holding).
        item = self.removed_item(n=3)
        self.switch()
        self.answer_ok(item.id, data={"confirm_delete": True})
        run = self.sync()
        self.assertEqual(len(self.items("no_program_roles", rid=R(3))), 1)
        self.assertNotIn("airtable_writes_confirmed", self.pr(run))
        self.assertIsNotNone(self.entry(3, "delete"))
        self.answer_ok(self.items("no_program_roles", rid=R(3))[0].id, "assign_default")
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertIsNone(self.rec(3).hub_sent)
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "pair_retired")], [key(3)])

    def test_pending_while_the_row_is_still_there(self) -> None:
        item = self.removed_item()
        self.answer_ok(item.id, data={"confirm_delete": True})  # simulated
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
            self.assertEqual(self.new_items(), [])
            self.assertEqual(self.logs(run, "hub_differs", key(1)), [])
            self.assertEqual([l.field for l in self.logs(run, "airtable_write_pending", key(1))], ["row"])
        # Never retired, never given back (Rule 1): the row is still in Airtable.
        self.assertEqual(self.base_role(1), self.member_role)
        self.assertIsNone(self.managed(1))
        self.assertEqual(self.db.query(RoleAssignmentV2).filter_by(user_id=self.user_id(1), scope_id=self.scope_of(P1)).count(), 0)
        self.assertEqual(self.writes(), [])

    def test_superseded_when_the_hub_row_comes_back(self) -> None:
        item = self.removed_item()
        self.answer_ok(item.id, data={"confirm_delete": True})
        self.give_by_hand(1, self.member_role)
        run = self.sync()
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_superseded", key(1))], ["row"])
        self.assertIsNone(self.entry(1, "delete"))
        self.assertEqual(self.new_items(), [])  # given back by hand: nothing to send
        self.assertEqual(self.pr(run)["hub_removed_still_held"], 1)

    def test_the_hub_row_back_since_the_run_is_stale(self) -> None:
        item = self.removed_item()
        self.give_by_hand(1, self.member_role)
        detail = self.refused(item.id, "item_stale", {"confirm_delete": True})
        self.assertEqual(detail["side"], "hub")
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_an_airtable_designation_change_since_the_run_is_stale(self) -> None:
        item = self.removed_item()
        self.switch()
        self.set_air(1, "Advisor")
        self.assertEqual(self.refused(item.id, "item_stale", {"confirm_delete": True})["side"], "airtable")
        self.assertEqual(self.writes(), [])
        self.assert_nothing_committed(item.id)

    def test_only_the_one_match_is_deleted(self) -> None:
        item = self.removed_item()
        self.switch()
        mine = self.air_rows(1)[0]
        self.tables[T_ROLES]["records"].append({"id": "recAPIdup", "fields": dict(mine["fields"])})
        self.refused(item.id, "airtable_record_ambiguous", {"confirm_delete": True})
        self.assertEqual(self.writes(), [])
        self.assertEqual(len(self.air_rows(1)), 2)
        self.assert_nothing_committed(item.id)

    def test_a_row_already_gone_is_already_equal(self) -> None:
        item = self.removed_item()
        self.switch()
        self.tables[T_ROLES]["records"].remove(self.air_rows(1)[0])
        out = self.answer_ok(item.id, data={"confirm_delete": True})
        self.assertEqual(out["outcome"]["airtable"]["write"], "already_equal")
        self.assertEqual(self.writes(), [])
        self.assertIsNone(self.entry(1, "delete"))
        run = self.sync()
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "pair_retired")], [key(1)])

    def test_a_failed_delete_commits_nothing(self) -> None:
        item = self.removed_item()
        self.switch()
        self.sink.fail["delete"] = http_error(403, "INVALID_PERMISSIONS")
        self.refused(item.id, "airtable_token_refused", {"confirm_delete": True})
        self.assert_nothing_committed(item.id)
        self.assertEqual(len(self.air_rows(1)), 1)


# ─────────────────────────────────────────────────────────────────────────────
# Rule 2 for the Designation
# ─────────────────────────────────────────────────────────────────────────────


class DesignationSentTests(AssignmentFixture):
    def test_pending_then_confirmed_and_agreed(self) -> None:
        item = self.changed_item()
        self.answer_ok(item.id)  # simulated: Airtable doesn't show it
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertEqual(self.new_items(), [])
        self.assertEqual(self.logs(run, "hub_differs", key(1)), [])
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_pending", key(1))], ["designation"])
        self.assertIsNotNone(self.entry(1, "designation"))
        self.set_air(1, "Program Lead")  # the write arrives
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_confirmed", key(1))], ["designation"])
        self.assertIsNone(self.entry(1, "designation"))
        self.assertEqual(self.base_role(1), self.lead_role)  # "both changed the same way"
        self.assertEqual(self.new_items() + self.items(CONFLICT), [])

    def test_a_written_click_is_confirmed_by_the_next_run(self) -> None:
        item = self.changed_item()
        self.switch()
        self.answer_ok(item.id)
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertEqual(self.base_role(1), self.lead_role)

    def test_superseded_by_a_further_hub_change(self) -> None:
        item = self.changed_item()
        self.answer_ok(item.id)
        self.set_hub_role(1, self.advisor_role)
        run = self.sync()
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_superseded", key(1))], ["designation"])
        self.assertIsNone(self.entry(1, "designation"))
        self.assertEqual(self.item(CHANGED, key(1)).payload["hub"]["role_id"], self.advisor_role)

    def test_a_third_airtable_value_is_a_conflict(self) -> None:
        item = self.changed_item()
        self.answer_ok(item.id)
        self.set_air(1, "Advisor")
        self.sync()
        conflict = self.item(CONFLICT, key(1))
        self.assertEqual(conflict.payload["airtable"]["role_id"], self.advisor_role)
        self.assertEqual(self.new_items(), [])

    def test_a_remembered_accept_hub_on_a_hub_only_kind_is_spent(self) -> None:
        item = self.changed_item()
        self.answer_ok(item.id)
        # The entry is gone (as after a supersede that came back): the same
        # condition asks again; a run never writes.
        rec = self.rec(1)
        rec.hub_sent = None
        self.db.commit()
        self.switch()
        run = self.sync()
        again = self.item(CHANGED, key(1))
        self.assertNotEqual(again.id, item.id)
        self.assertEqual(self.pr(run)["items_spent"], 1)
        self.assertEqual([l.old_value for l in self.logs(run, "accept_hub_spent", key(1))], [str(item.id)])
        self.assertEqual(self.writes(), [])

    def test_a_remembered_accept_hub_on_a_removal_is_spent(self) -> None:
        item = self.removed_item()
        self.answer_ok(item.id, data={"confirm_delete": True})
        rec = self.rec(1)
        rec.hub_sent = None
        self.db.commit()
        self.switch()
        run = self.sync()
        self.assertNotEqual(self.item(REMOVED, key(1)).id, item.id)
        self.assertEqual(self.pr(run)["items_spent"], 1)
        self.assertEqual(self.writes(), [])


# ─────────────────────────────────────────────────────────────────────────────
# assignment_conflict
# ─────────────────────────────────────────────────────────────────────────────


class ConflictTests(AssignmentFixture):
    def conflict(self, *, hub_row: bool = True, role_id: int | None = None, mode: str = "two_way") -> AirtableSyncItemV2:
        """Airtable: Ada → Advisor. Hub: Ada → Program Lead (or her row gone)."""
        self.ready(mode=mode)
        if hub_row:
            self.set_hub_role(1, role_id if role_id is not None else self.lead_role)
        else:
            self.delete_hub_row(1)
        self.set_air(1, "Advisor")
        self.sync()
        self.sink.calls.clear()
        return self.item(CONFLICT, key(1))

    def test_accept_hub_is_offered_last_in_two_way_only(self) -> None:
        item = self.conflict(mode="one_way")
        self.assertEqual(item.payload["designations"], ["Program Lead"])
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current"])
        self.refused(item.id, "invalid_choice")
        self.set_mode("two_way")
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current", "accept_hub"])
        self.assertEqual(self.new_items(), [])

    def test_accept_hub_writes_the_hub_designation_and_the_base_moves_as_keep_current(self) -> None:
        item = self.conflict()
        self.switch()
        out = self.answer_ok(item.id)
        self.assertTrue(out["outcome"]["applied"])
        self.assertEqual(out["outcome"]["airtable"]["sent"], "Program Lead")
        self.assertEqual(self.air(1)["Designation"], "Program Lead")
        # Rule 1: Airtable's CURRENT pair (Advisor), the Hub untouched.
        self.assertEqual(self.base_role(1), self.advisor_role)
        self.assertEqual(self.managed(1).role_id, self.lead_role)
        self.assertEqual(self.entry(1, "designation")["airtable_before"], "Advisor")
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertEqual(self.base_role(1), self.lead_role)
        self.assertEqual(self.new_items() + self.items(CONFLICT), [])

    def test_a_simulated_accept_hub_is_pending_and_raises_no_hub_change(self) -> None:
        item = self.conflict()
        self.answer_ok(item.id)
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertEqual(self.new_items() + self.items(CONFLICT), [])

    def test_the_stale_check_reads_airtables_current_value(self) -> None:
        item = self.conflict()
        self.switch()
        self.set_air(1, "Member")
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "airtable")
        self.assert_nothing_committed(item.id)

    def test_a_hub_row_on_another_scope_has_no_accept_hub(self) -> None:
        self.ready()
        self.move_hub_row(1, P2)
        self.set_air(1, "Advisor")
        self.sync()
        item = self.item(CONFLICT, key(1))
        self.assertNotIn("designations", item.payload)
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current"])

    def test_a_hub_role_with_no_designation_has_no_accept_hub(self) -> None:
        item = self.conflict(role_id=self.observer_role)
        self.assertEqual(item.payload["reason"], "no_designation_mapped")
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current"])

    def test_without_a_hub_row_accept_hub_deletes_after_confirmation(self) -> None:
        item = self.conflict(hub_row=False)
        self.assertIsNone(item.payload["hub"])
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current", "accept_hub"])
        self.switch()
        self.refused(item.id, "confirm_needed")
        self.assertEqual(self.sink.calls, [])
        out = self.answer_ok(item.id, data={"confirm_delete": True})
        self.assertTrue(out["outcome"]["airtable"]["deleted"])
        self.assertEqual(self.air_rows(1), [])
        self.assertEqual(self.base_role(1), self.advisor_role)  # Rule 1
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "pair_retired")], [key(1)])
        self.assertEqual(self.items(rid=key(1)), [])

    def test_without_a_hub_row_the_delete_checks_the_shown_designation(self) -> None:
        item = self.conflict(hub_row=False)
        self.switch()
        self.set_air(1, "Senior Advisor")
        self.assertEqual(self.refused(item.id, "item_stale", {"confirm_delete": True})["side"], "airtable")
        self.assertEqual(len(self.air_rows(1)), 1)

    def test_keep_current_in_two_way_is_remembered_until_the_hub_changes(self) -> None:
        item = self.conflict()
        self.answer_ok(item.id, "keep_current")
        entry = self.entry(1, "designation")
        self.assertTrue(entry["kept"])
        self.assertEqual(entry["value"], {"role_id": self.lead_role, "scope_id": self.scope_of(P1)})
        run = self.sync()
        self.assertEqual(self.new_items(), [])
        self.assertEqual(self.pr(run)["assignments_kept"], 1)
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "hub_differs")], [key(1)])
        self.set_hub_role(1, self.member_role)  # the Hub changes again: asked
        run = self.sync()
        self.assertEqual([l.field for l in self.logs(run, "hub_kept_superseded", key(1))], ["designation"])
        self.assertEqual(self.item(CHANGED, key(1)).payload["hub"]["role_id"], self.member_role)
        self.assertEqual(self.sink.calls, [])

    def test_keep_current_without_a_hub_row_is_remembered(self) -> None:
        item = self.conflict(hub_row=False)
        self.answer_ok(item.id, "keep_current")
        self.assertTrue(self.entry(1, "delete")["kept"])
        run = self.sync()
        self.assertEqual(self.new_items(), [])
        self.assertEqual(self.pr(run)["assignments_kept"], 1)

    def test_keep_current_in_one_way_records_nothing(self) -> None:
        item = self.conflict(mode="one_way")
        self.answer_ok(item.id, "keep_current")
        self.assertIsNone(self.rec(1).hub_sent)

    def test_a_remembered_accept_hub_is_read_as_keep_current(self) -> None:
        item = self.conflict()
        self.answer_ok(item.id)  # simulated; the base moves to Advisor
        # The same conflict met again (the base put back by hand): the run
        # applies Keep current's Hub side and never calls Airtable.
        rec = self.rec(1)
        rec.base = {**rec.base, "role_id": self.member_role, "designation": "Member"}
        self.db.commit()
        self.switch()
        run = self.sync()
        self.assertEqual(self.items(CONFLICT), [])
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "accept_hub_not_repeated")], [key(1)])
        self.assertEqual(self.base_role(1), self.advisor_role)
        self.assertEqual(self.managed(1).role_id, self.lead_role)
        self.assertEqual(self.writes(), [])


# ─────────────────────────────────────────────────────────────────────────────
# Runs never write; D30
# ─────────────────────────────────────────────────────────────────────────────


class RunsAndWriterTests(AssignmentFixture):
    def test_runs_make_no_sink_call_whatever_is_remembered(self) -> None:
        self.ready()
        self.switch()
        self.set_hub_role(1, self.lead_role)
        self.delete_hub_row(3)
        self.sync()
        self.answer_ok(self.item(CHANGED, key(1)).id)
        self.answer_ok(self.item(REMOVED, key(3)).id, data={"confirm_delete": True})
        self.sink.calls.clear()
        for preview in (False, True, False):
            self.sync(preview=preview)
        self.set_mode("one_way")
        self.sync()
        self.assertEqual(self.sink.calls, [])

    def test_d30_delete_is_refused_outside_program_roles_before_any_call(self) -> None:
        settings = phase6.SimpleNamespace(**phase6.SETTINGS)
        config = build_write_config(settings)
        writer = AirtableWriter(config, self.sink)
        for target, locator in (
            (config.users, Locator.record_id(R(1))),
            (config.clusters, Locator.record_id(C1)),
            (config.programs, Locator.record_id(P1)),
        ):
            with self.assertRaises(AirtableSyncError) as ctx:
                writer.delete(target, locator)
            self.assertEqual(ctx.exception.code, w.DELETE_NOT_ALLOWED)
            with self.assertRaises(AirtableSyncError) as ctx:
                writer.delete_located(target, w.LocatedRow("recAPIu1", {}))
            self.assertEqual(ctx.exception.code, w.DELETE_NOT_ALLOWED)
        self.assertEqual(self.sink.calls, [])
        # Program Roles is the one target a row is deleted in.
        result = writer.delete(config.program_roles, Locator.pair(R(1), P1))
        self.assertEqual((result.status, result.row_id), ("simulated", "recAPIr1"))


if __name__ == "__main__":
    phase6.unittest.main()
