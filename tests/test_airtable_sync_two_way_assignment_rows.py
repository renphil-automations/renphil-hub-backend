"""Airtable sync, 2-way phase 2W-8 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.3, §5.4, §5.7.1 (moved), §5.7.3, §5.7.4, §5.7.5, §5.8 "The bridge", §5.19,
§9 rows "Program Roles bridge", "Assignments", "Remembered answers", "Copy
rows", "`hub:` records"; D13, D18, D29; owner calls of 2026-11-24): Program
Roles ROWS sent by a click.

  - the writer: the two bridges + Designation, never the pair key; the
    duplicate check by pair AND by bridge pair; text bridges only
  - 2W-7's fix: a sent Designation is not pending once the two sides agree;
    the Hub-only kinds remember Airtable's role, not its Designation text
  - `assignment_hub_added`: every rule of the scan, one item per pair, its
    two answers, the create, pending by copy row id, adopted and confirmed
  - Accept Hub on `assignment_removed` ("put it back") and the moved
    assignment (`assignment_hub_moved`), later classes

Reuses 2W-7's fixture: the sink writes the SAME rows the fake reader serves.
`automation(row_id)` plays the colleague's automation (fills the pair key from
the bridges and clears them). Airtable is never called.
"""

from __future__ import annotations

import re

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import T_PROGRAMS, T_ROLES, T_USERS  # noqa: E402
from tests.test_airtable_sync_two_way_assignments import (  # noqa: E402
    C1,
    CHANGED,
    CONFLICT,
    P1,
    P2,
    REMOVED,
    ROLES_SCHEMA,
    AssignmentFixture,
    RolesSink,
    key,
)
from tests.test_airtable_sync_two_way_hr import R, http_error  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableDesignationMappingV2, AirtableSyncItemV2, AirtableSyncLogV2, AirtableSyncRecordV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.scope import ScopeV2  # noqa: E402
from app.services import rbac_assignment_service  # noqa: E402
from app.services.airtable_sync import airtable_writer as w, two_way  # noqa: E402
from app.services.airtable_sync.airtable_writer import AirtableWriter, FieldInfo, Locator, build_write_config  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError  # noqa: E402

ADDED = "assignment_hub_added"
EMP_BRIDGE = "Bridge Field to Original Employee Record ID"
PROG_BRIDGE = "Bridge Field to Original Program Record ID"
PAIR_FIELDS = ("Employee Record ID", "Original Program Record ID")
PALIAS = "recPROGALIAS00001"
P3 = "recPROGTHIRDPRG01"
_BRIDGE_PAIR = re.compile(
    r"^AND\(TRIM\(\{(?P<f1>[^}]+)\} & ''\) = '(?P<v1>[^']*)', TRIM\(\{(?P<f2>[^}]+)\} & ''\) = '(?P<v2>[^']*)'\)$"
)


class RowsSink(RolesSink):
    """RolesSink plus creates, the bridge-pair formula and the two bridges."""

    def __init__(self, tables: dict):
        super().__init__(tables)
        self.bridge_type = "singleLineText"
        self.created = 0

    def find(self, table, formula):
        m = _BRIDGE_PAIR.match(formula)
        if m is None:
            return super().find(table, formula)
        self.calls.append(("find", table.table_id, formula))
        hits = [
            r for r in self._rows(table)
            if (r["fields"].get(m["f1"]) or "").strip() == m["v1"] and (r["fields"].get(m["f2"]) or "").strip() == m["v2"]
        ]
        return [{"id": r["id"], "fields": dict(r["fields"])} for r in hits]

    def create(self, table, fields):
        self.calls.append(("create", table.table_id, dict(fields)))
        if "create" in self.fail:
            raise self.fail["create"]
        self.created += 1
        row = {"id": f"recNEW{self.created}", "fields": dict(fields)}
        self._rows(table).append(row)
        return {"id": row["id"], "fields": dict(fields)}

    def field_schema(self, table):
        schema = super().field_schema(table)
        if table.table_id == T_ROLES:
            schema = {**schema, **{n: FieldInfo(n, self.bridge_type) for n in (EMP_BRIDGE, PROG_BRIDGE)}}
        return schema


class RowsFixture(AssignmentFixture):
    def setUp(self) -> None:
        super().setUp()
        self.sink = RowsSink(self.tables)  # AssignmentFixture's factory reads self.sink

    def row(self, row_id: str) -> dict:
        return next(r for r in self.tables[T_ROLES]["records"] if r["id"] == row_id)["fields"]

    def drop_row(self, row_id: str) -> None:
        rows = self.tables[T_ROLES]["records"]
        rows[:] = [r for r in rows if r["id"] != row_id]

    def automation(self, row_id: str, *, program: str | None = None) -> None:
        """The colleague's automation: the links (so the pair key) follow the
        bridges, which are cleared."""
        f = self.row(row_id)
        for bridge, name in ((EMP_BRIDGE, PAIR_FIELDS[0]), (PROG_BRIDGE, PAIR_FIELDS[1])):
            value = f.pop(bridge, None)
            if value:
                f[name] = value
        if program is not None:
            f[PAIR_FIELDS[1]] = program

    def hub_rec(self, assignment_id: int) -> AirtableSyncRecordV2 | None:
        self.db.expire_all()
        return (
            self.db.query(AirtableSyncRecordV2)
            .filter_by(entity="assignment_hub", airtable_record_id=f"hub:{assignment_id}")
            .one_or_none()
        )

    def sent_row(self, assignment_id: int) -> dict | None:
        rec = self.hub_rec(assignment_id)
        return (rec.hub_sent or {}).get("row") if rec is not None else None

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
    def writer(self, live: bool = True, **settings) -> AirtableWriter:
        s = phase6.SimpleNamespace(**phase6.SETTINGS, AIRTABLE_SYNC_WRITE_PROGRAM_ROLES=live, **settings)
        return AirtableWriter(build_write_config(s), self.sink)

    def code(self, fn) -> str:
        with self.assertRaises(AirtableSyncError) as ctx:
            fn()
        return ctx.exception.code

    def test_a_create_writes_the_two_bridges_and_the_designation_never_the_pair_key(self) -> None:
        result = self.writer().create_program_role(R(1), "recPROGNEWPROGR01", "Member")
        self.assertEqual(result.status, "written")
        self.assertEqual(
            self.sink.writes(),
            [("create", T_ROLES, {"Designation": "Member", EMP_BRIDGE: R(1), PROG_BRIDGE: "recPROGNEWPROGR01"})],
        )
        for name in PAIR_FIELDS:
            self.assertNotIn(name, result.sent)

    def test_simulated_with_the_switch_off(self) -> None:
        result = self.writer(live=False).create_program_role(R(1), "recPROGNEWPROGR01", "Member")
        self.assertEqual((result.status, result.row_id, self.sink.writes()), ("simulated", None, []))

    def test_a_row_with_the_pair_key_refuses_it(self) -> None:
        self.assertEqual(self.code(lambda: self.writer().create_program_role(R(1), P1, "Member")), w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(self.sink.writes(), [])

    def test_a_row_whose_bridges_hold_the_pair_refuses_it(self) -> None:
        writer = self.writer()
        writer.create_program_role(R(1), P3, "Member")
        self.sink.calls.clear()
        self.assertEqual(self.code(lambda: writer.create_program_role(R(1), P3, "Member")), w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(self.sink.writes(), [])

    def test_ids_and_bridge_types_are_checked(self) -> None:
        self.assertEqual(self.code(lambda: self.writer().create_program_role("nope", P3, "Member")), w.INVALID_VALUE)
        self.assertEqual(self.code(lambda: self.writer().create_program_role(R(1), "nope", "Member")), w.INVALID_VALUE)
        self.assertEqual(self.sink.calls, [])
        for kind in ("multipleRecordLinks", "formula", "email"):
            self.sink.bridge_type = kind
            self.assertEqual(self.code(lambda: self.writer().create_program_role(R(1), P3, "Member")), w.FIELD_NOT_WRITABLE)
        self.assertEqual(self.sink.writes(), [])

    def test_a_designation_not_among_the_choices_is_invalid_option(self) -> None:
        self.assertEqual(self.code(lambda: self.writer().create_program_role(R(1), P3, "Chief")), w.INVALID_OPTION)
        self.assertEqual(self.sink.writes(), [])

    def test_settings(self) -> None:
        config = self.writer().config
        self.assertEqual(config.program_roles.field_name("employee_bridge"), EMP_BRIDGE)
        self.assertEqual(config.program_roles.field_name("program_bridge"), PROG_BRIDGE)
        self.assertTrue(config.move_by_update)
        config = self.writer(
            AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_EMPLOYEE_BRIDGE_FIELD="E", AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_PROGRAM_BRIDGE_FIELD="P",
            AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_MOVE_BY_UPDATE=False,
        ).config
        self.assertEqual((config.program_roles.field_name("employee_bridge"), config.program_roles.field_name("program_bridge")), ("E", "P"))
        self.assertFalse(config.move_by_update)
        self.assertEqual(
            Locator.bridge_pair(R(1), P1).formula(config.program_roles),
            f"AND(TRIM({{E}} & '') = '{R(1)}', TRIM({{P}} & '') = '{P1}')",
        )
        with self.assertRaises(AirtableSyncError):
            Locator.bridge_pair("x' , ''", P1)

    def test_the_config_defaults(self) -> None:
        from app.config import Settings

        fields = Settings.model_fields
        self.assertEqual(fields["AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_EMPLOYEE_BRIDGE_FIELD"].default, EMP_BRIDGE)
        self.assertEqual(fields["AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_PROGRAM_BRIDGE_FIELD"].default, PROG_BRIDGE)
        self.assertIs(fields["AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_MOVE_BY_UPDATE"].default, True)


# ─────────────────────────────────────────────────────────────────────────────
# 2W-7's two points
# ─────────────────────────────────────────────────────────────────────────────


class AgreedDesignationTests(RowsFixture):
    def test_a_sent_designation_is_not_pending_once_the_sides_agree_on_the_role(self) -> None:
        item = self.changed_item(role_id=self.advisor_role)
        self.answer_ok(item.id, data={"designation": "Advisor"})
        self.assertIsNotNone(self.entry(1, "designation"))
        # Airtable ends up on ANOTHER Designation of the same role.
        self.set_air(1, "Senior Advisor")
        run = self.sync()
        self.assertIsNone(self.entry(1, "designation"))
        self.assertEqual(self.base_role(1), self.advisor_role)
        self.assertNotIn("airtable_writes_pending", self.pr(run))
        self.assertNotIn("airtable_writes_confirmed", self.pr(run))
        self.assertEqual(len(self.logs(run, "airtable_write_superseded", key(1))), 1)
        # A later Hub change is asked about (the old entry would have hidden it).
        self.set_air(1, "Member")
        self.sync()
        self.set_hub_role(1, self.advisor_role)
        self.sync()
        self.assertEqual(self.item(CHANGED, key(1)).payload["hub"]["role_id"], self.advisor_role)

    def test_a_kept_entry_goes_once_the_sides_agree(self) -> None:
        self.ready()
        self.set_hub_role(1, self.advisor_role)
        self.set_air(1, "Program Lead")
        self.sync()
        self.answer_ok(self.item(CONFLICT, key(1)).id, "keep_current")
        self.assertTrue(self.entry(1, "designation")["kept"])
        self.set_air(1, "Senior Advisor")  # the Hub's role, any Designation
        self.sync()
        self.assertIsNone(self.entry(1, "designation"))


class RememberedRoleTests(RowsFixture):
    """Owner, 2026-11-24: the Hub-only kinds remember Airtable's ROLE."""

    def test_changed_stays_quiet_on_another_designation_of_the_same_role(self) -> None:
        self.ready()
        self.set_air(1, "Advisor")
        self.sync()
        self.set_hub_role(1, self.lead_role)
        self.sync()
        self.answer_ok(self.item(CHANGED, key(1)).id, "keep_hub")
        self.set_air(1, "Senior Advisor")
        run = self.sync()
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
        self.assertEqual(self.sink.writes()[0][2][PROG_BRIDGE], PALIAS)
        row_id = self.sent_row(aid)["row_id"]
        self.automation(row_id)
        self.sync()
        self.assertEqual(self.assignment(aid).source, "airtable_sync")

    def test_two_hand_made_roles_on_one_program_are_one_item(self) -> None:
        self.ready()
        a = self.give_by_hand(3, self.lead_role, P2)
        b = self.give_by_hand(3, self.advisor_role, P2)
        self.sync()
        item = self.item(ADDED, key(3, P2))
        self.assertEqual([x["assignment_id"] for x in item.payload["assignments"]], [a, b])
        self.assertEqual([x["designations"] for x in item.payload["assignments"]], [["Program Lead"], ["Advisor", "Senior Advisor"]])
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
    def test_written_creates_the_row_and_the_assignment_stays_manual(self) -> None:
        item, aid = self.added()
        self.switch()
        out = self.answer_ok(item.id)
        self.assertEqual(
            self.sink.writes(), [("create", T_ROLES, {"Designation": "Program Lead", EMP_BRIDGE: R(3), PROG_BRIDGE: P2})]
        )
        part = out["outcome"]["airtable"]
        self.assertEqual((part["write"], part["op"], part["created"], part["row_id"], part["sent"]), ("written", "create", True, "recNEW1", "Program Lead"))
        entry = self.sent_row(aid)
        self.assertEqual((entry["key"], entry["row_id"], entry["simulated"], entry["designation"]), (key(3, P2), "recNEW1", False, "Program Lead"))
        self.assertEqual(self.assignment(aid).source, "manual")  # Rule 1
        self.assertIsNone(self.pair_rec(3, P2))
        self.assertEqual(self.click_logs(item.id), ["airtable_written"])

    def test_simulated_with_the_switch_off(self) -> None:
        item, aid = self.added()
        out = self.answer_ok(item.id)
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(out["outcome"]["airtable"]["write"], "simulated")
        entry = self.sent_row(aid)
        self.assertEqual((entry["simulated"], entry["row_id"]), (True, None))
        self.assertEqual(self.click_logs(item.id), ["airtable_write_simulated"])

    def test_several_designations_need_a_pick_before_any_call(self) -> None:
        item, aid = self.added(role_id=self.advisor_role)
        self.switch()
        detail = self.refused(item.id, "pick_needed")
        self.assertEqual(detail["designations"], ["Advisor", "Senior Advisor"])
        self.refused(item.id, "invalid_data", {"designation": "Member"})
        self.assertEqual(self.sink.calls, [])
        self.answer_ok(item.id, data={"designation": "Senior Advisor"})
        self.assertEqual(self.sink.writes()[0][2]["Designation"], "Senior Advisor")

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
        self.refused(item.id, "pick_needed", {"assignment_id": b})  # then its Designation
        self.assertEqual(self.sink.calls, [])
        self.answer_ok(item.id, data={"assignment_id": b, "designation": "Advisor"})
        self.assertEqual(self.sink.writes()[0][2]["Designation"], "Advisor")
        # The other role of the pair is not listed while it is pending.
        self.sync()
        self.assertEqual(self.items(ADDED), [])
        self.automation("recNEW1")
        self.sync()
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
        self.assertEqual(self.sink.calls, [])

    def test_a_row_made_in_airtable_meanwhile_refuses_it(self) -> None:
        item, aid = self.added()
        self.switch()
        self.tables[T_ROLES]["records"].append(phase6.role_row(90, R(3), P2, "Member"))
        self.refused(item.id, w.AIRTABLE_RECORD_EXISTS)
        self.row("recAPIr90").clear()
        self.row("recAPIr90").update({EMP_BRIDGE: R(3), PROG_BRIDGE: P2})  # in transit
        self.refused(item.id, w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual((self.sink.writes(), self.hub_rec(aid)), ([], None))

    def test_a_failed_create_commits_nothing(self) -> None:
        item, aid = self.added()
        self.switch()
        self.sink.fail["create"] = http_error(422, "INVALID")
        self.refused(item.id, "airtable_write_failed")
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id).count(), 0)

    def test_a_pending_create_of_the_pair_is_stale(self) -> None:
        item, aid = self.added()
        self.switch()
        self.answer_ok(item.id)
        again = self.db.get(AirtableSyncItemV2, item.id)
        again.status, again.resolution = "open", None
        self.db.commit()
        self.refused(item.id, "item_stale")
        self.assertEqual(len(self.sink.writes()), 1)


# ─────────────────────────────────────────────────────────────────────────────
# Pending by copy row id, then adopted (§5.7.5, §5.19)
# ─────────────────────────────────────────────────────────────────────────────


class PendingRowTests(RowsFixture):
    def test_pending_then_adopted_and_confirmed(self) -> None:
        aid, row_id = self.sent()
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
            self.assertNotIn("skipped", self.pr(run))
            self.assertEqual(self.logs(run, "skipped_no_record_id"), [])
            self.assertEqual(len(self.logs(run, "airtable_write_pending", key(3, P2))), 1)
            self.assertEqual(self.items(ADDED), [])
        self.automation(row_id)
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertNotIn("airtable_writes_pending", self.pr(run))
        self.assertEqual(self.pr(run)["adopted"], 1)
        self.assertEqual(len(self.logs(run, "airtable_write_confirmed", key(3, P2))), 1)
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        rec = self.rec(3, P2)
        self.assertEqual((rec.managed_assignment_id, rec.base["role_id"], rec.base["designation"]), (aid, self.lead_role, "Program Lead"))
        # An ordinary synced pair from here.
        run = self.sync()
        self.assertEqual(self.items(rid=key(3, P2)), [])
        self.assertNotIn("airtable_writes_confirmed", self.pr(run))

    def test_a_half_filled_pair_key_is_still_pending(self) -> None:
        aid, row_id = self.sent()
        self.row(row_id)["Employee Record ID"] = R(3)
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertNotIn("skipped", self.pr(run))
        self.assertIsNotNone(self.hub_rec(aid))

    def test_a_row_the_hub_did_not_send_is_still_skipped(self) -> None:
        self.ready()
        self.tables[T_ROLES]["records"].append({"id": "recOTHER", "fields": {"Designation": "Member"}})
        run = self.sync()
        self.assertEqual(self.pr(run)["skipped"], 1)
        self.assertNotIn("airtable_writes_pending", self.pr(run))

    def test_one_way_runs_keep_it_pending_and_adopt_it(self) -> None:
        aid, row_id = self.sent()
        self.set_mode("one_way")
        self.assertEqual(self.pr(self.sync())["airtable_writes_pending"], 1)
        self.automation(row_id)
        self.assertEqual(self.pr(self.sync())["airtable_writes_confirmed"], 1)
        self.assertEqual(self.assignment(aid).source, "airtable_sync")

    def test_a_preview_changes_nothing(self) -> None:
        aid, row_id = self.sent()
        self.assertEqual(self.pr(self.sync(preview=True))["airtable_writes_pending"], 1)
        self.automation(row_id)
        run = self.sync(preview=True)
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertIsNotNone(self.hub_rec(aid))
        self.assertEqual(self.assignment(aid).source, "manual")
        self.assertIsNone(self.pair_rec(3, P2))

    def test_a_role_changed_meanwhile_is_adopted_by_row_id_and_asked_about(self) -> None:
        aid, row_id = self.sent()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.assertEqual(self.pr(self.sync())["airtable_writes_pending"], 1)
        self.automation(row_id)
        self.sync()
        # THAT assignment (not a second one beside it), its role kept.
        self.assertEqual(self.roles_of(3, P2), [(self.advisor_role, "airtable_sync")])
        self.assertEqual(self.rec(3, P2).managed_assignment_id, aid)
        self.assertEqual(self.rec(3, P2).base["role_id"], self.lead_role)  # Rule 1
        self.item(CHANGED, key(3, P2))

    def test_a_designation_changed_in_airtable_meanwhile_never_replaces_the_hub_role(self) -> None:
        aid, row_id = self.sent()
        self.automation(row_id)
        self.row(row_id)["Designation"] = "Member"
        self.sync()
        self.assertEqual(self.roles_of(3, P2), [(self.lead_role, "airtable_sync")])
        self.item(CHANGED, key(3, P2))

    def test_the_assignment_deleted_meanwhile_is_not_given_back(self) -> None:
        aid, row_id = self.sent()
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.assertEqual(self.pr(self.sync())["airtable_writes_pending"], 1)
        self.automation(row_id)
        self.sync()
        self.assertEqual(self.roles_of(3, P2), [])
        self.assertEqual(self.open_kinds(3, P2), [REMOVED])
        self.assertIsNone(self.hub_rec(aid))

    def test_deleted_meanwhile_but_held_otherwise_adopts_the_identical_row(self) -> None:
        aid, row_id = self.sent()
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        other = self.give_by_hand(3, self.lead_role, P2)
        self.automation(row_id)
        self.sync()
        self.assertEqual(self.assignment(other).source, "airtable_sync")
        self.assertEqual(self.rec(3, P2).managed_assignment_id, other)

    def test_another_pair_than_sent_is_superseded_and_listed_again(self) -> None:
        aid, row_id = self.sent()
        self.automation(row_id, program=P1)
        self.drop_row("recAPIr3")  # Cy's own row on P1, so the pair isn't there twice
        run = self.sync()
        self.assertEqual(len(self.logs(run, "airtable_write_superseded", key(3, P2))), 1)
        self.assertIsNone(self.hub_rec(aid))
        self.assertNotIn("airtable_writes_confirmed", self.pr(run))
        self.assertEqual(self.assignment(aid).source, "manual")
        self.item(ADDED, key(3, P2))  # the remembered Accept Hub is spent
        self.assertEqual(len(self.logs(run, "accept_hub_spent", key(3, P2))), 1)

    def test_the_row_gone_again_stays_pending(self) -> None:
        aid, row_id = self.sent()
        self.drop_row(row_id)
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertEqual(self.logs(run, "airtable_write_pending", key(3, P2))[0].old_value, "row_not_seen")
        self.assertEqual(self.items(ADDED), [])
        self.assertIsNotNone(self.hub_rec(aid))

    def test_a_simulated_create_is_pending_until_the_assignment_changes(self) -> None:
        aid, _row = self.sent(live=False)
        self.assertEqual(self.pr(self.sync())["airtable_writes_pending"], 1)
        self.assertEqual(self.items(ADDED), [])
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        run = self.sync()
        self.assertNotIn("airtable_writes_pending", self.pr(run))
        self.assertIsNone(self.hub_rec(aid))
        self.item(ADDED, key(3, P2))

    def test_a_simulated_create_whose_pair_appears_by_itself(self) -> None:
        aid, _row = self.sent(live=False)
        self.tables[T_ROLES]["records"].append(phase6.role_row(91, R(3), P2, "Program Lead"))
        run = self.sync()
        self.assertNotIn("airtable_writes_confirmed", self.pr(run))
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(self.assignment(aid).source, "airtable_sync")  # the plain first link (A4)

    def test_a_simulated_create_of_a_deleted_assignment_is_dropped(self) -> None:
        aid, _row = self.sent(live=False)
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.sync()
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(self.items(ADDED), [])

    def test_a_held_person_waits_and_the_entry_stays(self) -> None:
        aid, row_id = self.sent()
        self.edit_user(self.user_id(3), first_name="Cyrus")
        self.air_user(3)["First Name"] = "Cyan"
        self.automation(row_id)
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertEqual(self.assignment(aid).source, "manual")
        self.answer_fields(R(3), "keep_current")
        self.sync()
        self.assertEqual(self.assignment(aid).source, "airtable_sync")

    def test_a_moved_assignment_in_transit_is_not_listed_on_the_new_program(self) -> None:
        self.tables[T_PROGRAMS]["records"].append({"id": "recAPIp3", "fields": {"Name": "Third", "Record ID": P3, "Cluster Record Id": C1}})
        aid, _row_id = self.sent()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=None, scope_id=self.scope_of(P3))
        self.db.commit()
        self.sync()
        self.assertEqual(self.items(ADDED), [])

    def test_the_last_row_created_never_reaches_the_deleted_check(self) -> None:
        aid, _row_id = self.sent()
        run = self.sync()
        self.assertEqual(self.items("assignment_removed"), [])
        self.assertNotIn("retired", self.pr(run))
        self.assertIsNotNone(self.hub_rec(aid))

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
        self.assertEqual(self.sink.writes(), [("create", T_ROLES, {"Designation": "Advisor", EMP_BRIDGE: R(1), PROG_BRIDGE: P2})])
        self.assertEqual(out["outcome"]["airtable"]["put_back"], True)
        rec = self.rec(1, P2)
        self.assertEqual((rec.base, rec.managed_assignment_id), (base, managed))
        self.assertEqual(rec.hub_sent["row"]["row_id"], "recNEW1")
        self.assertEqual(self.roles_of(1, P2), [(self.advisor_role, "airtable_sync")])
        self.assertEqual(self.click_logs(item.id), ["airtable_written"])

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
        self.assertEqual(self.sink.writes()[0][2]["Designation"], "Program Lead")

    def test_a_changed_role_with_several_designations_needs_a_pick(self) -> None:
        self.ready()
        rec = self.rec(1)  # Space Science, Member
        rbac_assignment_service.update_assignment(self.db, rec.managed_assignment_id, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.drop_row("recAPIr1")
        self.sync()
        item = self.item(GONE, key(1))
        self.sink.calls.clear()
        self.switch()
        self.refused(item.id, "pick_needed")
        self.assertEqual(self.sink.calls, [])
        self.answer_ok(item.id, data={"designation": "Senior Advisor"})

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
        self.tables[T_ROLES]["records"].append(phase6.role_row(92, R(1), P2, "Advisor"))
        self.refused(item.id, w.AIRTABLE_RECORD_EXISTS)
        self.assertIsNone(self.rec(1, P2).hub_sent)

    def test_while_pending_nothing_is_asked_retired_or_removed(self) -> None:
        aid, row_id = self.put_back()
        for mode in ("two_way", "one_way", "two_way"):
            self.set_mode(mode)
            run = self.sync()
            self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
            self.assertEqual(self.items(rid=key(1, P2)), [])
            for word in ("retired", "removed", "kept_manual", "skipped"):
                self.assertNotIn(word, self.pr(run))
            self.assertEqual(self.rec(1, P2).managed_assignment_id, aid)
            self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.automation(row_id)
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertNotIn("adopted", self.pr(run))  # unchanged: the record was kept
        self.assertIsNone((self.rec(1, P2).hub_sent or {}).get("row"))
        self.assertEqual(self.items(rid=key(1, P2)), [])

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
        rec = self.rec(1, P2)
        rec.hub_sent = None  # the entry gone (2W-9A's "Stop waiting"), same fingerprint
        self.db.commit()
        for mode in ("one_way", "two_way"):
            self.set_mode(mode)
            run = self.sync()
            self.assertEqual(self.open_kinds(1, P2), [GONE])
            self.assertNotIn("kept_manual", self.pr(run))
            self.assertNotIn("removed", self.pr(run))
            self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.sink.writes(), [])

    def test_the_row_gone_again_stays_pending(self) -> None:
        aid, row_id = self.put_back()
        self.drop_row(row_id)
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertEqual(self.items(GONE), [])
        self.assertEqual(self.assignment(aid).source, "airtable_sync")

    def test_another_pair_than_sent_asks_again(self) -> None:
        aid, row_id = self.put_back()
        self.drop_row("recAPIr1")
        self.automation(row_id, program=P1)
        run = self.sync()
        self.assertEqual(len(self.logs(run, "airtable_write_superseded", key(1, P2))), 1)
        self.item(GONE, key(1, P2))

    def test_the_hub_row_removed_while_pending_is_not_given_back(self) -> None:
        aid, row_id = self.put_back()
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertNotIn("retired", self.pr(run))
        self.automation(row_id)
        self.sync()
        self.assertEqual(self.roles_of(1, P2), [])
        self.assertEqual(self.open_kinds(1, P2), [REMOVED])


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
        self.tables[T_ROLES]["records"].append(phase6.role_row(93, R(1), P2, "Advisor"))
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

    def by_update(self, on: bool) -> None:
        self.settings.AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_MOVE_BY_UPDATE = on

    def click(self, *, live: bool = True, update: bool = True, role_id: int | None = None, data: dict | None = None) -> tuple[int, dict]:
        item, aid = self.moved(role_id)
        self.switch(live)
        self.by_update(update)
        out = self.answer_ok(item.id, data={**CONFIRM, **(data or {})})
        return aid, out["outcome"]["airtable"]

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
        self.tables[T_ROLES]["records"].append(phase6.role_row(96, R(1), P3, "Chief"))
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

    def test_one_update_of_the_program_bridge(self) -> None:
        aid, part = self.click()
        self.assertEqual(self.sink.writes(), [("update", T_ROLES, "recAPIr1", {PROG_BRIDGE: P3})])
        self.assertEqual((part["write"], part["op"], part["row_id"], part["to_program"]), ("written", "move", "recAPIr1", "Third"))
        self.assertEqual(self.assignment(aid).source, "manual")  # Rule 1
        rec = self.rec(1)
        self.assertIsNotNone(rec.base)  # not retired at the click
        self.assertIsNone(rec.managed_assignment_id)
        self.assertEqual((rec.hub_sent["move"]["to_key"], rec.hub_sent["move"]["row_id"]), (key(1, P3), "recAPIr1"))
        self.assertEqual((self.sent_row(aid)["key"], self.sent_row(aid)["from_key"]), (key(1, P3), key(1)))

    def test_the_designation_goes_in_the_same_update_when_the_role_changed(self) -> None:
        self.click(role_id=self.lead_role)
        self.assertEqual(self.sink.writes(), [("update", T_ROLES, "recAPIr1", {PROG_BRIDGE: P3, "Designation": "Program Lead"})])

    def test_a_changed_role_with_several_designations_needs_a_pick(self) -> None:
        item, _aid = self.moved(self.advisor_role)
        self.switch()
        self.refused(item.id, "pick_needed", CONFIRM)
        self.assertEqual(self.sink.calls, [])
        self.answer_ok(item.id, data={**CONFIRM, "designation": "Advisor"})
        self.assertEqual(self.sink.writes()[0][3]["Designation"], "Advisor")

    def test_a_program_bridge_in_use_is_stale(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.row("recAPIr1")[PROG_BRIDGE] = P2
        detail = self.refused(item.id, "item_stale", CONFIRM)
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "bridge_in_use"))
        self.assertEqual(self.sink.writes(), [])

    def test_the_hubs_own_last_text_is_accepted(self) -> None:
        item, _aid = self.moved()
        self.switch()
        rec = self.rec(1)
        rec.hub_sent = {"program_bridge": {"text": P1}}
        self.db.commit()
        self.row("recAPIr1")[PROG_BRIDGE] = P1
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.row("recAPIr1")[PROG_BRIDGE], P3)

    def test_an_airtable_designation_change_since_the_run_is_stale(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.set_air(1, "Advisor")
        for update in (True, False):
            with self.subTest(update=update):
                self.by_update(update)
                self.assertEqual(self.refused(item.id, "item_stale", CONFIRM)["side"], "airtable")
                self.assertEqual(self.sink.writes(), [])

    def test_a_hub_change_since_the_run_is_stale(self) -> None:
        item, aid = self.moved()
        self.switch()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.lead_role, scope_id=None)
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale", CONFIRM)["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_a_row_made_there_meanwhile_refuses_the_update(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.tables[T_ROLES]["records"].append(phase6.role_row(94, R(1), P3, "Member"))
        self.refused(item.id, w.AIRTABLE_RECORD_EXISTS, CONFIRM)
        self.assertEqual(self.sink.writes(), [])

    def test_a_failed_update_commits_nothing(self) -> None:
        item, aid = self.moved()
        self.switch()
        self.sink.fail["update"] = http_error(403, "NO")
        self.refused(item.id, "airtable_token_refused", CONFIRM)
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual((self.rec(1).managed_assignment_id, self.rec(1).hub_sent, self.hub_rec(aid)), (aid, None, None))
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")

    def test_one_way_never_accepts_it(self) -> None:
        item, _aid = self.moved()
        self.set_mode("one_way")
        self.refused(item.id, "invalid_choice", CONFIRM)


class MoveTransitTests(MoveFixture):
    def test_in_transit_then_confirmed_and_adopted(self) -> None:
        aid, _part = self.click()
        for mode in ("two_way", "one_way", "two_way"):
            self.set_mode(mode)
            run = self.sync()
            self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
            self.assertEqual(self.items(rid=key(1)) + self.items(rid=key(1, P3)), [])
            self.assert_not_given_back()
            self.assertIsNotNone(self.rec(1).base)
        self.automation("recAPIr1")
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertNotIn("airtable_writes_pending", self.pr(run))
        self.assertEqual(self.items(GONE), [])
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)
        old = self.rec(1)
        self.assertEqual((old.base, old.managed_assignment_id, old.hub_sent), (None, None, None))
        self.assertIsNone(self.hub_rec(aid))
        self.sync()
        self.assertEqual(self.items(rid=key(1, P3)) + self.items(rid=key(1)), [])
        self.assert_not_given_back()

    def test_in_transit_whatever_the_old_row_says(self) -> None:
        self.click()
        self.set_air(1, "Program Lead")  # would be a conflict
        self.sync()
        self.assertEqual(self.items(rid=key(1)), [])
        self.map_designation("Skip me", None, action="dont_sync")
        self.set_air(1, "Skip me")  # would retire the pair, then give it back
        self.sync()
        self.assertIsNotNone(self.rec(1).base)
        self.set_air(1, "Member")
        self.sync()
        self.assert_not_given_back()

    def test_a_half_filled_row_is_pending_and_the_old_pair_retires_quietly(self) -> None:
        aid, _part = self.click()
        self.row("recAPIr1").pop("Original Program Record ID")
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertEqual(self.pr(run)["retired"], 1)
        self.assertEqual(self.items(GONE) + self.items(ADDED), [])
        self.assert_not_given_back()
        # A stale copy showing the old pair again gives nothing back.
        self.row("recAPIr1")["Original Program Record ID"] = P1
        self.sync()
        self.assert_not_given_back()
        self.assertEqual(self.items(rid=key(1)), [])

    def test_a_new_row_for_the_old_pair_is_a_first_link(self) -> None:
        self.click()
        self.automation("recAPIr1")
        self.tables[T_ROLES]["records"].append(phase6.role_row(95, R(1), P1, "Member"))
        self.sync()
        self.assertEqual(self.roles_of(1, P1), [(self.member_role, "airtable_sync")])
        self.assertEqual(len(self.roles_of(1, P3)), 1)

    def test_a_simulated_move_behaves_the_same(self) -> None:
        aid, part = self.click(live=False)
        self.assertEqual((part["write"], self.sink.writes()), ("simulated", []))
        self.assertEqual(self.assignment(aid).source, "manual")
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
            self.assertEqual(self.items(rid=key(1)) + self.items(rid=key(1, P3)), [])
            self.assert_not_given_back()

    def test_a_simulated_create_and_delete_is_in_transit_too(self) -> None:
        aid, part = self.click(live=False, update=False)
        self.assertEqual((part["write"], self.sink.writes()), ("simulated", []))
        for _ in range(2):
            self.sync()
            self.assertEqual(self.items(rid=key(1)) + self.items(rid=key(1, P3)), [])
            self.assert_not_given_back()

    def test_a_simulated_move_undone_in_the_hub_is_the_pairs_row_again(self) -> None:
        aid, _part = self.click(live=False)
        rbac_assignment_service.update_assignment(self.db, aid, role_id=None, scope_id=self.scope_of(P1))
        self.db.commit()
        run = self.sync()
        self.assertEqual(len(self.logs(run, "airtable_write_superseded", key(1))), 1)
        self.assertEqual(self.roles_of(1, P1), [(self.member_role, "airtable_sync")])
        self.assertEqual((self.rec(1).managed_assignment_id, self.hub_rec(aid)), (aid, None))
        self.assertEqual(self.items(rid=key(1)), [])

    def test_the_moved_row_deleted_in_the_hub_in_transit(self) -> None:
        aid, _part = self.click()
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.sync()
        self.assertEqual(self.items(rid=key(1)), [])
        self.automation("recAPIr1")
        self.sync()
        self.assertEqual(self.roles_of(1, P3), [])
        self.assertEqual(self.open_kinds(1, P3), [REMOVED])

    def test_a_preview_changes_nothing(self) -> None:
        aid, _part = self.click()
        self.assertEqual(self.pr(self.sync(preview=True))["airtable_writes_pending"], 1)
        self.automation("recAPIr1")
        run = self.sync(preview=True)
        self.assertEqual(self.logs(run, f"would_raise_{GONE}"), [])
        self.assertIsNotNone(self.hub_rec(aid))
        self.assertIsNotNone(self.rec(1).base)

    def test_an_unlinked_person_drops_the_move(self) -> None:
        self.click()
        rec = self.rec(1)
        rec.hub_id = None
        rec.base = None
        self.db.commit()
        self.db.query(AirtableSyncRecordV2).filter_by(entity="assignment_hub").delete()
        self.db.commit()
        self.sync()
        self.assertEqual(self.roles_of(1, P1), [(self.member_role, "airtable_sync")])  # a first link again

    def test_runs_make_no_sink_call(self) -> None:
        self.click()
        self.sink.calls.clear()
        for preview in (False, True):
            self.sync(preview=preview)
        self.automation("recAPIr1")
        self.sync()
        self.set_mode("one_way")
        self.sync()
        self.assertEqual(self.sink.calls, [])


class MoveByCreateTests(MoveFixture):
    """The setting off: create, then delete."""

    def test_create_then_delete(self) -> None:
        aid, part = self.click(update=False)
        self.assertEqual(
            self.sink.writes(),
            [("create", T_ROLES, {"Designation": "Member", EMP_BRIDGE: R(1), PROG_BRIDGE: P3}), ("delete", T_ROLES, "recAPIr1")],
        )
        self.assertEqual((part["created"], part["deleted"], part["row_id"]), (True, True, "recNEW1"))
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertEqual(self.items(GONE) + self.items(ADDED) + self.items(REMOVED), [])
        self.assert_not_given_back()
        self.automation("recNEW1")
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])

    def test_a_copy_that_still_shows_the_old_row_gives_nothing_back(self) -> None:
        saved = None
        self.moved()
        saved = {"id": "recAPIr1", "fields": dict(self.row("recAPIr1"))}
        item = self.item(MOVED, key(1))
        self.switch()
        self.by_update(False)
        self.answer_ok(item.id, data=CONFIRM)
        self.tables[T_ROLES]["records"].append(saved)
        self.sync()
        self.assertEqual(self.items(rid=key(1)), [])
        self.assert_not_given_back()
        self.assertIsNotNone(self.rec(1).base)
        self.drop_row("recAPIr1")
        run = self.sync()
        self.assertEqual(self.pr(run)["retired"], 1)
        self.assertEqual(self.items(GONE), [])

    def half(self) -> tuple[AirtableSyncItemV2, int]:
        item, aid = self.moved()
        self.switch()
        self.by_update(False)
        self.sink.fail["delete"] = http_error(403, "NO")
        detail = self.refused(item.id, "move_delete_failed", CONFIRM)
        self.assertEqual((detail["row_id"], detail["cause"]), ("recNEW1", "airtable_token_refused"))
        del self.sink.fail["delete"]
        return item, aid

    def test_a_failed_delete_rolls_back_but_keeps_the_row_id(self) -> None:
        item, aid = self.half()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.rec(1).managed_assignment_id, aid)
        self.assertEqual((self.sent_row(aid)["row_id"], self.sent_row(aid)["partial"]), ("recNEW1", True))
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id).count(), 0)

    def assert_retry(self, item: AirtableSyncItemV2, aid: int) -> None:
        self.sink.calls.clear()
        out = self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.sink.writes(), [("delete", T_ROLES, "recAPIr1")])  # never a second create
        part = out["outcome"]["airtable"]
        self.assertEqual((part["created"], part["deleted"], part["row_id"]), (False, True, "recNEW1"))
        self.assertNotIn("partial", self.sent_row(aid))

    def test_the_retry_finds_the_row_by_its_bridges(self) -> None:
        item, aid = self.half()
        rec = self.hub_rec(aid)
        self.db.delete(rec)
        self.db.commit()
        self.assert_retry(item, aid)

    def test_the_retry_finds_the_row_by_its_pair(self) -> None:
        item, aid = self.half()
        self.db.delete(self.hub_rec(aid))
        self.db.commit()
        self.automation("recNEW1")
        self.assert_retry(item, aid)

    def test_the_retry_finds_the_row_by_hub_sent_when_the_bridges_are_cleared(self) -> None:
        item, aid = self.half()
        for bridge in (EMP_BRIDGE, PROG_BRIDGE):
            self.row("recNEW1").pop(bridge)
        self.assert_retry(item, aid)

    def test_the_retry_is_still_offered_after_a_run_and_whatever_the_setting(self) -> None:
        item, aid = self.half()
        run = self.sync()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.assertEqual(self.item(MOVED, key(1)).id, item.id)
        self.by_update(True)
        self.assert_retry(item, aid)

    def test_never_retried_the_old_row_becomes_a_removal(self) -> None:
        _item, aid = self.half()
        self.automation("recNEW1")
        self.sync()
        self.sync()
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)
        self.assertEqual(self.open_kinds(1, P1), [REMOVED])
        self.assertEqual(self.roles_of(1, P1), [])

    def test_a_failed_create_deletes_nothing(self) -> None:
        item, aid = self.moved()
        self.switch()
        self.by_update(False)
        self.sink.fail["create"] = http_error(422, "NO")
        self.refused(item.id, "airtable_write_failed", CONFIRM)
        self.assertEqual([c[0] for c in self.sink.writes()], ["create"])
        self.assertIsNone(self.hub_rec(aid))

    def test_the_old_row_already_gone_at_the_retry(self) -> None:
        item, aid = self.half()
        self.drop_row("recAPIr1")
        self.sink.calls.clear()
        out = self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(out["outcome"]["airtable"]["deleted"], False)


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
        self.assertEqual(self.sink.writes(), [("update", T_ROLES, "recAPIr1", {PROG_BRIDGE: P3, "Designation": "Member"})])
        self.assertEqual(self.base_role(1), self.lead_role)  # Rule 1: Airtable's current pair
        self.sync()
        self.assertEqual(self.items(rid=key(1)), [])
        self.assert_not_given_back()
        self.automation("recAPIr1")
        self.sync()
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])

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
