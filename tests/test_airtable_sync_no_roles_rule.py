"""Airtable sync: when `no_program_roles` is raised (AI Docs/
plan_airtable_middleware_2026-12-10.md §3.6, MW46; 1-way and 2-way).

  - not raised when the Hub user the person is (linked) or would be (a clean
    match) already holds ANY assignment, whoever gave it; someone who holds
    nothing, or has no Hub user yet, is still asked
  - Skip, not linked yet: the remembered Skip keeps holding the same rows,
    changed "Don't sync" rows ask again
  - Skip, already linked: no longer holds once the person holds something
  - the NEWEST answer counts, whatever rows it was given for
    (`ItemBook.latest_answer`)
  - an item still open from before the rule closes by itself

Fixtures are imported, not copied: phase 4's (the Users step alone, 1-way)
for the people not linked yet, 2W-8's (every step, the in-memory middleware)
where a role has to reach Airtable. Airtable is never called.
"""

from __future__ import annotations

# First: phase 6 (through 2W-8) sets the test environment before importing the app.
from tests.test_airtable_sync_two_way_assignment_rows import ADDED, P1, P2, ROLES, RowsFixture, cells, key  # isort: skip
from tests import test_airtable_sync_phase4 as phase4  # noqa: E402
from tests import test_airtable_sync_phase6 as phase6  # noqa: E402
from tests.test_airtable_sync_two_way_hr import R  # noqa: E402

import json  # noqa: E402
from datetime import date, datetime, timezone  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest import mock  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.services import rbac_assignment_service  # noqa: E402
from app.services.airtable_sync import users_step  # noqa: E402
from app.services.airtable_sync.items import ItemBook, fingerprint  # noqa: E402

NO_ROLES = "no_program_roles"
REMOVED_IN_AIRTABLE = "assignment_removed"


def held(test, run) -> set[str]:
    """The people the Users step held in this run."""
    test.db.expire_all()
    rows = test.db.query(AirtableSyncLogV2.airtable_record_id).filter_by(run_id=run.id, entity="user", action="held")
    return {rid for (rid,) in rows}


# ─────────────────────────────────────────────────────────────────────────────
# ItemBook.latest_answer
# ─────────────────────────────────────────────────────────────────────────────


class LatestAnswerTests(phase4.SyncFixture):
    def answered(self, resolution: str | None, rows: list, *, rid: str = "recU10", kind: str = NO_ROLES, status: str = "resolved", entity: str = "user") -> int:
        item = AirtableSyncItemV2(
            entity=entity, airtable_record_id=rid, kind=kind, field="", payload={},
            fingerprint=fingerprint(kind, {"dont_sync_rows": rows}), status=status, resolution=resolution,
        )
        self.db.add(item)
        self.db.commit()
        return item.id

    def latest(self, rid: str = "recU10") -> str | None:
        return ItemBook(SimpleNamespace(db=self.db), "user").latest_answer(rid, NO_ROLES)

    def test_no_answer(self) -> None:
        self.assertIsNone(self.latest())
        self.answered(None, [], status="open")
        self.assertIsNone(self.latest())

    def test_one_answer(self) -> None:
        self.answered("skip", [])
        self.assertEqual(self.latest(), "skip")

    def test_the_newer_of_two_answers_wins_whatever_its_rows(self) -> None:
        self.answered("skip", [])
        self.answered("assign_default", [[phase4.P1, "Advisor"]])
        self.assertEqual(self.latest(), "assign_default")
        self.answered("skip", [[phase4.P2, "Advisor"]])
        self.assertEqual(self.latest(), "skip")

    def test_the_same_rows_answered_again(self) -> None:
        self.answered("skip", [])
        self.answered("assign_default", [])
        self.assertEqual(self.latest(), "assign_default")

    def test_an_auto_closed_item_is_not_an_answer(self) -> None:
        self.answered("auto_closed", [])
        self.assertIsNone(self.latest())
        self.answered("skip", [[phase4.P1, "Advisor"]])
        self.answered("auto_closed", [])
        self.assertEqual(self.latest(), "skip")

    def test_a_superseded_item_is_not_an_answer(self) -> None:
        self.answered(None, [], status="superseded")
        self.assertIsNone(self.latest())

    def test_only_this_person_kind_and_entity(self) -> None:
        self.answered("skip", [], rid="recU11")
        self.answered("skip", [], kind="possible_match")
        self.answered("skip", [], entity="program_role")
        self.assertIsNone(self.latest())
        self.assertEqual(self.latest("recU11"), "skip")


# ─────────────────────────────────────────────────────────────────────────────
# 1-way, the Users step alone (phase 4's people)
# ─────────────────────────────────────────────────────────────────────────────


class UsersFixture(phase4.SyncFixture):
    """Phase 4's people: Ada (recU1) matches a Hub row by email, Bo (recU2)
    matches one with other values, Ivy (recU10) has no Program Roles row, Jo
    (recU11) only a "Don't sync" one; neither Ivy nor Jo has a Hub row."""

    def drop_rows(self, n: int) -> None:
        rows = self.tables[phase4.T_ROLES]["records"]
        rows[:] = [r for r in rows if r["fields"]["Employee Record ID"] != f"recU{n}"]

    def add_row(self, n: int, program: str = phase4.P1, designation: str = "Member") -> None:
        count = len(self.tables[phase4.T_ROLES]["records"])
        self.tables[phase4.T_ROLES]["records"].append(phase4.role_row(100 + count, f"recU{n}", program, designation))

    def give(self, user_id: int, role_id: int, scope_id: int, source: str = "manual") -> None:
        self.db.add(RoleAssignmentV2(user_id=user_id, role_id=role_id, scope_id=scope_id, source=source, created_at=phase4._now()))
        self.db.commit()

    def give_default(self, user_id: int) -> None:
        self.give(user_id, self.user_role.id, self.hub_scope, "default")

    def signs_in(self, name: str, email: str) -> int:
        """A Hub row made by a first sign-in: it holds the default pair."""
        user_id = self.add_user(name, email)
        self.get_user(user_id).has_signed_in = True
        self.db.commit()
        self.give_default(user_id)
        return user_id

    def skip(self, rid: str) -> AirtableSyncItemV2:
        item = self.item(NO_ROLES, rid)
        self.resolved_ok(item.id, "skip")
        return item

    def old_run(self):
        """A run with the rule as it was: asked whatever the person holds."""
        with mock.patch.object(users_step._UsersStep, "_asks_about_roles", lambda *_args: True):
            return self.run_sync()

    def assert_out(self, run, rid: str, user_id: int | None = None) -> None:
        """Held quietly: no open item, not linked or created."""
        self.assertIn(rid, held(self, run))
        self.assertEqual(self.items(rid=rid), [])
        self.assertIsNone(self.user_by_rid(rid))
        if user_id is not None:
            self.assertIsNone(self.get_user(user_id).airtable_record_id)

    def assert_synced(self, run, rid: str, user_id: int | None = None) -> None:
        self.assertNotIn(rid, held(self, run))
        self.assertEqual(self.items(rid=rid), [])
        user = self.user_by_rid(rid)
        self.assertIsNotNone(user)
        if user_id is not None:
            self.assertEqual(user.id, user_id)


class HoldsSomethingTests(UsersFixture):
    def linked_without_being_asked(self, source: str, role_id: int, scope_id: int) -> None:
        self.drop_rows(1)
        self.give(self.ada, role_id, scope_id, source)
        before = self.assignments(self.ada)
        run = self.run_sync()
        self.assert_synced(run, "recU1", self.ada)
        self.assertEqual(self.items(NO_ROLES, status=None, rid="recU1"), [])
        self.assertEqual(self.assignments(self.ada), before)  # nothing given
        self.assertIsNone(self.record("recU1").managed_assignment_id)
        self.assert_synced(self.run_sync(), "recU1", self.ada)

    def test_a_matched_person_holding_the_default_pair_is_linked_without_being_asked(self) -> None:
        self.linked_without_being_asked("default", self.user_role.id, self.hub_scope)

    def test_a_matched_person_holding_a_role_given_by_hand_is_linked_without_being_asked(self) -> None:
        self.linked_without_being_asked("manual", self.member_role.id, self.studio)

    def test_a_matched_person_holding_a_role_from_the_sync_is_linked_without_being_asked(self) -> None:
        self.linked_without_being_asked("airtable_sync", self.member_role.id, self.studio)

    def test_a_linked_person_holding_something_is_not_asked(self) -> None:
        self.run_sync()  # Ada linked
        self.drop_rows(1)
        self.give(self.ada, self.member_role.id, self.studio)
        run = self.run_sync()
        self.assert_synced(run, "recU1", self.ada)
        self.assertEqual(self.items(NO_ROLES, status=None, rid="recU1"), [])

    def test_a_preview_does_not_ask_either(self) -> None:
        self.drop_rows(1)
        self.give_default(self.ada)
        run = self.run_sync(preview=True)
        asked = {l.airtable_record_id for l in self.logs(run, f"would_raise_{NO_ROLES}")}
        self.assertEqual(asked, {"recU10", "recU11"})
        self.assertNotIn("recU1", held(self, run))


class HoldsNothingTests(UsersFixture):
    def test_a_linked_person_holding_nothing_is_still_asked(self) -> None:
        self.run_sync()
        self.assertEqual(self.user_by_rid("recU1").id, self.ada)
        self.assertEqual(self.assignments(self.ada), set())
        self.drop_rows(1)
        run = self.run_sync()
        item = self.item(NO_ROLES, "recU1")
        self.assertEqual((item.hub_id, item.payload["choices"]), (self.ada, ["assign_default", "skip"]))
        self.assertIn("recU1", held(self, run))

    def test_a_matched_person_holding_nothing_is_still_asked(self) -> None:
        self.drop_rows(1)
        run = self.run_sync()
        self.assertEqual(self.item(NO_ROLES, "recU1").hub_id, self.ada)
        self.assertIn("recU1", held(self, run))
        self.assertIsNone(self.get_user(self.ada).airtable_record_id)

    def test_a_person_with_no_hub_user_is_still_asked(self) -> None:
        run = self.run_sync()
        self.assertIsNone(self.item(NO_ROLES, "recU10").hub_id)
        self.assertIn("recU10", held(self, run))
        self.assertIsNone(self.user_by_rid("recU10"))

    def test_the_holdings_of_someone_else_do_not_count(self) -> None:
        # Di matches a Hub row by name only (`possible_match`): not a clean
        # match, so what that row holds says nothing about her.
        self.drop_rows(4)
        self.give_default(self.di)
        self.run_sync()
        self.assertIsNone(self.item(NO_ROLES, "recU4").hub_id)


class SkippedNotLinkedTests(UsersFixture):
    """Ivy and Jo, skipped while they had no Hub row."""

    def setUp(self) -> None:
        super().setUp()
        self.run_sync()
        self.ivy_skip = self.skip("recU10")
        self.jo_skip = self.skip("recU11")

    def test_stays_out_over_several_runs(self) -> None:
        for _ in range(3):
            run = self.run_sync()
            self.assert_out(run, "recU10")
            self.assert_out(run, "recU11")
            self.assertEqual(run.summary["steps"]["users"]["items_remembered"], 2)
            self.assertEqual(self.db.get(AirtableSyncItemV2, self.ivy_skip.id).last_run_id, run.id)

    def test_stays_out_in_a_preview(self) -> None:
        run = self.run_sync(preview=True)
        would = {l.airtable_record_id: l.old_value for l in self.logs(run, f"would_raise_{NO_ROLES}")}
        self.assertEqual(would, {"recU10": "remembered", "recU11": "remembered"})
        self.assert_out(run, "recU10")

    def test_stays_out_after_signing_in_later(self) -> None:
        ivy = self.signs_in("Ivy", "ivy@renphil.org")
        for _ in range(2):
            self.assert_out(self.run_sync(), "recU10", ivy)
        run = self.run_sync(preview=True)
        would = {l.airtable_record_id: l.old_value for l in self.logs(run, f"would_raise_{NO_ROLES}")}
        self.assertEqual(would["recU10"], "remembered")
        self.assert_out(run, "recU10", ivy)
        self.assertEqual(self.assignments(ivy), {(self.user_role.id, self.hub_scope, "default")})

    def test_stays_out_after_being_given_a_role_by_hand(self) -> None:
        ivy = self.signs_in("Ivy", "ivy@renphil.org")
        self.give(ivy, self.member_role.id, self.studio)
        self.assert_out(self.run_sync(), "recU10", ivy)

    def test_stays_out_when_another_of_their_items_is_answered(self) -> None:
        # Bo: matched to a Hub row with other values (two first-link
        # conflicts), no Program Roles row, skipped while holding nothing.
        self.drop_rows(2)
        self.run_sync()
        self.skip("recU2")
        self.give_default(self.bo)  # he signs in
        self.answer_fields("recU2", "keep_current")
        self.assertIsNone(self.get_user(self.bo).airtable_record_id)
        run = self.run_sync()
        self.assert_out(run, "recU2", self.bo)
        (row,) = [l for l in self.logs(run, "held") if l.airtable_record_id == "recU2"]
        self.assertEqual(json.loads(row.new_value), [NO_ROLES])  # the Skip alone

    def test_changed_dont_sync_rows_ask_again(self) -> None:
        self.add_row(11, phase4.P2, "Advisor")
        run = self.run_sync()
        item = self.item(NO_ROLES, "recU11")
        self.assertNotEqual(item.id, self.jo_skip.id)
        self.assertEqual(item.payload["dont_sync_rows"], [[phase4.P1, "Advisor"], [phase4.P2, "Advisor"]])
        self.assertIn("recU11", held(self, run))
        self.assert_out(run, "recU10")  # Ivy's rows did not change

    def test_changed_dont_sync_rows_ask_again_after_signing_in(self) -> None:
        jo = self.signs_in("Jo", "jo@renphil.org")
        self.assert_out(self.run_sync(), "recU11", jo)
        self.add_row(11, phase4.P2, "Advisor")
        run = self.run_sync()
        item = self.item(NO_ROLES, "recU11")
        self.assertEqual((item.hub_id, item.payload["hub_user"]["user_id"]), (jo, jo))
        self.assertIn("recU11", held(self, run))
        self.assertIsNone(self.get_user(jo).airtable_record_id)

    def test_a_first_dont_sync_row_asks_again(self) -> None:
        self.add_row(10, phase4.P1, "Advisor")
        self.run_sync()
        self.assertEqual(self.item(NO_ROLES, "recU10").payload["dont_sync_rows"], [[phase4.P1, "Advisor"]])

    def test_a_real_program_roles_row_syncs_them(self) -> None:
        self.add_row(10)
        run = self.run_sync()
        self.assert_synced(run, "recU10")
        self.assertEqual(self.user_by_rid("recU10").work_email, "ivy@renphil.org")
        self.assert_out(run, "recU11")
        self.assertEqual(self.db.get(AirtableSyncItemV2, self.ivy_skip.id).resolution, "skip")  # the answer stays

    def test_a_real_program_roles_row_links_the_one_who_signed_in(self) -> None:
        ivy = self.signs_in("Ivy", "ivy@renphil.org")
        self.assert_out(self.run_sync(), "recU10", ivy)
        self.add_row(10)
        self.assert_synced(self.run_sync(), "recU10", ivy)
        self.assertEqual(self.assignments(ivy), {(self.user_role.id, self.hub_scope, "default")})


class SkipThenAssignDefaultTests(UsersFixture):
    """Jo: skipped for her one "Don't sync" row, then, asked again for two
    rows, given the default."""

    def setUp(self) -> None:
        super().setUp()
        self.run_sync()
        self.skip("recU11")
        self.add_row(11, phase4.P2, "Advisor")
        self.run_sync()
        self.resolved_ok(self.item(NO_ROLES, "recU11").id, "assign_default")
        self.jo = self.user_by_rid("recU11").id
        self.default = {(self.user_role.id, self.hub_scope, "airtable_sync")}

    def back_to_the_skipped_rows(self) -> None:
        rows = self.tables[phase4.T_ROLES]["records"]
        rows[:] = [r for r in rows if (r["fields"]["Employee Record ID"], r["fields"]["Original Program Record ID"]) != ("recU11", phase4.P2)]

    def test_no_longer_held(self) -> None:
        self.assertEqual(self.assignments(self.jo), self.default)
        self.assert_synced(self.run_sync(), "recU11", self.jo)

    def test_no_longer_held_on_the_rows_the_skip_was_given_for(self) -> None:
        self.back_to_the_skipped_rows()
        self.assert_synced(self.run_sync(), "recU11", self.jo)
        self.assertEqual(self.assignments(self.jo), self.default)

    def test_the_later_answer_counts_once_she_is_no_longer_linked(self) -> None:
        # Gone from Airtable and kept in the Hub (unlinked), then back with
        # the rows the Skip was given for: matched again, holding the pair.
        self.drop_user(11)
        self.run_sync()
        self.resolved_ok(self.item("user_deleted", "recU11").id, "keep")
        self.assertIsNone(self.get_user(self.jo).airtable_record_id)
        self.assertEqual(len(self.assignments(self.jo)), 1)
        self.tables[phase4.T_USERS]["records"].append(phase4.person(11, "Jo", "jo@renphil.org"))
        self.back_to_the_skipped_rows()
        self.assert_synced(self.run_sync(), "recU11", self.jo)
        self.assertEqual(len(self.assignments(self.jo)), 1)


class OpenAtReleaseTests(UsersFixture):
    """An item the rule as it was opened for a person who holds something."""

    def test_a_matched_person_s_item_closes_and_they_are_linked(self) -> None:
        self.drop_rows(1)
        self.give_default(self.ada)
        run = self.old_run()
        item = self.item(NO_ROLES, "recU1")
        self.assertIn("recU1", held(self, run))
        self.assertIsNone(self.get_user(self.ada).airtable_record_id)
        run = self.run_sync()
        self.assert_synced(run, "recU1", self.ada)
        closed = self.db.get(AirtableSyncItemV2, item.id)
        self.assertEqual((closed.status, closed.resolution, closed.last_run_id), ("resolved", "auto_closed", run.id))
        self.assertEqual([l.field for l in self.logs(run, "item_auto_closed") if l.airtable_record_id == "recU1"], [NO_ROLES])
        self.assertEqual(self.assignments(self.ada), {(self.user_role.id, self.hub_scope, "default")})
        self.assert_synced(self.run_sync(), "recU1", self.ada)  # and it does not come back

    def test_a_linked_person_s_item_closes(self) -> None:
        self.run_sync()
        self.drop_rows(1)
        self.give(self.ada, self.member_role.id, self.studio)
        run = self.old_run()
        item = self.item(NO_ROLES, "recU1")
        self.assertIn("recU1", held(self, run))
        run = self.run_sync()
        self.assert_synced(run, "recU1", self.ada)
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution, "auto_closed")

    def test_a_preview_shows_the_close_and_leaves_the_item_open(self) -> None:
        self.drop_rows(1)
        self.give_default(self.ada)
        self.old_run()
        item = self.item(NO_ROLES, "recU1")
        run = self.run_sync(preview=True)
        would = [(l.airtable_record_id, l.field) for l in self.logs(run, "would_auto_close")]
        self.assertEqual(would, [("recU1", NO_ROLES)])
        self.assertEqual(self.item(NO_ROLES, "recU1").id, item.id)
        self.assertIsNone(self.get_user(self.ada).airtable_record_id)

    def test_the_item_of_someone_holding_nothing_stays_open(self) -> None:
        self.drop_rows(1)
        self.old_run()
        item = self.item(NO_ROLES, "recU1")
        run = self.run_sync()
        self.assertEqual(self.item(NO_ROLES, "recU1").id, item.id)
        self.assertIn("recU1", held(self, run))


# ─────────────────────────────────────────────────────────────────────────────
# Every step, with the write side (2W-8's fixture)
# ─────────────────────────────────────────────────────────────────────────────


class LinkedFixture(RowsFixture):
    """2W-8's people plus Dee (4): in Airtable's Users with no Program Roles
    row, and linked to a Hub row that agrees on every field and holds
    nothing."""

    def setUp(self) -> None:
        super().setUp()
        self.tables[phase6.T_USERS]["records"].append(phase6.person(4, "Dee", "dee@renphil.org", **{"Record ID": R(4)}))
        self.dee = self.add_user(
            "Dee", "dee@renphil.org", signed_in=True, rid=R(4),
            first_name="Dee", employment_type="Full-time US", start_date=date(2024, 1, 15),
            manager_tech_stack_selections="Slack, Notion",
            add_to_website_date=datetime(2024, 2, 1, 9, 30, tzinfo=timezone.utc), birthday_shoutout_opt_out=True,
        )

    def give_default(self) -> int:
        row = rbac_assignment_service.add_default_assignment(self.db, self.dee)
        self.db.commit()
        return row.id

    def dee_items(self, kind: str | None = None, status: str | None = "open") -> list[AirtableSyncItemV2]:
        return [i for i in self.items(kind, status=status) if i.airtable_record_id.startswith(R(4))]

    def skipped(self, mode: str = "two_way") -> AirtableSyncItemV2:
        """Dee asked while she holds nothing, and skipped."""
        self.ready(mode)
        item = self.item(NO_ROLES, R(4))
        self.answer_ok(item.id, "skip")
        run = self.sync()
        self.assertIn(R(4), held(self, run))
        self.assertEqual(self.dee_items(), [])
        return item

    def assert_offered(self, run, aid: int) -> AirtableSyncItemV2:
        """Not held, not asked about the default, and the role given by hand
        on Ocean Lab listed for Airtable."""
        self.assertNotIn(R(4), held(self, run))
        self.assertEqual(self.dee_items(NO_ROLES), [])
        item = self.item(ADDED, key(4, P2))
        self.assertEqual([a["assignment_id"] for a in item.payload["assignments"]], [aid])
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assertEqual(self.pr(run)["hub_assignments_added"], 1)
        return item

    def assert_sent(self, item: AirtableSyncItemV2) -> None:
        """Accept Hub creates the row, and the next run is quiet."""
        self.switch(True)
        self.sink.calls.clear()
        self.answer_ok(item.id)
        self.assertEqual(self.creates(), [("POST", ROLES, [cells(4, P2, "Program Lead")])])
        self.assertEqual(self.air(4, P2)["Designation"], "Program Lead")
        run = self.sync()
        self.assertNotIn(R(4), held(self, run))
        self.assertEqual(self.dee_items(), [])
        self.assertEqual(self.creates(), [("POST", ROLES, [cells(4, P2, "Program Lead")])])  # once


class HandGivenRoleTests(LinkedFixture):
    def test_the_role_of_a_person_holding_the_default_pair_is_offered_to_airtable(self) -> None:
        self.give_default()
        self.ready()
        self.assertEqual(self.dee_items(status=None), [])  # never asked
        aid = self.give_by_hand(4, self.lead_role, P2)
        self.assert_offered(self.sync(), aid)

    def test_accept_hub_sends_it(self) -> None:
        self.give_default()
        self.ready()
        aid = self.give_by_hand(4, self.lead_role, P2)
        self.assert_sent(self.assert_offered(self.sync(), aid))

    def test_offered_with_the_default_pair_removed_by_an_admin(self) -> None:
        default = self.give_default()
        self.ready()
        aid = self.give_by_hand(4, self.lead_role, P2)
        rbac_assignment_service.delete_assignment(self.db, default)
        self.db.commit()
        self.assertEqual([a.id for a in self.db.query(RoleAssignmentV2).filter_by(user_id=self.dee)], [aid])
        item = self.assert_offered(self.sync(), aid)
        self.assertEqual(self.db.query(RoleAssignmentV2).filter_by(user_id=self.dee).count(), 1)  # not given again
        self.assert_sent(item)

    def test_a_preview_lists_it_too(self) -> None:
        self.give_default()
        self.ready()
        self.give_by_hand(4, self.lead_role, P2)
        run = self.sync(preview=True)
        self.assertNotIn(R(4), held(self, run))
        self.assertEqual([r.airtable_record_id for r in self.logs(run, f"would_raise_{ADDED}")], [key(4, P2)])
        self.assertEqual(self.logs(run, f"would_raise_{NO_ROLES}", entity="user"), [])

    def test_one_way_is_not_held_either(self) -> None:
        self.give_default()
        self.ready("one_way")
        self.give_by_hand(4, self.lead_role, P2)
        run = self.sync()
        self.assertNotIn(R(4), held(self, run))
        self.assertEqual(self.dee_items(), [])  # nothing is offered in 1-way

    def test_holding_nothing_she_is_asked_and_nothing_is_offered(self) -> None:
        self.ready()
        run = self.sync()
        self.assertEqual(self.item(NO_ROLES, R(4)).hub_id, self.dee)
        self.assertIn(R(4), held(self, run))


class LinkedAndSkippedTests(LinkedFixture):
    def test_given_a_role_the_skip_no_longer_holds_and_the_role_is_offered(self) -> None:
        skip = self.skipped()
        aid = self.give_by_hand(4, self.lead_role, P2)
        run = self.sync()
        item = self.assert_offered(run, aid)
        self.assertEqual(self.db.get(AirtableSyncItemV2, skip.id).resolution, "skip")
        self.assert_sent(item)

    def test_given_only_the_default_pair_the_skip_no_longer_holds(self) -> None:
        self.skipped()
        self.give_default()
        run = self.sync()
        self.assertNotIn(R(4), held(self, run))
        self.assertEqual(self.dee_items(), [])

    def left_over(self, mode: str) -> None:
        """Skipped, then a Member row arrives (synced) and goes again."""
        self.skipped(mode)
        row_id = self.add_row(4, R(4), P1, "Member")
        run = self.sync()
        self.assertNotIn(R(4), held(self, run))
        self.assertEqual(self.roles_of(4, P1), [(self.member_role, "airtable_sync")])
        self.drop_row(row_id)
        run = self.sync()
        self.assertNotIn(R(4), held(self, run))
        self.assertEqual([i.kind for i in self.dee_items()], [REMOVED_IN_AIRTABLE])
        item = self.item(REMOVED_IN_AIRTABLE, key(4, P1))
        self.assertEqual(item.hub_id, self.dee)
        self.assertEqual(self.roles_of(4, P1), [(self.member_role, "airtable_sync")])  # until answered

    def test_access_left_over_from_the_sync_is_asked_about_instead_in_one_way(self) -> None:
        self.left_over("one_way")

    def test_access_left_over_from_the_sync_is_asked_about_instead_in_two_way(self) -> None:
        self.left_over("two_way")


class RowsGoneTests(LinkedFixture):
    def test_a_person_never_skipped_gets_assignment_removed_straight_away(self) -> None:
        # Cy: created by the sync, Member on Space Science from his one row.
        self.ready("one_way")
        self.drop_row("recAPIr3")
        run = self.sync()
        self.assertNotIn(R(3), held(self, run))
        self.assertEqual(sorted(i.kind for i in self.items() if i.airtable_record_id.startswith(R(3))), [REMOVED_IN_AIRTABLE])

    def test_ending_with_nothing_they_are_asked_by_the_next_run(self) -> None:
        self.ready("one_way")
        self.drop_row("recAPIr3")
        self.sync()
        self.answer_ok(self.item(REMOVED_IN_AIRTABLE, key(3, P1)).id, "remove")
        self.assertEqual(self.roles_of(3, P1), [])
        run = self.sync()
        self.assertEqual(self.item(NO_ROLES, R(3)).hub_id, self.user_id(3))
        self.assertIn(R(3), held(self, run))
