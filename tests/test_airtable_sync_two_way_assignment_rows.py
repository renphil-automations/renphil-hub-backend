"""Airtable sync, 2-way phase 2W-8 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.3, §5.4, §5.7.1 (moved), §5.7.3, §5.7.4, §5.7.5, §5.8 "The bridge", §5.19,
§9 rows "Program Roles bridge", "Assignments", "Remembered answers", "Copy
rows", "`hub:` records"; D13, D18, D29; owner calls of 2026-11-24): Program
Roles ROWS sent by a click.

  - the writer: the three real fields (employee, program, Designation); the
    duplicate check by pair
  - 2W-7's fix: a sent Designation is not pending once the two sides agree;
    the Hub-only kinds remember Airtable's role, not its Designation text
  - `assignment_hub_added`: every rule of the scan, one item per pair, its
    two answers, the create, linked at the click by the id it returns
  - Accept Hub on `assignment_removed` ("put it back") and the moved
    assignment (`assignment_hub_moved`: a create, then a delete), later
    classes
  - what a create leaves when it is NOT linked: the `simulated` and
    `unknown` markers (sent_markers.py), the Record ID safety rule, and a
    create whose answer never came (written after the rollback, never sent
    again by itself)

Reuses 2W-7's fixture: the real sink over an in-memory middleware serving the
SAME rows the fake reader serves. Airtable is never called.

Since the middleware (phase C-2): no bridge fields, no copy to wait for, no
"pending by copy row id" and no adoption on a later run.
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import T_PROGRAMS, T_ROLES, T_USERS  # noqa: E402
from tests.test_airtable_sync_two_way_assignments import (  # noqa: E402
    C1,
    CHANGED,
    CONFLICT,
    P1,
    P2,
    DESIGNATION,
    REMOVED,
    REMOVED_OPTIONS,
    ROLES,
    AssignmentFixture,
    key,
    rowid,
)
from tests.test_airtable_sync_two_way_hr import R  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableDesignationMappingV2, AirtableSyncItemV2, AirtableSyncLogV2, AirtableSyncRecordV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.scope import ScopeV2  # noqa: E402
from app.services import rbac_assignment_service  # noqa: E402
import requests  # noqa: E402

from app.services.airtable_sync import airtable_writer as w, middleware_sink, sent_markers, two_way  # noqa: E402
from app.services.airtable_sync.airtable_writer import AirtableWriter  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError  # noqa: E402

ADDED = "assignment_hub_added"
EMPLOYEE = w.field_name(ROLES, "employee_record_id")  # the middleware's field names
PROGRAM = w.field_name(ROLES, "program_record_id")
PAIR_FIELDS = ("Employee Record ID", "Original Program Record ID")  # the fixture tables' (direct) names
PALIAS = "recPROGALIAS00001"
P3 = "recPROGTHIRDPRG01"
OTHER_ID = "recSOMEOTHERID001"

REMOVED_BRIDGE = "C-2 removed: the bridge fields (the three real fields are written directly)"
REMOVED_ADOPT = (
    "C-2 removed: pending by copy row id and adoption by row id on a later run "
    "(a created row is linked at the click, by the id the create returns)"
)
# The rule these pinned is NOT gone: only its matching by the copy row id is.
REMOVED_ADOPT_BY_ROW_ID = (
    "C-2 removed: adoption by the copy row id. The rule stays, by the pair: the row of a create whose outcome is unknown "
    "(or that could not be linked) is adopted for the assignment it was sent for, and nothing is ever inserted"
)
REMOVED_MOVE_UPDATE = (
    "C-2 removed: MOVE_BY_UPDATE and the in-transit move (a move is a create and then a delete: "
    "the middleware can't change a row's program)"
)
REMOVED_ROW_NOT_SEEN = "C-2 removed: row_not_seen (no row id is remembered for a sent row)"
REMOVED_SETTINGS = "C-2 removed: the bridge and move settings"
REMOVED_COPY = "C-2 removed: writing to a synced copy that can lag behind the real table"


def cells(n: int, program: str, designation: str) -> dict:
    """What a create POSTs for a pair."""
    return {EMPLOYEE: [R(n)], PROGRAM: [program], DESIGNATION: designation}


class RowsFixture(AssignmentFixture):
    def row(self, row_id: str) -> dict:
        ids = (row_id, rowid(row_id))
        return next(r for r in self.tables[T_ROLES]["records"] if r["id"] in ids)["fields"]

    def drop_row(self, row_id: str) -> None:
        ids = (row_id, rowid(row_id))
        rows = self.tables[T_ROLES]["records"]
        rows[:] = [r for r in rows if r["id"] not in ids]

    def add_row(self, n: int, employee: str, program: str, designation: str) -> str:
        """A row made in Airtable (phase 6's `role_row`, with a valid id)."""
        row = phase6.role_row(n, employee, program, designation)
        row["id"] = rowid(row["id"])
        self.tables[T_ROLES]["records"].append(row)
        return row["id"]

    def creates(self) -> list[tuple]:
        return [c for c in self.sink.calls if c[0] == "POST"]

    def marker(self, assignment_id: int) -> dict | None:
        rec = self.hub_rec(assignment_id)
        return sent_markers.marker_of(rec.hub_sent) if rec is not None else None

    def log_rows(self, item_id: int, action: str) -> list[AirtableSyncLogV2]:
        self.db.expire_all()
        return self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item_id, action=action).all()

    def resolution_data(self, item_id: int) -> dict:
        self.db.expire_all()
        return self.db.get(AirtableSyncItemV2, item_id).resolution_data

    def hub_rec(self, assignment_id: int) -> AirtableSyncRecordV2 | None:
        self.db.expire_all()
        return (
            self.db.query(AirtableSyncRecordV2)
            .filter_by(entity="assignment_hub", airtable_record_id=f"hub:{assignment_id}")
            .one_or_none()
        )

    def assignment(self, assignment_id: int) -> RoleAssignmentV2 | None:
        self.db.expire_all()
        return self.db.get(RoleAssignmentV2, assignment_id)

    def pair_rec(self, n: int, program: str) -> AirtableSyncRecordV2 | None:
        self.db.expire_all()
        return self.db.query(AirtableSyncRecordV2).filter_by(entity="program_role", airtable_record_id=key(n, program)).one_or_none()

    def roles_of(self, n: int, program: str) -> list[tuple[int, str]]:
        self.db.expire_all()
        return [
            (a.role_id, a.source)
            for a in self.db.query(RoleAssignmentV2)
            .filter_by(user_id=self.user_id(n), scope_id=self.scope_of(program))
            .order_by(RoleAssignmentV2.id)
        ]

    def open_kinds(self, n: int, program: str) -> list[str]:
        return sorted(i.kind for i in self.items(rid=key(n, program)))

    def added(self, n: int = 3, role_id: int | None = None, program: str = P2) -> tuple[AirtableSyncItemV2, int]:
        """Cy given Program Lead on Ocean Lab by hand, and the item."""
        self.ready()
        aid = self.give_by_hand(n, role_id if role_id is not None else self.lead_role, program)
        self.sync()
        self.sink.calls.clear()
        return self.item(ADDED, key(n, program)), aid

    def sent(self, *, live: bool = True, **kw) -> tuple[int, str | None]:
        item, aid = self.added(**kw)
        self.switch(live)
        out = self.answer_ok(item.id)
        return aid, out["outcome"]["airtable"]["row_id"]


# ─────────────────────────────────────────────────────────────────────────────
# The writer
# ─────────────────────────────────────────────────────────────────────────────


class WriterTests(RowsFixture):
    def writer(self, live: bool = True) -> AirtableWriter:
        self.switch(live)
        return two_way.make_writer(self.settings)

    def code(self, fn) -> str:
        with self.assertRaises(AirtableSyncError) as ctx:
            fn()
        return ctx.exception.code

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_a_create_writes_the_two_bridges_and_the_designation_never_the_pair_key(self) -> None:
        pass  # survives as test_a_create_posts_the_three_real_fields

    def test_a_create_posts_the_three_real_fields(self) -> None:
        result = self.writer().create_program_role(R(1), "recPROGNEWPROGR01", "Member")
        self.assertEqual(result.status, "written")
        self.assertEqual(self.sink.writes(), [("POST", ROLES, [cells(1, "recPROGNEWPROGR01", "Member")])])
        self.assertEqual(result.row_id, self.tables[T_ROLES]["records"][-1]["id"])
        # What the next run reads: the pair, by the table's own fields.
        self.assertEqual(self.air(1, "recPROGNEWPROGR01")["Designation"], "Member")

    def test_simulated_with_the_switch_off(self) -> None:
        result = self.writer(live=False).create_program_role(R(1), "recPROGNEWPROGR01", "Member")
        self.assertEqual((result.status, result.row_id, self.sink.writes()), ("simulated", None, []))

    def test_a_row_with_the_pair_key_refuses_it(self) -> None:
        self.assertEqual(self.code(lambda: self.writer().create_program_role(R(1), P1, "Member")), w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(self.sink.writes(), [])

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_a_row_whose_bridges_hold_the_pair_refuses_it(self) -> None:
        pass  # survives as test_a_second_create_of_the_pair_is_refused

    def test_a_second_create_of_the_pair_is_refused(self) -> None:
        writer = self.writer()
        writer.create_program_role(R(1), P3, "Member")
        self.sink.calls.clear()
        self.assertEqual(self.code(lambda: writer.create_program_role(R(1), P3, "Member")), w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(self.sink.writes(), [])

    def test_the_pair_is_found_whether_ids_come_as_text_or_as_lists(self) -> None:
        writer = self.writer()
        for as_lists in (True, False):
            with self.subTest(ids_as_lists=as_lists):
                self.sink.ids_as_lists = as_lists
                self.assertEqual(writer.locate_pair(R(1), P1).row_id, self.row_id(1))
                self.assertEqual(writer.find_pair(R(1), P3), [])
                self.assertEqual(self.code(lambda: writer.create_program_role(R(1), P1, "Member")), w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(self.sink.writes(), [])

    def test_ids_are_checked_before_any_call(self) -> None:
        # (Rewritten for C-2: was "ids and bridge types are checked".)
        self.assertEqual(self.code(lambda: self.writer().create_program_role("nope", P3, "Member")), w.INVALID_VALUE)
        self.assertEqual(self.code(lambda: self.writer().create_program_role(R(1), "nope", "Member")), w.INVALID_VALUE)
        self.assertEqual(self.code(lambda: self.writer().create_program_role(R(1), P3, " ")), w.INVALID_VALUE)
        self.assertEqual(self.sink.calls, [])

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_ids_and_bridge_types_are_checked(self) -> None:
        pass  # survives as test_ids_are_checked_before_any_call

    @phase6.unittest.skip(REMOVED_OPTIONS)
    def test_a_designation_not_among_the_choices_is_invalid_option(self) -> None:
        pass  # gone (the middleware answers 422: invalid_value, see AddedClickTests)

    @phase6.unittest.skip(REMOVED_SETTINGS)
    def test_settings(self) -> None:
        pass  # gone

    @phase6.unittest.skip(REMOVED_SETTINGS)
    def test_the_config_defaults(self) -> None:
        pass  # gone


# ─────────────────────────────────────────────────────────────────────────────
# 2W-7's two points
# ─────────────────────────────────────────────────────────────────────────────


class AgreedDesignationTests(RowsFixture):
    # `test_a_sent_designation_is_not_pending_once_the_sides_agree_on_the_role`
    # was removed on 2026-12-13: it needed Airtable on ANOTHER Designation of
    # the same role, which one Designation per role (MW28) rules out.

    def test_a_kept_entry_goes_once_the_sides_agree(self) -> None:
        self.ready()
        self.set_hub_role(1, self.advisor_role)
        self.set_air(1, "Program Lead")
        self.sync()
        self.answer_ok(self.item(CONFLICT, key(1)).id, "keep_current")
        self.assertTrue(self.entry(1, "designation")["kept"])
        self.set_air(1, "Advisor")  # the Hub's role, by its one Designation
        self.sync()
        self.assertIsNone(self.entry(1, "designation"))


class RememberedRoleTests(RowsFixture):
    """Owner, 2026-11-24: the Hub-only kinds remember Airtable's ROLE."""

    def test_changed_stays_quiet_while_airtable_keeps_the_role(self) -> None:
        self.ready()
        self.set_air(1, "Advisor")
        self.sync()
        self.set_hub_role(1, self.lead_role)
        self.sync()
        self.answer_ok(self.item(CHANGED, key(1)).id, "keep_hub")
        run = self.sync()  # Airtable still on Advisor
        self.assertEqual(self.items(CHANGED), [])
        self.assertEqual(self.pr(run)["items_remembered"], 1)
        # Another ROLE in Airtable is the conflict kind.
        self.set_air(1, "Member")
        self.sync()
        self.assertEqual(self.open_kinds(1, P1), [CONFLICT])

    def test_changed_asks_again_for_another_airtable_role(self) -> None:
        self.ready()
        self.set_hub_role(1, self.lead_role)
        self.sync()
        self.answer_ok(self.item(CHANGED, key(1)).id, "keep_hub")  # Airtable Member, Hub Lead
        self.set_air(1, "Advisor")
        self.sync()
        self.answer_ok(self.item(CONFLICT, key(1)).id, "accept_airtable")
        self.set_hub_role(1, self.lead_role)
        self.sync()
        self.item(CHANGED, key(1))  # Airtable Advisor now: not the decision kept

    def test_removed_stays_quiet_on_another_designation_of_the_same_role(self) -> None:
        self.ready()
        self.set_air(1, "Advisor")
        self.sync()
        self.delete_hub_row(1)
        self.sync()
        self.answer_ok(self.item(REMOVED, key(1)).id, "keep_hub")
        self.set_air(1, "Senior Advisor")
        self.sync()
        self.assertEqual(self.items(REMOVED), [])


# ─────────────────────────────────────────────────────────────────────────────
# assignment_hub_added: the scan
# ─────────────────────────────────────────────────────────────────────────────


class ScanTests(RowsFixture):
    def test_a_hand_made_assignment_is_listed_and_holds_nothing(self) -> None:
        self.ready()
        aid = self.give_by_hand(3, self.lead_role, P2)
        run = self.sync()
        item = self.item(ADDED, key(3, P2))
        self.assertEqual((item.entity, item.hub_id, item.subject), ("program_role", self.user_id(3), "Cy · Ocean Lab"))
        p = item.payload
        self.assertEqual((p["person_name"], p["program_name"], p["designations"]), ("Cy", "Ocean Lab", ["Program Lead"]))
        self.assertEqual([a["assignment_id"] for a in p["assignments"]], [aid])
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assertEqual(self.pr(run)["hub_assignments_added"], 1)
        self.assertNotIn("held", self.pr(run))
        self.assertEqual(self.sink.calls, [])
        self.assertEqual(self.assignment(aid).source, "manual")
        self.assertIsNone(self.hub_rec(aid))

    def test_one_way_raises_nothing_and_closes_it(self) -> None:
        item, _aid = self.added()
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(item.id), ["keep_hub"])
        self.refused(item.id, "invalid_choice")
        run = self.sync()
        self.assertEqual(self.items(ADDED), [])
        self.assertNotIn("hub_assignments_not_listable", self.pr(run))
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution, "auto_closed")

    def test_a_preview_lists_it_as_would_raise(self) -> None:
        self.ready()
        self.give_by_hand(3, self.lead_role, P2)
        run = self.sync(preview=True)
        self.assertEqual([r.airtable_record_id for r in self.logs(run, f"would_raise_{ADDED}")], [key(3, P2)])
        self.assertEqual(self.items(ADDED), [])

    def assert_not_listed(self, counted: int = 1) -> None:
        run = self.sync()
        self.assertEqual(self.items(ADDED), [])
        self.assertEqual(self.pr(run).get("hub_assignments_not_listable", 0) - self.baseline, counted)

    def ready(self, mode: str = "two_way") -> None:  # type: ignore[override]
        super().ready(mode)
        run = self.sync(preview=True)
        self.baseline = self.pr(run).get("hub_assignments_not_listable", 0)  # the admin's own
        self.sink.calls.clear()

    def test_a_pair_airtable_has_with_any_designation_is_not_listed(self) -> None:
        self.ready()
        self.give_by_hand(3, self.lead_role, P1)  # Airtable: Cy Member on P1
        self.assert_not_listed()

    def test_a_role_with_no_designation_is_not_listed(self) -> None:
        self.ready()
        self.give_by_hand(3, self.observer_role, P2)
        self.assert_not_listed()

    def test_the_admin_role_and_other_scopes_are_not_listed(self) -> None:
        self.ready()
        self.give_by_hand(3, self.admin_role, P2)
        for scope_id in (self.hub_scope, self.all_scopes, self.scope_of(C1)):  # C1 has no alias row
            self.db.add(RoleAssignmentV2(user_id=self.user_id(3), role_id=self.lead_role, scope_id=scope_id, source="manual", created_at=phase6._now()))
        self.db.commit()
        self.assert_not_listed(4)

    def test_the_default_pair_is_counted_never_listed(self) -> None:
        self.ready()
        rbac_assignment_service.add_default_assignment(self.db, self.user_id(3))
        self.db.commit()
        self.assert_not_listed()

    def test_only_a_manual_row_is_listed(self) -> None:
        self.ready()
        self.assignment(self.give_by_hand(3, self.lead_role, P2)).source = "default"
        self.db.commit()
        self.assert_not_listed()

    def test_an_unlinked_program_scope_is_not_listed(self) -> None:
        self.ready()
        s = ScopeV2(key="hubprog", name="Hub Program", type="program", is_universal=False, is_public=False, is_system=False, created_at=phase6._now())
        self.db.add(s)
        self.db.flush()
        self.db.add(RoleAssignmentV2(user_id=self.user_id(3), role_id=self.lead_role, scope_id=s.id, source="manual", created_at=phase6._now()))
        self.db.commit()
        self.assert_not_listed()

    def test_an_unlinked_person_is_not_listed(self) -> None:
        self.ready()
        self.db.add(RoleAssignmentV2(user_id=self.member, role_id=self.lead_role, scope_id=self.scope_of(P2), source="manual", created_at=phase6._now()))
        self.db.commit()
        self.assert_not_listed()

    def test_a_soft_deleted_person_is_not_listed(self) -> None:
        self.ready()
        self.give_by_hand(3, self.lead_role, P2)
        self.edit_user(self.user_id(3), is_deleted=True)
        self.sync()
        self.assertEqual(self.items(ADDED), [])

    def test_a_person_not_in_this_runs_users_table_is_not_listed(self) -> None:
        self.ready()
        self.give_by_hand(3, self.lead_role, P2)
        rows = self.tables[T_USERS]["records"]
        rows[:] = [r for r in rows if r["fields"]["Record ID"] != R(3)]
        self.sync()
        self.assertEqual(self.items(ADDED), [])

    def test_a_held_person_is_not_listed_and_an_open_item_is_carried(self) -> None:
        item, aid = self.added()
        self.edit_user(self.user_id(3), first_name="Cyrus")
        self.air_user(3)["First Name"] = "Cyan"
        self.sync()
        self.assertEqual(self.item(ADDED, key(3, P2)).id, item.id)  # carried
        self.give_by_hand(3, self.member_role, P2)
        self.sync()
        self.assertEqual(len(self.item(ADDED, key(3, P2)).payload["assignments"]), 1)

    def test_a_held_person_with_no_item_yet_is_not_listed(self) -> None:
        self.ready()
        self.edit_user(self.user_id(3), first_name="Cyrus")
        self.air_user(3)["First Name"] = "Cyan"
        self.give_by_hand(3, self.lead_role, P2)
        self.assert_not_listed()

    def test_a_cluster_with_an_alias_row_uses_the_alias_rows_id(self) -> None:
        self.tables[T_PROGRAMS]["records"].append({"id": "recAPIpa", "fields": {"Name": "Space", "Record ID": PALIAS}})
        self.ready()
        aid = self.give_by_hand(3, self.lead_role, C1)
        self.sync()
        item = self.item(ADDED, key(3, PALIAS))
        self.switch()
        self.answer_ok(item.id)
        self.assertEqual(self.sink.writes()[0][2][0][PROGRAM], [PALIAS])
        self.assertEqual(self.assignment(aid).source, "airtable_sync")  # linked at the click
        self.sync()
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.items(rid=key(3, PALIAS)), [])

    def test_two_hand_made_roles_on_one_program_are_one_item(self) -> None:
        self.ready()
        a = self.give_by_hand(3, self.lead_role, P2)
        b = self.give_by_hand(3, self.advisor_role, P2)
        self.sync()
        item = self.item(ADDED, key(3, P2))
        self.assertEqual([x["assignment_id"] for x in item.payload["assignments"]], [a, b])
        self.assertEqual([x["designations"] for x in item.payload["assignments"]], [["Program Lead"], ["Advisor"]])
        self.assertNotIn("designations", item.payload)

    def test_keep_in_hub_only_is_remembered_until_the_assignment_changes(self) -> None:
        item, aid = self.added()
        self.answer_ok(item.id, "keep_hub")
        run = self.sync()
        self.assertEqual(self.items(ADDED), [])
        self.assertNotIn("hub_assignments_added", self.pr(run))
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.sync()
        self.item(ADDED, key(3, P2))

    def test_keep_in_hub_only_asks_again_for_another_assignment_of_the_same_role(self) -> None:
        item, aid = self.added()
        self.answer_ok(item.id, "keep_hub")
        # Another row in between, so SQLite doesn't hand the same id out again.
        self.give_by_hand(1, self.observer_role, P2)
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        new = self.give_by_hand(3, self.lead_role, P2)
        self.assertNotEqual(new, aid)
        self.sync()
        self.item(ADDED, key(3, P2))

    def test_a_pair_with_a_retired_record_is_not_listed(self) -> None:
        # Kept as manual in 1-way: no marker, only the retired record (owner, 2026-11-24).
        self.ready("one_way")
        self.drop_row("recAPIr1b")
        self.sync()
        self.answer_ok(self.item("assignment_removed", key(1, P2)).id, "keep")
        self.assertEqual(self.roles_of(1, P2), [(self.advisor_role, "manual")])
        self.assertIsNone(self.rec(1, P2).hub_sent)
        self.set_mode("two_way")
        self.assert_not_listed(2)  # and the admin's own row (no 1-way baseline)


# ─────────────────────────────────────────────────────────────────────────────
# assignment_hub_added: the click
# ─────────────────────────────────────────────────────────────────────────────


class AddedClickTests(RowsFixture):
    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_written_creates_the_row_and_the_assignment_stays_manual(self) -> None:
        pass  # survives as test_written_creates_the_row_and_links_the_assignment_by_the_returned_id

    def test_written_creates_the_row_and_links_the_assignment_by_the_returned_id(self) -> None:
        item, aid = self.added()
        self.switch()
        out = self.answer_ok(item.id)
        self.assertEqual(self.sink.writes(), [("POST", ROLES, [cells(3, P2, "Program Lead")])])
        row_id = self.air_rows(3, P2)[0]["id"]
        part = out["outcome"]["airtable"]
        self.assertEqual(
            (part["write"], part["op"], part["created"], part["row_id"], part["sent"]),
            ("written", "create", True, row_id, "Program Lead"),
        )
        # Linked in the click's own commit: no marker, no `hub:` record.
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        rec = self.pair_rec(3, P2)
        self.assertEqual((rec.hub_id, rec.managed_assignment_id, rec.hub_sent), (self.user_id(3), aid, None))
        self.assertEqual(rec.base, {"role_id": self.lead_role, "scope_id": self.scope_of(P2), "designation": "Program Lead"})
        self.assertEqual(rec.latest_airtable[sent_markers.ROW_IDS], [row_id])
        self.assertEqual(self.click_logs(item.id), ["airtable_written"])
        self.assertEqual([r.old_value for r in self.log_rows(item.id, "assignment_adopted")], ["manual"])
        self.assertEqual(self.resolution_data(item.id)["linked"], True)

    def test_a_pair_that_is_agreed_with_something_else_is_refused_before_any_call(self) -> None:
        # The pair's record has a base and (a) manages ANOTHER assignment,
        # or (b) is another person's: a run sorts it out, the click sends
        # nothing.
        item, aid = self.added()
        self.switch()
        cy = self.user_id(3)
        other = self.rec(1).managed_assignment_id
        self.assertNotIn(other, (None, aid))
        taken = AirtableSyncRecordV2(
            entity="program_role", airtable_record_id=key(3, P2), hub_id=cy,
            base={"role_id": self.lead_role, "scope_id": self.scope_of(P2), "designation": "Program Lead"},
        )
        self.db.add(taken)
        for hub_id, managed in ((cy, other), (self.user_id(1), None)):
            taken = self.pair_rec(3, P2) or taken
            taken.hub_id, taken.managed_assignment_id = hub_id, managed
            self.db.commit()
            detail = self.refused(item.id, "item_stale")
            self.assertEqual(detail["side"], "hub")
            self.assertEqual(self.sink.calls, [])  # not even a read
            self.assertEqual(self.assignment(aid).source, "manual")
            self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
            self.assertIsNone(self.hub_rec(aid))
            rec = self.pair_rec(3, P2)
            self.assertEqual((rec.hub_id, rec.managed_assignment_id), (hub_id, managed))

    def test_linked_at_the_click_and_the_next_runs_are_quiet(self) -> None:
        aid, _row_id = self.sent()
        for mode in ("two_way", "one_way", "two_way"):
            self.set_mode(mode)
            run = self.sync()
            self.assertNotIn("airtable_writes_pending", self.pr(run))
            self.assertEqual(self.items(rid=key(3, P2)), [])
            self.assertEqual(self.roles_of(3, P2), [(self.lead_role, "airtable_sync")])
            self.assertEqual(self.rec(3, P2).managed_assignment_id, aid)
        self.assertEqual(len(self.sink.writes()), 1)  # runs sent nothing

    def test_a_role_changed_after_the_create_is_asked_about(self) -> None:
        # An ordinary synced pair from the click on.
        aid, _row_id = self.sent()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.sync()
        self.assertEqual(self.roles_of(3, P2), [(self.advisor_role, "airtable_sync")])
        self.assertEqual(self.rec(3, P2).base["role_id"], self.lead_role)
        self.item(CHANGED, key(3, P2))

    def test_simulated_with_the_switch_off(self) -> None:
        item, aid = self.added()
        out = self.answer_ok(item.id)
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(out["outcome"]["airtable"]["write"], "simulated")
        entry = self.marker(aid)
        self.assertEqual(
            (entry["outcome"], entry["kind"], entry["key"], entry["designation"], entry["assignment_id"], entry["table"]),
            ("simulated", "added", key(3, P2), "Program Lead", aid, ROLES),
        )
        self.assertEqual((entry["employee_record_id"], entry["program_record_id"], entry["user_id"]), (R(3), P2, self.user_id(3)))
        self.assertEqual((entry["role_id"], entry["scope_id"]), (self.lead_role, self.scope_of(P2)))
        self.assertEqual(entry["sent"], cells(3, P2, "Program Lead"))
        self.assertNotIn("row_id", entry)
        self.assertNotIn("cause", entry)
        self.assertEqual(self.assignment(aid).source, "manual")
        self.assertIsNone(self.pair_rec(3, P2))
        self.assertEqual(self.click_logs(item.id), ["airtable_write_simulated"])

    def test_another_roles_designation_is_refused_before_any_call(self) -> None:
        # One Designation per role: "Senior Advisor" belongs to another role.
        item, aid = self.added(role_id=self.advisor_role)
        self.switch()
        self.refused(item.id, "invalid_data", {"designation": "Senior Advisor"})
        self.refused(item.id, "invalid_data", {"designation": "Member"})
        self.assertEqual(self.sink.writes(), [])
        self.answer_ok(item.id)  # no pick needed
        self.assertEqual(self.sink.writes()[0][2][0][DESIGNATION], "Advisor")

    def test_two_assignments_need_a_pick_before_any_call(self) -> None:
        self.ready()
        a = self.give_by_hand(3, self.lead_role, P2)
        b = self.give_by_hand(3, self.advisor_role, P2)
        self.sync()
        item = self.item(ADDED, key(3, P2))
        self.sink.calls.clear()
        self.switch()
        self.assertEqual(self.refused(item.id, "pick_needed")["assignments"], [a, b])
        self.refused(item.id, "invalid_data", {"assignment_id": 99999})
        self.assertEqual(self.sink.calls, [])
        self.answer_ok(item.id, data={"assignment_id": b})  # its one Designation needs no pick
        self.assertEqual(self.sink.writes()[0][2][0][DESIGNATION], "Advisor")
        self.assertEqual((self.assignment(a).source, self.assignment(b).source), ("manual", "airtable_sync"))
        # The other role of the pair is not listed: Airtable has the pair now.
        self.sync()
        self.assertEqual(self.items(ADDED), [])
        self.assertEqual((self.assignment(a).source, self.assignment(b).source), ("manual", "airtable_sync"))

    def test_a_hub_change_since_the_run_is_stale(self) -> None:
        item, aid = self.added()
        self.switch()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "hub")
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_a_deleted_person_or_an_unlinked_program_is_stale(self) -> None:
        item, _aid = self.added()
        self.switch()
        self.edit_user(self.user_id(3), is_deleted=True)
        self.refused(item.id, "item_stale")
        self.edit_user(self.by_rid(R(3)).id, is_deleted=False)
        scope = self.db.get(ScopeV2, self.scope_of(P2))
        scope.airtable_record_id = None
        self.db.commit()
        self.refused(item.id, "item_stale")
        self.assertEqual(self.sink.calls, [])

    def test_the_mapping_removed_since_the_run(self) -> None:
        item, _aid = self.added()
        self.db.query(AirtableDesignationMappingV2).filter_by(designation="Program Lead").delete()
        self.db.commit()
        self.refused(item.id, "no_designation_mapped")
        self.assertEqual(self.sink.writes(), [])

    def test_a_row_made_in_airtable_meanwhile_refuses_it(self) -> None:
        item, aid = self.added()
        self.switch()
        self.add_row(90, R(3), P2, "Member")
        self.refused(item.id, w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual((self.sink.writes(), self.hub_rec(aid)), ([], None))
        self.assertEqual(self.assignment(aid).source, "manual")

    def test_a_failed_create_commits_nothing(self) -> None:
        item, aid = self.added()
        self.switch()
        self.sink.fail["POST"] = 422
        self.refused(item.id, "invalid_value")
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertIsNone(self.hub_rec(aid))  # the middleware answered: no marker
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id).count(), 0)

    def test_the_row_is_linked_after_the_create(self) -> None:
        item, aid = self.added()
        self.switch()
        seen: list = []

        def before_the_write() -> None:
            db = self.Session()
            try:
                seen.append(db.get(RoleAssignmentV2, aid).source)
            finally:
                db.close()

        self.sink.on_write = before_the_write
        self.answer_ok(item.id)
        self.assertEqual(seen, ["manual"])
        self.assertEqual(self.assignment(aid).source, "airtable_sync")

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_a_pending_create_of_the_pair_is_stale(self) -> None:
        pass  # survives as test_a_second_click_after_the_create_is_stale and SimulatedRowTests

    def test_a_second_click_after_the_create_is_stale(self) -> None:
        item, aid = self.added()
        self.switch()
        self.answer_ok(item.id)
        again = self.db.get(AirtableSyncItemV2, item.id)
        again.status, again.resolution = "open", None
        self.db.commit()
        self.refused(item.id, "item_stale")
        self.assertEqual(len(self.sink.writes()), 1)


# ─────────────────────────────────────────────────────────────────────────────
# A create that is NOT linked: the markers (sent_markers.py)
# ─────────────────────────────────────────────────────────────────────────────


class SimulatedRowTests(RowsFixture):
    def test_a_second_simulated_click_is_stale(self) -> None:
        item, aid = self.added()
        self.answer_ok(item.id)  # switch off: simulated
        again = self.db.get(AirtableSyncItemV2, item.id)
        again.status, again.resolution = "open", None
        self.db.commit()
        detail = self.refused(item.id, "item_stale")
        self.assertEqual(detail["reason"], "already_sent")
        self.assertEqual(self.sink.writes(), [])

    def test_a_simulated_one_is_sent_once_the_switch_is_on(self) -> None:
        # D23: it was never sent, so the click may send it now.
        item, aid = self.added()
        self.answer_ok(item.id)
        again = self.db.get(AirtableSyncItemV2, item.id)
        again.status, again.resolution = "open", None
        self.db.commit()
        self.switch()
        self.answer_ok(item.id)
        self.assertEqual(len(self.creates()), 1)
        self.assertIsNone(self.hub_rec(aid))  # linked: the marker went with its record
        self.assertEqual(self.assignment(aid).source, "airtable_sync")


class NotLinkedRowTests(RowsFixture):
    """The Record ID safety rule: a created row is linked by its id only
    when one read shows it with a "Record ID" that is empty or that very
    id. Otherwise the row exists but is NOT linked: an `unknown` marker
    (cause `not_linked`), and a later run links it by its pair."""

    def assert_not_linked(self, item: AirtableSyncItemV2, aid: int) -> None:
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.assignment(aid).source, "manual")
        self.assertIsNone(self.pair_rec(3, P2))
        entry = self.marker(aid)
        self.assertEqual(
            (entry["outcome"], entry["cause"], entry["kind"], entry["key"]),
            ("unknown", sent_markers.CAUSE_NOT_LINKED, "added", key(3, P2)),
        )
        self.assertNotIn("row_id", entry)
        self.assertEqual(self.resolution_data(item.id)["linked"], False)
        self.assertEqual(self.log_rows(item.id, "assignment_adopted"), [])

    def test_a_record_id_that_differs_from_the_row_id_is_not_linked(self) -> None:
        item, aid = self.added()
        self.switch()
        self.sink.created_record_id = OTHER_ID
        self.answer_ok(item.id)
        self.assert_not_linked(item, aid)

    def test_a_created_row_the_read_does_not_show_is_not_linked(self) -> None:
        item, aid = self.added()
        self.switch()
        self.sink.hide_created = True
        self.answer_ok(item.id)
        self.assert_not_linked(item, aid)

    def test_a_read_back_that_fails_is_not_linked(self) -> None:
        item, aid = self.added()
        self.switch()
        self.sink.fail_at[("GET", 1)] = 500  # GET 0: the pair check; GET 1: the read back
        self.answer_ok(item.id)
        self.assert_not_linked(item, aid)

    def test_a_record_id_answered_as_text_links_too(self) -> None:
        item, aid = self.added()
        self.switch()
        self.sink.ids_as_lists = False
        self.answer_ok(item.id)
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertIsNone(self.hub_rec(aid))

    def test_a_not_linked_row_is_never_sent_again_by_a_click(self) -> None:
        item, aid = self.added()
        self.switch()
        self.sink.created_record_id = OTHER_ID
        self.answer_ok(item.id)
        again = self.db.get(AirtableSyncItemV2, item.id)
        again.status, again.resolution = "open", None
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale")["reason"], "already_sent")
        self.assertEqual(len(self.creates()), 1)


class OutcomeUnknownRowTests(RowsFixture):
    """The POST's answer never arrived: the row may exist. The click fails
    and is rolled back; the marker and its log row are written afterwards,
    in their own commit, and the pair is never sent again by itself."""

    def unknown(self, failure=None) -> tuple[AirtableSyncItemV2, int, dict]:
        item, aid = self.added()
        self.switch()
        self.sink.fail["POST"] = failure if failure is not None else requests.Timeout("no answer")
        detail = self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        return item, aid, detail

    def test_the_marker_is_written_after_the_rollback(self) -> None:
        item, aid, _detail = self.unknown()
        self.assertEqual(len(self.creates()), 1)  # a POST is never retried
        # The click itself left nothing: the item is open, nothing linked.
        self.db.expire_all()
        fresh = self.db.get(AirtableSyncItemV2, item.id)
        self.assertEqual((fresh.status, fresh.resolution), ("open", None))
        self.assertEqual(self.assignment(aid).source, "manual")
        self.assertIsNone(self.pair_rec(3, P2))
        # ... but the marker and its log row are there.
        entry = self.marker(aid)
        self.assertEqual(
            (entry["outcome"], entry["cause"], entry["kind"], entry["key"], entry["designation"], entry["assignment_id"], entry["item_id"]),
            ("unknown", "timeout", "added", key(3, P2), "Program Lead", aid, item.id),
        )
        self.assertEqual(entry["sent"], cells(3, P2, "Program Lead"))
        self.assertNotIn("row_id", entry)
        self.assertEqual(self.click_logs(item.id), [sent_markers.ACTION_OUTCOME_UNKNOWN])
        self.assertEqual(sent_markers.ACTION_OUTCOME_UNKNOWN, "airtable_write_outcome_unknown")

    def test_a_second_click_never_sends_it_again(self) -> None:
        item, aid, _detail = self.unknown()
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("hub", "already_sent"))
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.marker(aid)["outcome"], "unknown")

    def test_a_run_never_sends_it_again(self) -> None:
        _item, aid, _detail = self.unknown()
        for _ in range(2):
            self.sync()
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.assignment(aid).source, "manual")

    def test_an_odd_status_is_unknown_too(self) -> None:
        _item, aid, detail = self.unknown(500)
        self.assertEqual((detail["cause"], detail["status"]), ("status", 500))
        self.assertEqual(self.marker(aid)["cause"], "status")

    def test_an_old_entry_without_an_outcome_is_ignored(self) -> None:
        # Data of the bridge design (a copy row id, a `simulated` flag): new
        # code does not read it, so the click goes ahead.
        item, aid = self.added()
        rec = two_way.hub_record(self.db, "assignment_hub", aid, create=True)
        rec.hub_sent = {"row": {"key": key(3, P2), "assignment_id": aid, "row_id": "recOLDCOPYROW0001", "simulated": False}}
        self.db.commit()
        self.assertEqual(two_way.sent_row_markers(self.db), [])
        self.switch()
        self.answer_ok(item.id)
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertIsNone(self.hub_rec(aid))


# ─────────────────────────────────────────────────────────────────────────────
# After the create: the runs that follow
# ─────────────────────────────────────────────────────────────────────────────


class PendingRowTests(RowsFixture):
    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_pending_then_adopted_and_confirmed(self) -> None:
        pass  # survives as AddedClickTests.test_linked_at_the_click_and_the_next_runs_are_quiet

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_a_half_filled_pair_key_is_still_pending(self) -> None:
        pass  # gone

    def test_a_row_the_hub_did_not_send_is_still_skipped(self) -> None:
        self.ready()
        self.tables[T_ROLES]["records"].append({"id": rowid("recOTHER"), "fields": {"Designation": "Member"}})
        run = self.sync()
        self.assertEqual(self.pr(run)["skipped"], 1)
        self.assertNotIn("airtable_writes_pending", self.pr(run))

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_one_way_runs_keep_it_pending_and_adopt_it(self) -> None:
        pass  # survives as AddedClickTests.test_linked_at_the_click_and_the_next_runs_are_quiet

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_a_preview_changes_nothing(self) -> None:
        pass  # gone

    @phase6.unittest.skip(REMOVED_ADOPT_BY_ROW_ID)
    def test_a_role_changed_meanwhile_is_adopted_by_row_id_and_asked_about(self) -> None:
        pass  # survives as tests.test_airtable_sync_two_way_settle.RoleSettleTests.test_a_role_changed_meanwhile_is_adopted_by_its_pair_and_asked_about (and ..._after_a_not_linked_row_...)

    @phase6.unittest.skip(REMOVED_ADOPT_BY_ROW_ID)
    def test_a_designation_changed_in_airtable_meanwhile_never_replaces_the_hub_role(self) -> None:
        pass  # survives as tests.test_airtable_sync_two_way_settle.RoleSettleTests.test_seen_with_another_designation_ends_it_and_sends_nothing

    @phase6.unittest.skip(REMOVED_ADOPT_BY_ROW_ID)
    def test_the_assignment_deleted_meanwhile_is_not_given_back(self) -> None:
        pass  # survives as tests.test_airtable_sync_two_way_settle.RoleSettleTests.test_the_assignment_deleted_meanwhile_is_not_given_back (and test_the_assignment_of_a_not_linked_row_deleted_meanwhile_is_not_given_back)

    @phase6.unittest.skip(REMOVED_ADOPT_BY_ROW_ID)
    def test_deleted_meanwhile_but_held_otherwise_adopts_the_identical_row(self) -> None:
        pass  # survives as tests.test_airtable_sync_two_way_settle.RoleSettleTests.test_deleted_meanwhile_but_held_otherwise_adopts_the_identical_row

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_another_pair_than_sent_is_superseded_and_listed_again(self) -> None:
        pass  # gone

    @phase6.unittest.skip(REMOVED_ROW_NOT_SEEN)
    def test_the_row_gone_again_stays_pending(self) -> None:
        pass  # gone

    def test_a_simulated_create_is_pending_until_the_assignment_changes(self) -> None:
        aid, _row = self.sent(live=False)
        self.assertEqual(self.pr(self.sync())["airtable_writes_pending"], 1)
        self.assertEqual(self.items(ADDED), [])
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        run = self.sync()
        self.assertNotIn("airtable_writes_pending", self.pr(run))
        self.assertIsNone(self.marker(aid))
        self.item(ADDED, key(3, P2))

    def test_a_simulated_create_whose_pair_appears_by_itself(self) -> None:
        aid, _row = self.sent(live=False)
        self.add_row(91, R(3), P2, "Program Lead")
        run = self.sync()
        self.assertNotIn("airtable_writes_confirmed", self.pr(run))
        self.assertIsNone(self.marker(aid))
        self.assertEqual(self.assignment(aid).source, "airtable_sync")  # the plain first link (A4)

    def test_a_simulated_create_of_a_deleted_assignment_is_dropped(self) -> None:
        aid, _row = self.sent(live=False)
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.sync()
        self.assertIsNone(self.marker(aid))
        self.assertEqual(self.items(ADDED), [])

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_a_held_person_waits_and_the_entry_stays(self) -> None:
        pass  # gone

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_a_moved_assignment_in_transit_is_not_listed_on_the_new_program(self) -> None:
        pass  # gone

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_the_last_row_created_never_reaches_the_deleted_check(self) -> None:
        pass  # gone

    def test_runs_make_no_sink_call(self) -> None:
        self.sent()
        self.sink.calls.clear()
        for preview in (False, True):
            self.sync(preview=preview)
        self.set_mode("one_way")
        self.sync()
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# Put it back (§5.7.4)
# ─────────────────────────────────────────────────────────────────────────────

GONE = "assignment_removed"


class PutBackFixture(RowsFixture):
    """Ada's Advisor row on Ocean Lab dropped in Airtable (she keeps P1)."""

    def gone(self, mode: str = "two_way") -> AirtableSyncItemV2:
        self.ready(mode)
        self.drop_row("recAPIr1b")
        self.sync()
        self.sink.calls.clear()
        return self.item(GONE, key(1, P2))

    def put_back(self, *, live: bool = True) -> tuple[int, str | None]:
        item = self.gone()
        self.switch(live)
        out = self.answer_ok(item.id)
        return self.rec(1, P2).managed_assignment_id, out["outcome"]["airtable"]["row_id"]


class PutBackTests(PutBackFixture):
    def test_offered_last_for_gone_in_two_way_only(self) -> None:
        item = self.gone()
        self.assertEqual(self.listed_choices(item.id), ["remove", "keep", "accept_hub"])
        self.assertEqual(item.payload["designations"], ["Advisor"])  # the one the pair had, not the role's two
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(item.id), ["remove", "keep"])
        self.refused(item.id, "invalid_choice")

    def test_a_one_way_run_lists_the_payload_as_before(self) -> None:
        item = self.gone("one_way")
        self.assertEqual(
            sorted(item.payload), ["assignment", "choices", "designation", "employee_record_id", "program_record_id", "reason", "user_id"]
        )

    def test_never_offered_for_dont_sync(self) -> None:
        self.ready()
        self.map_designation("Skip me", None, action="dont_sync")
        self.row("recAPIr1b")["Designation"] = "Skip me"
        self.sync()
        item = self.item(GONE, key(1, P2))
        self.assertEqual(item.payload["reason"], "dont_sync")
        self.assertNotIn("designations", item.payload)
        self.assertEqual(self.listed_choices(item.id), ["remove", "keep"])
        self.refused(item.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])

    def test_written_creates_the_row_and_keeps_the_record(self) -> None:
        item = self.gone()
        before = self.rec(1, P2)
        base, managed = dict(before.base), before.managed_assignment_id
        self.switch()
        out = self.answer_ok(item.id)
        self.assertEqual(self.sink.writes(), [("POST", ROLES, [cells(1, P2, "Advisor")])])
        self.assertEqual(out["outcome"]["airtable"]["put_back"], True)
        row_id = out["outcome"]["airtable"]["row_id"]
        # Linked at the click: the record keeps its base and its assignment,
        # takes the new row's id, and nothing waits.
        rec = self.rec(1, P2)
        self.assertEqual((rec.base, rec.managed_assignment_id, rec.hub_sent), (base, managed, None))
        self.assertEqual(rec.latest_airtable[sent_markers.ROW_IDS], [row_id])
        self.assertIsNone(self.hub_rec(managed))
        self.assertEqual(self.roles_of(1, P2), [(self.advisor_role, "airtable_sync")])
        self.assertEqual(self.click_logs(item.id), ["airtable_written"])
        self.assertEqual(self.resolution_data(item.id)["linked"], True)

    def test_the_designation_of_a_role_changed_since(self) -> None:
        self.ready()
        row_id = self.rec(1, P2).managed_assignment_id
        rbac_assignment_service.update_assignment(self.db, row_id, role_id=self.lead_role, scope_id=None)
        self.db.commit()
        self.drop_row("recAPIr1b")
        self.sync()
        item = self.item(GONE, key(1, P2))
        self.assertEqual(item.payload["designations"], ["Program Lead"])
        self.switch()
        self.answer_ok(item.id)
        self.assertEqual(self.sink.writes()[0][2][0][DESIGNATION], "Program Lead")

    def test_a_changed_role_refuses_another_roles_designation(self) -> None:
        self.ready()
        rec = self.rec(1)  # Space Science, Member
        rbac_assignment_service.update_assignment(self.db, rec.managed_assignment_id, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.drop_row("recAPIr1")
        self.sync()
        item = self.item(GONE, key(1))
        self.sink.calls.clear()
        self.switch()
        self.refused(item.id, "invalid_data", {"designation": "Senior Advisor"})
        self.assertEqual(self.sink.calls, [])
        self.answer_ok(item.id)  # no pick needed
        self.assertEqual(self.sink.writes()[0][2][0][DESIGNATION], "Advisor")

    def test_a_changed_role_with_no_designation_offers_no_put_back(self) -> None:
        self.ready()
        rec = self.rec(1, P2)
        rbac_assignment_service.update_assignment(self.db, rec.managed_assignment_id, role_id=self.observer_role, scope_id=None)
        self.db.commit()
        self.drop_row("recAPIr1b")
        self.sync()
        item = self.item(GONE, key(1, P2))
        self.assertEqual(item.payload["reason"], "gone")
        self.assertEqual(self.listed_choices(item.id), ["remove", "keep"])

    def test_a_hub_change_since_the_run_is_stale(self) -> None:
        item = self.gone()
        self.switch()
        rbac_assignment_service.update_assignment(self.db, self.rec(1, P2).managed_assignment_id, role_id=self.lead_role, scope_id=None)
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_a_row_back_in_airtable_meanwhile_refuses_it(self) -> None:
        item = self.gone()
        self.switch()
        self.add_row(92, R(1), P2, "Advisor")
        self.refused(item.id, w.AIRTABLE_RECORD_EXISTS)
        self.assertIsNone(self.rec(1, P2).hub_sent)
        self.assertEqual(self.sink.writes(), [])

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_while_pending_nothing_is_asked_retired_or_removed(self) -> None:
        pass  # survives as test_after_the_put_back_nothing_is_asked_retired_or_removed

    def test_after_the_put_back_nothing_is_asked_retired_or_removed(self) -> None:
        aid, _row_id = self.put_back()
        for mode in ("two_way", "one_way", "two_way"):
            self.set_mode(mode)
            run = self.sync()
            self.assertNotIn("airtable_writes_pending", self.pr(run))
            self.assertEqual(self.items(rid=key(1, P2)), [])
            for word in ("retired", "removed", "kept_manual", "skipped", "adopted"):
                self.assertNotIn(word, self.pr(run))
            self.assertEqual(self.rec(1, P2).managed_assignment_id, aid)
            self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(len(self.sink.writes()), 1)

    def test_a_simulated_put_back_leaves_its_marker_on_the_assignments_hub_record(self) -> None:
        aid, _row = self.put_back(live=False)
        self.assertEqual(self.sink.writes(), [])
        entry = self.marker(aid)
        self.assertEqual((entry["outcome"], entry["kind"], entry["key"], entry["designation"]), ("simulated", "put_back", key(1, P2), "Advisor"))
        self.assertNotIn("row_id", entry)
        rec = self.rec(1, P2)
        self.assertEqual((rec.managed_assignment_id, rec.hub_sent), (aid, None))  # the pair's record is left as it is
        self.assertEqual(self.assignment(aid).source, "airtable_sync")

    def test_a_put_back_whose_answer_never_came_leaves_its_marker_after_the_rollback(self) -> None:
        item = self.gone()
        aid = self.rec(1, P2).managed_assignment_id
        self.switch()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        entry = self.marker(aid)
        self.assertEqual((entry["outcome"], entry["cause"], entry["kind"], entry["key"]), ("unknown", "timeout", "put_back", key(1, P2)))
        self.assertEqual(self.click_logs(item.id), [sent_markers.ACTION_OUTCOME_UNKNOWN])
        # Never sent again by itself.
        self.assertEqual(self.refused(item.id, "item_stale")["reason"], "already_sent")
        self.assertEqual(len(self.creates()), 1)

    def test_a_put_back_row_that_is_not_linkable_leaves_an_unknown_marker(self) -> None:
        item = self.gone()
        aid = self.rec(1, P2).managed_assignment_id
        self.switch()
        self.sink.created_record_id = OTHER_ID
        self.answer_ok(item.id)
        entry = self.marker(aid)
        self.assertEqual((entry["outcome"], entry["cause"], entry["kind"]), ("unknown", sent_markers.CAUSE_NOT_LINKED, "put_back"))
        # (Rewritten by C-2's second half: the record now carries `row_ids`
        # from the runs that read the pair. The click records no id for a
        # row it could not link: the list is what the last read left.)
        new_ids = {r["id"] for r in self.tables[T_ROLES]["records"]} | {OTHER_ID}
        kept = (self.rec(1, P2).latest_airtable or {}).get(sent_markers.ROW_IDS) or []
        self.assertEqual(kept, [rowid("recAPIr1b")])
        self.assertFalse(new_ids & set(kept))

    def test_a_simulated_put_back_is_pending_until_the_hub_row_changes(self) -> None:
        aid, _row = self.put_back(live=False)
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(self.pr(self.sync())["airtable_writes_pending"], 1)
        self.assertEqual(self.items(GONE), [])
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.lead_role, scope_id=None)
        self.db.commit()
        run = self.sync()
        self.assertNotIn("airtable_writes_pending", self.pr(run))
        # The remembered Accept Hub is spent: asked again, never kept as manual.
        self.item(GONE, key(1, P2))
        self.assertNotIn("kept_manual", self.pr(run))
        self.assertEqual(self.assignment(aid).source, "airtable_sync")

    def test_a_remembered_accept_hub_is_never_keep_never_remove(self) -> None:
        aid, _row = self.put_back(live=False)
        two_way.drop_hub_record(self.db, "assignment_hub", aid)  # the entry gone, same fingerprint
        self.db.commit()
        for mode in ("one_way", "two_way"):
            self.set_mode(mode)
            run = self.sync()
            self.assertEqual(self.open_kinds(1, P2), [GONE])
            self.assertNotIn("kept_manual", self.pr(run))
            self.assertNotIn("removed", self.pr(run))
            self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.sink.writes(), [])

    @phase6.unittest.skip(REMOVED_ROW_NOT_SEEN)
    def test_the_row_gone_again_stays_pending(self) -> None:
        pass  # gone (an ordinary synced pair: asked again as assignment_removed)

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_another_pair_than_sent_asks_again(self) -> None:
        pass  # gone

    @phase6.unittest.skip(REMOVED_ADOPT_BY_ROW_ID)
    def test_the_hub_row_removed_while_pending_is_not_given_back(self) -> None:
        pass  # survives as tests.test_airtable_sync_two_way_settle.PutBackSettleTests.test_the_hub_row_removed_meanwhile_is_not_given_back


class KeptMarkerTests(PutBackFixture):
    def test_keep_marks_the_retired_record_and_the_scan_skips_it(self) -> None:
        item = self.gone()
        self.answer_ok(item.id, "keep")
        rec = self.rec(1, P2)
        self.assertEqual((rec.base, rec.managed_assignment_id), (None, None))
        self.assertTrue(rec.hub_sent["kept_after_airtable_delete"]["kept"])
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.pr(run)["hub_assignments_kept"], 1)
            self.assertEqual(self.items(ADDED), [])
        self.assertIn("kept_after_airtable_delete", self.rec(1, P2).hub_sent)
        # Back in Airtable: a first link (adopted), the marker is over.
        self.add_row(93, R(1), P2, "Advisor")
        self.sync()
        self.assertIsNone(self.rec(1, P2).hub_sent)
        self.assertEqual(self.roles_of(1, P2), [(self.advisor_role, "airtable_sync")])

    def test_one_way_keep_leaves_no_marker(self) -> None:
        item = self.gone("one_way")
        self.answer_ok(item.id, "keep")
        self.assertIsNone(self.rec(1, P2).hub_sent)

    def test_a_keep_applied_by_a_later_run_is_marked_too(self) -> None:
        item = self.gone()
        # Held by a person item: the answer waits for the next run.
        self.edit_user(self.user_id(1), first_name="Adele")
        self.air_user(1)["First Name"] = "Adda"
        self.sync()
        out = self.answer_ok(item.id, "keep")
        self.assertFalse(out["outcome"]["applied"])
        self.answer_fields(R(1), "keep_current")
        self.sync()
        self.assertEqual(self.roles_of(1, P2), [(self.advisor_role, "manual")])
        self.assertIn("kept_after_airtable_delete", self.rec(1, P2).hub_sent)

    def test_keep_on_dont_sync_leaves_no_marker(self) -> None:
        self.ready()
        self.map_designation("Skip me", None, action="dont_sync")
        self.row("recAPIr1b")["Designation"] = "Skip me"
        self.sync()
        self.answer_ok(self.item(GONE, key(1, P2)).id, "keep")
        self.assertIsNone(self.rec(1, P2).hub_sent)


# ─────────────────────────────────────────────────────────────────────────────
# Moved assignments (§5.7.1, D13)
# ─────────────────────────────────────────────────────────────────────────────

MOVED = "assignment_hub_moved"
CONFIRM = {"confirm_move": True}


class MoveFixture(RowsFixture):
    """Ada: Member on Space Science (recAPIr1), Advisor on Ocean Lab. Her
    Space Science assignment moved to Third (P3) in the Hub."""

    def setUp(self) -> None:
        super().setUp()
        self.tables[T_PROGRAMS]["records"].append({"id": "recAPIp3", "fields": {"Name": "Third", "Record ID": P3, "Cluster Record Id": C1}})

    def moved(self, role_id: int | None = None) -> tuple[AirtableSyncItemV2, int]:
        self.ready()
        aid = self.rec(1).managed_assignment_id
        rbac_assignment_service.update_assignment(self.db, aid, role_id=role_id, scope_id=self.scope_of(P3))
        self.db.commit()
        self.sync()
        self.sink.calls.clear()
        return self.item(MOVED, key(1)), aid

    def click(self, *, live: bool = True, role_id: int | None = None, data: dict | None = None) -> tuple[int, dict]:
        item, aid = self.moved(role_id)
        self.switch(live)
        out = self.answer_ok(item.id, data={**CONFIRM, **(data or {})})
        return aid, out["outcome"]["airtable"]

    def old_row(self) -> str:
        return rowid("recAPIr1")

    def assert_not_given_back(self) -> None:
        self.assertEqual(self.roles_of(1, P1), [])
        self.assertEqual(len(self.roles_of(1, P3)), 1)


class MoveOfferTests(MoveFixture):
    def test_raised_with_both_programs_holding_nothing(self) -> None:
        item, aid = self.moved()
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        p = item.payload
        self.assertEqual((p["program_name"], p["move"]["program_name"], p["move"]["program_record_id"], p["move"]["role_changed"]), ("Space Science", "Third", P3, False))
        self.assertEqual(p["designations"], ["Member"])
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.items(REMOVED) + self.items(CHANGED) + self.items(ADDED), [])
        self.assertEqual(self.sink.calls, [])

    def test_hub_differs_and_the_count_stay(self) -> None:
        self.moved()
        run = self.sync()
        self.assertEqual(self.pr(run)["hub_assignments_moved"], 1)
        self.assertEqual(len(self.logs(run, "hub_differs", key(1))), 1)

    def assert_only_counted(self) -> None:
        run = self.sync()
        self.assertEqual(self.pr(run)["hub_assignments_moved"], 1)
        self.assertEqual(self.items(MOVED), [])

    def move_to(self, scope_id: int, role_id: int | None = None) -> None:
        rbac_assignment_service.update_assignment(self.db, self.rec(1).managed_assignment_id, role_id=role_id, scope_id=scope_id)
        self.db.commit()

    def test_not_offered_when_airtable_has_a_row_there(self) -> None:
        self.ready()
        self.move_to(self.scope_of(P2))
        self.assert_only_counted()

    def test_not_offered_when_airtable_has_a_row_there_the_sync_never_agreed(self) -> None:
        self.ready()
        # An unmapped Designation: the pair is in Airtable with no agreed base.
        self.add_row(96, R(1), P3, "Chief")
        self.move_to(self.scope_of(P3))
        self.assert_only_counted()

    def test_not_offered_to_a_scope_that_is_no_program(self) -> None:
        self.ready()
        for scope_id in (self.scope_of(C1), self.hub_scope):  # C1 has no alias row
            self.move_to(scope_id)
            self.assert_only_counted()

    def test_not_offered_without_a_mapped_designation(self) -> None:
        self.ready()
        self.move_to(self.scope_of(P3), self.observer_role)
        self.assert_only_counted()

    def test_one_way_raises_nothing_and_closes_it(self) -> None:
        item, _aid = self.moved()
        self.set_mode("one_way")
        self.sync()
        self.assertEqual(self.items(MOVED), [])
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution, "auto_closed")

    def test_keep_in_hub_only_remembers_the_pair_the_new_scope_and_the_role(self) -> None:
        item, aid = self.moved()
        self.answer_ok(item.id, "keep_hub")
        self.sync()
        self.assertEqual(self.items(MOVED), [])
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.lead_role, scope_id=None)
        self.db.commit()
        self.sync()
        self.item(MOVED, key(1))

    def test_a_move_to_a_cluster_with_an_alias_row(self) -> None:
        self.tables[T_PROGRAMS]["records"].append({"id": "recAPIpa", "fields": {"Name": "Space", "Record ID": PALIAS}})
        self.ready()
        self.move_to(self.scope_of(C1))
        self.sync()
        self.assertEqual(self.item(MOVED, key(1)).payload["move"]["program_record_id"], PALIAS)


class MoveClickTests(MoveFixture):
    def test_confirm_needed_names_both_programs_before_any_call(self) -> None:
        item, _aid = self.moved()
        self.switch()
        detail = self.refused(item.id, "confirm_needed")
        self.assertEqual((detail["op"], detail["from_program"], detail["to_program"]), ("move", "Space Science", "Third"))
        self.assertEqual(self.sink.calls, [])

    def test_a_new_pair_that_is_agreed_with_something_else_is_refused_before_any_call(self) -> None:
        # As for a new row (send_assignment_added): the new pair's record
        # already manages ANOTHER assignment, or is another person's.
        item, aid = self.moved()
        self.switch()
        other = self.rec(1, P2).managed_assignment_id
        self.assertNotIn(other, (None, aid))
        taken = AirtableSyncRecordV2(
            entity="program_role", airtable_record_id=key(1, P3), hub_id=self.rec(1).hub_id,
            base={"role_id": self.member_role, "designation": "Member"}, managed_assignment_id=other,
        )
        self.db.add(taken)
        self.db.commit()
        ada = self.rec(1).hub_id
        for hub_id, managed in ((ada, other), (ada + 100000, None)):
            taken.hub_id, taken.managed_assignment_id = hub_id, managed
            self.db.commit()
            detail = self.refused(item.id, "item_stale", CONFIRM)
            self.assertEqual(detail["side"], "hub")
            self.assertEqual(self.sink.calls, [])
            taken = self.pair_rec(1, P3)
            self.assertEqual(self.assignment(aid).source, "airtable_sync")
            self.assertEqual(self.rec(1).managed_assignment_id, aid)
        # Agreed, but with this very assignment (or none yet): not refused.
        taken.hub_id, taken.managed_assignment_id = ada, None
        self.db.commit()
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_one_update_of_the_program_bridge(self) -> None:
        pass  # survives as MoveByCreateTests.test_create_then_delete

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_the_designation_goes_in_the_same_update_when_the_role_changed(self) -> None:
        pass  # survives as test_the_new_row_carries_the_new_designation_when_the_role_changed

    def test_the_new_row_carries_the_new_designation_when_the_role_changed(self) -> None:
        self.click(role_id=self.lead_role)
        self.assertEqual(self.sink.writes(), [("POST", ROLES, [cells(1, P3, "Program Lead")]), ("DELETE", ROLES, self.old_row())])

    def test_a_changed_role_refuses_another_roles_designation(self) -> None:
        item, _aid = self.moved(self.advisor_role)
        self.switch()
        self.refused(item.id, "invalid_data", {**CONFIRM, "designation": "Senior Advisor"})
        self.assertEqual(self.sink.calls, [])
        self.answer_ok(item.id, data=CONFIRM)  # no pick needed
        self.assertEqual(self.sink.writes()[0][2][0][DESIGNATION], "Advisor")

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_a_program_bridge_in_use_is_stale(self) -> None:
        pass  # gone

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_the_hubs_own_last_text_is_accepted(self) -> None:
        pass  # gone

    def test_an_airtable_designation_change_since_the_run_is_stale(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.set_air(1, "Advisor")
        self.assertEqual(self.refused(item.id, "item_stale", CONFIRM)["side"], "airtable")
        self.assertEqual(self.sink.writes(), [])

    def test_a_hub_change_since_the_run_is_stale(self) -> None:
        item, aid = self.moved()
        self.switch()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.lead_role, scope_id=None)
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale", CONFIRM)["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_a_row_made_there_meanwhile_refuses_the_update(self) -> None:
        pass  # survives as test_a_row_there_with_another_designation_is_never_taken_over

    def test_a_row_there_with_another_designation_is_never_taken_over(self) -> None:
        # A row of the new pair that is not provably the one an earlier
        # click made: nothing is created, nothing is deleted.
        item, aid = self.moved()
        self.switch()
        self.add_row(94, R(1), P3, "Advisor")
        detail = self.refused(item.id, "item_stale", CONFIRM)
        self.assertEqual((detail["side"], detail["now"]), ("airtable", "Advisor"))
        # The UI words this one apart from "the Designation changed".
        self.assertEqual(detail["reason"], "new_row_differs")
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(self.assignment(aid).source, "airtable_sync")

    def test_two_rows_there_are_ambiguous(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.add_row(94, R(1), P3, "Member")
        self.add_row(97, R(1), P3, "Member")
        self.refused(item.id, w.AIRTABLE_RECORD_AMBIGUOUS, CONFIRM)
        self.assertEqual(self.sink.writes(), [])

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_a_failed_update_commits_nothing(self) -> None:
        pass  # survives as MoveByCreateTests.test_a_failed_create_deletes_nothing

    def test_one_way_never_accepts_it(self) -> None:
        item, _aid = self.moved()
        self.set_mode("one_way")
        self.refused(item.id, "invalid_choice", CONFIRM)


class MoveTransitTests(MoveFixture):
    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_in_transit_then_confirmed_and_adopted(self) -> None:
        pass  # survives as MoveByCreateTests.test_create_then_delete

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_in_transit_whatever_the_old_row_says(self) -> None:
        pass  # gone (the old row is deleted at the click)

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_a_half_filled_row_is_pending_and_the_old_pair_retires_quietly(self) -> None:
        pass  # gone

    def test_a_new_row_for_the_old_pair_is_a_first_link(self) -> None:
        self.click()
        self.add_row(95, R(1), P1, "Member")
        self.sync()
        self.assertEqual(self.roles_of(1, P1), [(self.member_role, "airtable_sync")])
        self.assertEqual(len(self.roles_of(1, P3)), 1)

    def test_a_simulated_move_behaves_as_before(self) -> None:
        # (Was "a simulated move behaves the same".) Nothing was sent: the
        # assignment is hand-made, the old pair keeps its base, and the
        # marker says `simulated`.
        aid, part = self.click(live=False)
        self.assertEqual((part["write"], self.sink.writes()), ("simulated", []))
        self.assertEqual(self.assignment(aid).source, "manual")
        old = self.rec(1)
        self.assertIsNotNone(old.base)
        self.assertIsNone(old.managed_assignment_id)
        self.assertEqual(old.hub_sent["move"]["to_key"], key(1, P3))
        self.assertNotIn("row_id", old.hub_sent["move"])
        entry = self.marker(aid)
        self.assertEqual((entry["outcome"], entry["kind"], entry["key"], entry["from_key"]), ("simulated", "move", key(1, P3), key(1)))
        for _ in range(2):
            run = self.sync()
            self.assertIn("airtable_writes_pending", self.pr(run))
            self.assertEqual(self.items(rid=key(1)) + self.items(rid=key(1, P3)), [])
            self.assert_not_given_back()

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_a_simulated_move_behaves_the_same(self) -> None:
        pass  # survives as test_a_simulated_move_behaves_as_before

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_a_simulated_create_and_delete_is_in_transit_too(self) -> None:
        pass  # survives as test_a_simulated_move_behaves_as_before (one way to move now)

    def test_a_simulated_move_undone_in_the_hub_is_the_pairs_row_again(self) -> None:
        aid, _part = self.click(live=False)
        rbac_assignment_service.update_assignment(self.db, aid, role_id=None, scope_id=self.scope_of(P1))
        self.db.commit()
        run = self.sync()
        self.assertEqual(len(self.logs(run, "airtable_write_superseded", key(1))), 1)
        self.assertEqual(self.roles_of(1, P1), [(self.member_role, "airtable_sync")])
        self.assertEqual((self.rec(1).managed_assignment_id, self.hub_rec(aid)), (aid, None))
        self.assertEqual(self.items(rid=key(1)), [])

    @phase6.unittest.skip(REMOVED_ADOPT_BY_ROW_ID + " (the in-transit move by update is gone: a move is a create and then a delete)")
    def test_the_moved_row_deleted_in_the_hub_in_transit(self) -> None:
        pass  # survives as tests.test_airtable_sync_two_way_settle.MoveSettleTests.test_the_moved_assignment_deleted_meanwhile_is_not_given_back (and test_the_moved_assignment_of_a_not_linked_row_deleted_meanwhile_is_not_given_back)

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_a_preview_changes_nothing(self) -> None:
        pass  # gone

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_an_unlinked_person_drops_the_move(self) -> None:
        pass  # gone

    def test_runs_make_no_sink_call(self) -> None:
        self.click()
        self.sink.calls.clear()
        for preview in (False, True):
            self.sync(preview=preview)
        self.set_mode("one_way")
        self.sync()
        self.assertEqual(self.sink.calls, [])


class MoveByCreateTests(MoveFixture):
    """A move: create the new pair's row, then delete the old one."""

    def test_create_then_delete(self) -> None:
        aid, part = self.click()
        new_row = self.air_rows(1, P3)[0]["id"]
        self.assertEqual(self.sink.writes(), [("POST", ROLES, [cells(1, P3, "Member")]), ("DELETE", ROLES, self.old_row())])
        self.assertEqual((part["write"], part["created"], part["deleted"], part["row_id"]), ("written", True, True, new_row))
        # Linked at the click: the new pair's record with the assignment
        # (still the sync's), the old pair's record retired, no marker.
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])
        new = self.rec(1, P3)
        self.assertEqual((new.managed_assignment_id, new.base["role_id"], new.base["designation"]), (aid, self.member_role, "Member"))
        self.assertEqual(new.latest_airtable[sent_markers.ROW_IDS], [new_row])
        old = self.rec(1)
        self.assertEqual((old.base, old.managed_assignment_id, old.hub_sent), (None, None, None))
        self.assertIsNone(self.hub_rec(aid))
        for _ in range(2):
            run = self.sync()
            self.assertNotIn("airtable_writes_pending", self.pr(run))
            self.assertEqual(self.items(GONE) + self.items(ADDED) + self.items(REMOVED) + self.items(MOVED), [])
            self.assert_not_given_back()
            self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])

    def test_the_click_logs_the_create_the_delete_and_the_retired_pair(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.click_logs(item.id), ["airtable_written", "airtable_written"])
        self.assertEqual([r.airtable_record_id for r in self.log_rows(item.id, "pair_retired")], [key(1)])

    @phase6.unittest.skip(REMOVED_COPY)
    def test_a_copy_that_still_shows_the_old_row_gives_nothing_back(self) -> None:
        pass  # gone

    def half(self) -> tuple[AirtableSyncItemV2, int]:
        item, aid = self.moved()
        self.switch()
        self.sink.fail["DELETE"] = 401
        detail = self.refused(item.id, "move_delete_failed", CONFIRM)
        self.assertEqual((detail["row_id"], detail["cause"]), (self.air_rows(1, P3)[0]["id"], middleware_sink.MIDDLEWARE_KEY_REFUSED))
        del self.sink.fail["DELETE"]
        return item, aid

    @phase6.unittest.skip(REMOVED_ADOPT)
    def test_a_failed_delete_rolls_back_but_keeps_the_row_id(self) -> None:
        pass  # survives as test_a_failed_delete_rolls_back_and_remembers_no_row_id

    def test_a_failed_delete_rolls_back_and_remembers_no_row_id(self) -> None:
        item, aid = self.half()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.rec(1).managed_assignment_id, aid)
        self.assertIsNone(self.hub_rec(aid))  # the middleware answered the create: no marker
        self.assertIsNone(self.pair_rec(1, P3))
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id).count(), 0)
        self.assertEqual((len(self.air_rows(1, P1)), len(self.air_rows(1, P3))), (1, 1))  # both rows are in Airtable

    def assert_retry(self, item: AirtableSyncItemV2, aid: int) -> None:
        self.sink.calls.clear()
        new_row = self.air_rows(1, P3)[0]["id"]
        out = self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.sink.writes(), [("DELETE", ROLES, self.old_row())])  # never a second create
        part = out["outcome"]["airtable"]
        self.assertEqual((part["created"], part["deleted"], part["row_id"]), (False, True, new_row))
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_the_retry_finds_the_row_by_its_bridges(self) -> None:
        pass  # survives as test_the_retry_finds_the_row_by_its_pair

    def test_the_retry_finds_the_row_by_its_pair(self) -> None:
        item, aid = self.half()
        self.assert_retry(item, aid)

    @phase6.unittest.skip(REMOVED_BRIDGE)
    def test_the_retry_finds_the_row_by_hub_sent_when_the_bridges_are_cleared(self) -> None:
        pass  # gone

    def test_a_failed_create_deletes_nothing(self) -> None:
        item, aid = self.moved()
        self.switch()
        self.sink.fail["POST"] = 422
        self.refused(item.id, "invalid_value", CONFIRM)
        self.assertEqual([c[0] for c in self.sink.writes()], ["POST"])
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(len(self.air_rows(1, P1)), 1)

    def test_a_create_whose_answer_never_came_deletes_nothing_and_leaves_its_marker(self) -> None:
        item, aid = self.moved()
        self.switch()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN, CONFIRM)
        self.sink.fail.clear()
        self.assertEqual([c[0] for c in self.sink.writes()], ["POST"])  # the old row is NOT deleted
        self.assertEqual(len(self.air_rows(1, P1)), 1)
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertEqual((self.assignment(aid).source, self.rec(1).managed_assignment_id), ("airtable_sync", aid))
        entry = self.marker(aid)
        self.assertEqual(
            (entry["outcome"], entry["cause"], entry["kind"], entry["key"], entry["from_key"]),
            ("unknown", "timeout", "move", key(1, P3), key(1)),
        )
        self.assertEqual(self.click_logs(item.id), [sent_markers.ACTION_OUTCOME_UNKNOWN])
        # Never sent again by itself.
        self.assertEqual(self.refused(item.id, "item_stale", CONFIRM)["reason"], "already_sent")
        self.assertEqual(len(self.creates()), 1)

    def test_a_new_row_that_is_not_linkable_retires_the_old_pair_and_leaves_an_unknown_marker(self) -> None:
        item, aid = self.moved()
        self.switch()
        self.sink.created_record_id = OTHER_ID
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual([c[0] for c in self.sink.writes()], ["POST", "DELETE"])
        entry = self.marker(aid)
        self.assertEqual((entry["outcome"], entry["cause"], entry["kind"]), ("unknown", sent_markers.CAUSE_NOT_LINKED, "move"))
        self.assertEqual(self.assignment(aid).source, "manual")
        self.assertIsNone(self.pair_rec(1, P3))
        self.assertEqual((self.rec(1).base, self.rec(1).managed_assignment_id), (None, None))

    def test_a_delete_that_finds_the_old_row_changed_fails_the_move(self) -> None:
        item, aid = self.moved()
        self.switch()
        state = {"posted": False, "reads": 0}

        def on_write() -> None:
            state["posted"] = True

        def on_get(entity: str, n: int) -> None:
            if entity == ROLES and state["posted"]:
                state["reads"] += 1
                if state["reads"] == 2:  # 1: the new row read back; 2: the sink's own read before the delete
                    self.set_air(1, "Advisor")

        self.sink.on_write = on_write
        self.sink.on_get = on_get
        detail = self.refused(item.id, "move_delete_failed", CONFIRM)
        self.assertEqual(detail["cause"], "item_stale")
        self.assertEqual([c[0] for c in self.sink.writes()], ["POST"])
        self.assertEqual(len(self.air_rows(1, P1)), 1)

    def test_the_old_row_already_gone_at_the_retry(self) -> None:
        item, aid = self.half()
        self.drop_row("recAPIr1")
        self.sink.calls.clear()
        out = self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(out["outcome"]["airtable"]["deleted"], False)
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)

    @phase6.unittest.skip(REMOVED_MOVE_UPDATE)
    def test_the_retry_is_still_offered_after_a_run_and_whatever_the_setting(self) -> None:
        pass  # survives as test_never_retried_the_old_row_becomes_a_removal (no row id is kept: a run finishes it)

    def test_never_retried_the_old_row_becomes_a_removal(self) -> None:
        _item, aid = self.half()
        self.sync()
        self.sync()
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)
        self.assertEqual(self.open_kinds(1, P1), [REMOVED])
        self.assertEqual(self.roles_of(1, P1), [])
        self.assertEqual(self.items(MOVED), [])
        # ... and its Accept Hub finishes the move: the old row is deleted.
        self.sink.calls.clear()
        self.answer_ok(self.item(REMOVED, key(1)).id, data={"confirm_delete": True})
        self.assertEqual(self.sink.writes(), [("DELETE", ROLES, self.old_row())])
        self.assertEqual(self.air_rows(1, P1), [])


class MovedConflictTests(MoveFixture):
    """Owner, 2026-11-24: in 2-way a conflict whose Hub row moved offers the move."""

    def conflict(self) -> tuple[AirtableSyncItemV2, int]:
        self.ready()
        aid = self.rec(1).managed_assignment_id
        rbac_assignment_service.update_assignment(self.db, aid, role_id=None, scope_id=self.scope_of(P3))
        self.db.commit()
        self.set_air(1, "Program Lead")
        self.sync()
        self.sink.calls.clear()
        return self.item(CONFLICT, key(1)), aid

    def test_accept_hub_moves_the_row_with_the_hubs_designation(self) -> None:
        item, aid = self.conflict()
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current", "accept_hub"])
        self.switch()
        self.refused(item.id, "confirm_needed")
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.sink.writes(), [("POST", ROLES, [cells(1, P3, "Member")]), ("DELETE", ROLES, self.old_row())])
        # The old pair's row is deleted: its record is retired, not agreed
        # on Airtable's last value.
        self.assertEqual((self.rec(1).base, self.rec(1).managed_assignment_id), (None, None))
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])
        self.sync()
        self.assertEqual(self.items(rid=key(1)) + self.items(rid=key(1, P3)), [])
        self.assert_not_given_back()
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])

    def test_a_simulated_accept_hub_moves_the_base_as_keep_current(self) -> None:
        item, aid = self.conflict()
        self.answer_ok(item.id, data=CONFIRM)  # switch off
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(self.base_role(1), self.lead_role)  # Rule 1: Airtable's current pair

    def test_one_way_offers_no_move(self) -> None:
        item, _aid = self.conflict()
        self.set_mode("one_way")
        self.sync()
        item = self.item(CONFLICT, key(1))
        self.assertNotIn("move", item.payload)
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current"])

    def test_keep_current_is_remembered_and_no_move_is_raised(self) -> None:
        item, _aid = self.conflict()
        self.answer_ok(item.id, "keep_current")
        run = self.sync()
        self.assertEqual(self.items(rid=key(1)), [])
        self.assertEqual(self.pr(run)["assignments_kept"], 1)

    def test_a_remembered_accept_hub_is_read_as_keep_current(self) -> None:
        item, aid = self.conflict()
        item.status, item.resolution = "resolved", "accept_hub"
        self.db.commit()
        self.switch()
        run = self.sync()
        self.assertEqual(self.sink.calls, [])
        self.assertEqual(self.base_role(1), self.lead_role)
        self.assertEqual(len(self.logs(run, "accept_hub_not_repeated", key(1))), 1)


class RememberedKindsTests(MoveFixture):
    def test_a_whole_run_with_every_remembered_accept_hub_makes_no_sink_call(self) -> None:
        self.ready()
        self.switch()
        self.give_by_hand(3, self.lead_role, P2)
        self.drop_row("recAPIr1b")
        rbac_assignment_service.update_assignment(self.db, self.rec(1).managed_assignment_id, role_id=None, scope_id=self.scope_of(P3))
        self.db.commit()
        self.set_hub_role(2, self.lead_role)
        self.sync()
        kinds = {i.kind for i in self.items() if i.entity == "program_role"}
        self.assertEqual(kinds, {ADDED, GONE, MOVED, CHANGED})
        for item in [i for i in self.items() if i.entity == "program_role"]:
            item.status, item.resolution = "resolved", "accept_hub"  # answered, with nothing on its way
        self.db.commit()
        self.sink.calls.clear()
        for mode in ("two_way", "one_way", "two_way"):
            self.set_mode(mode)
            self.sync(preview=True)
            self.sync()
        self.assertEqual(self.sink.calls, [])
        self.assertEqual({i.kind for i in self.items() if i.entity == "program_role"}, {ADDED, GONE, MOVED, CHANGED})
        self.assertEqual(self.roles_of(1, P2), [(self.advisor_role, "airtable_sync")])


if __name__ == "__main__":
    phase6.unittest.main()
