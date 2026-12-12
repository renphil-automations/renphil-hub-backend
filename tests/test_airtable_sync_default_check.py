"""Middleware plan phase A-1 (AI Docs/plan_airtable_middleware_2026-12-10.md
§3.6; MW7, MW16; owner decisions of 2026-12-10): the default (User, Hub)
check for people the sync creates.

Phase 5's fixture (SQLite in memory, a fake Airtable, the real runner and
steps with an inline executor, resolutions through the real router). After
its full run: Bo (2), Gus (7) and Jo (10) are created with a pair; Fay (6,
only a missing program), Hal (8, an unmapped Designation) and Ivy (9, a
duplicate pair) are created with every pair held; Ada and Cy are linked (not
created); Di (4) is held before creation; Ed (5) is soft-deleted (M7).
"""

from __future__ import annotations

from unittest import mock

from tests.test_airtable_sync_phase5 import (  # isort: skip  (sets the env first)
    ADMIN_EMAIL,
    ALL_STEPS,
    P1,
    SyncFixture,
    U,
    _now,
)

from types import SimpleNamespace  # noqa: E402

from app.db_v2.models.airtable_sync import (  # noqa: E402
    AirtableDesignationMappingV2,
    AirtableSyncRecordV2,
    AirtableSyncRunV2,
)
from app.db_v2.models.role import RoleV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.services.airtable_sync import default_check as default_check_module  # noqa: E402
from app.services.airtable_sync.airtable_reader import AirtableReadError  # noqa: E402
from app.services.airtable_sync.runner import SyncRunner  # noqa: E402
from app.services.airtable_sync.steps import STEP_FUNCTIONS  # noqa: E402
from app.services.airtable_sync.users_step import (  # noqa: E402
    DEFAULTED_PEOPLE,
    VIRTUAL_USERS,
    HubUser,
    UserWriter,
)
from app.services.rbac_graph_service import RbacGraphError  # noqa: E402

PENDING, DONE = "pending", "done"
HELD_AT_CREATION = (6, 8, 9)  # every pair held: they get the default
WITH_A_PAIR = (2, 7, 10)


class DefaultCheckFixture(SyncFixture):
    def default(self) -> tuple[int, int, str]:
        return (self.user_role, self.hub_scope, "airtable_sync")

    def urec(self, n: int) -> AirtableSyncRecordV2 | None:
        self.db.expire_all()
        return self.db.query(AirtableSyncRecordV2).filter_by(entity="user", airtable_record_id=U(n)).one_or_none()

    def mark(self, n: int) -> str | None:
        rec = self.urec(n)
        return (rec.base or {}).get("default_check") if rec is not None else None

    def default_logs(self, run: AirtableSyncRunV2 | None) -> list[str]:
        """Record IDs of the `assignment_created` rows for the default pair."""
        return [
            l.airtable_record_id
            for l in self.logs(run, "assignment_created")
            if l.entity == "user" and l.field == "default"
        ]

    def run_failing(self, runner: SyncRunner, steps=ALL_STEPS) -> AirtableSyncRunV2:
        db = self.Session()
        try:
            started = runner.start(db, steps=list(steps), preview=False, started_by_email=ADMIN_EMAIL)
            db.commit()
        finally:
            db.close()
        runner.launch(started)
        self.db.expire_all()
        run = self.db.get(AirtableSyncRunV2, started.run_id)
        self.assertEqual(run.status, "failed", run.summary)
        return run

    def soft_delete(self, user_id: int, deleted: bool = True) -> None:
        self.db.expire_all()
        row = self.db.get(UserV2, user_id)
        row.is_deleted = deleted
        row.deleted_at = _now() if deleted else None
        row.deleted_by = ADMIN_EMAIL if deleted else None
        self.db.commit()

    def seed_namesake(self, name: str, email: str) -> int:
        row = UserV2(name=name, work_email=email, has_signed_in=False, created_at=_now(), updated_at=_now())
        self.db.add(row)
        self.db.commit()
        return row.id


# ---------------------------------------------------------
# A run
# ---------------------------------------------------------


class TestRun(DefaultCheckFixture):
    def test_created_with_every_pair_held_gets_the_default(self) -> None:
        run = self.run_sync()
        for n in HELD_AT_CREATION:
            uid = self.uid(n)
            self.assertEqual(self.assignments(uid), {self.default()}, n)
            rec = self.urec(n)
            self.assertEqual(rec.base["default_check"], DONE)
            self.assertIs(rec.base["default"], True)
            managed = self.db.get(RoleAssignmentV2, rec.managed_assignment_id)
            self.assertEqual((managed.user_id, managed.source), (uid, "airtable_sync"))
        self.assertEqual(sorted(self.default_logs(run)), sorted(U(n) for n in HELD_AT_CREATION))
        self.assertEqual(self.pr(run)["defaults_assigned"], 3)
        self.assertNotIn("defaults_assigned", run.summary["steps"]["users"])

    def test_created_with_a_pair_gets_none(self) -> None:
        self.run_sync()
        for n in WITH_A_PAIR:
            self.assertNotIn(self.default(), self.assignments(self.uid(n)), n)
            rec = self.urec(n)
            self.assertEqual(rec.base["default_check"], DONE)
            self.assertNotIn("default", rec.base)
            self.assertIsNone(rec.managed_assignment_id)

    def test_linked_people_are_never_marked(self) -> None:
        self.run_sync()
        self.assertIsNone(self.mark(1))  # Ada, linked by email
        self.assertEqual(self.assignments(self.ada), {(self.member_role, self.sid(P1), "airtable_sync"), (self.lead_role, self.sid("recP2"), "airtable_sync")})
        self.assertIsNone(self.urec(4).base)  # Di: held, not created

    def test_the_default_is_kept_when_a_pair_arrives_later(self) -> None:
        self.run_sync()
        hal = self.uid(8)
        # Fellow, not Member: a role follows one Designation (MW28, B-1).
        self.db.add(AirtableDesignationMappingV2(designation="Wizard", action="role", role_id=self.fellow_role, updated_at=_now()))
        self.db.commit()
        run = self.run_sync()
        self.assertEqual(self.assignments(hal), {self.default(), (self.fellow_role, self.sid(P1), "airtable_sync")})
        self.assertEqual(self.default_logs(run), [])
        self.assertEqual(self.mark(8), DONE)

    def test_an_admin_removal_is_never_undone(self) -> None:
        self.run_sync()
        fay = self.uid(6)
        self.db.query(RoleAssignmentV2).filter_by(user_id=fay).delete()
        self.db.commit()
        run = self.run_sync()
        self.assertEqual(self.assignments(fay), set())
        self.assertEqual(self.default_logs(run), [])
        self.assertEqual(self.mark(6), DONE)

    def test_a_run_without_program_roles_leaves_the_mark_waiting(self) -> None:
        run = self.run_sync(("clusters", "programs", "users"))
        self.assertNotIn("program_roles", run.summary["steps"])
        for n in HELD_AT_CREATION + WITH_A_PAIR:
            self.assertEqual(self.mark(n), PENDING, n)
            self.assertEqual(self.assignments(self.uid(n)), set(), n)
        self.assertEqual(self.default_logs(run), [])
        run = self.run_sync()
        self.assertEqual(sorted(self.default_logs(run)), sorted(U(n) for n in HELD_AT_CREATION))
        for n in HELD_AT_CREATION + WITH_A_PAIR:
            self.assertEqual(self.mark(n), DONE, n)

    def test_pairs_only_waiting_give_the_default_which_is_kept(self) -> None:
        # MW16: no scopes yet, so every pair waits (`scope_not_synced`).
        run = self.run_sync(("users", "program_roles"))
        self.assertGreater(self.pr(run)["scope_not_synced"], 0)
        bo = self.uid(2)
        self.assertEqual(self.assignments(bo), {self.default()})
        self.assertEqual(self.mark(2), DONE)
        run = self.run_sync()  # the scopes now exist: Bo's pair is applied
        self.assertEqual(self.assignments(bo), {self.default(), (self.member_role, self.sid(P1), "airtable_sync")})
        self.assertEqual(self.default_logs(run), [])

    def test_a_marked_person_held_by_a_person_level_item_gets_the_default(self) -> None:
        self.run_sync(("clusters", "programs", "users"))
        self.assertEqual(self.mark(2), PENDING)
        del self.at_user(2)["Work Email"]  # → no_work_email: Bo is held
        run = self.run_sync()
        self.assertIn(U(2), {l.airtable_record_id for l in self.logs(run, "held")})
        self.assertEqual(self.assignments(self.uid(2)), {self.default()})
        self.assertEqual(self.mark(2), DONE)

    def test_the_mark_survives_a_later_hr_merge(self) -> None:
        self.run_sync(("clusters", "programs", "users"))
        self.at_user(6)["Name"] = "Fay Renamed"
        self.run_sync(("users",))
        rec = self.urec(6)
        self.assertEqual(rec.base["name"], "Fay Renamed")
        self.assertEqual(rec.base["default_check"], PENDING)
        self.run_sync()
        self.assertEqual(self.mark(6), DONE)
        self.assertEqual(self.assignments(self.uid(6)), {self.default()})

    def test_a_person_deleted_in_the_hub_is_skipped_until_restored(self) -> None:
        self.run_sync(("clusters", "programs", "users"))
        fay = self.uid(6)
        self.soft_delete(fay)
        run = self.run_sync()
        self.assertEqual(self.assignments(fay), set())
        self.assertEqual(self.mark(6), PENDING)
        self.assertNotIn(U(6), self.default_logs(run))
        self.soft_delete(fay, deleted=False)
        self.run_sync()
        self.assertEqual(self.assignments(fay), {self.default()})
        self.assertEqual(self.mark(6), DONE)

    def test_the_public_pair_missing_logs_and_waits(self) -> None:
        self.db.query(RoleV2).filter_by(id=self.user_role).update({"is_public": False})
        self.db.commit()
        run = self.run_sync()
        unavailable = sorted(l.airtable_record_id for l in self.logs(run, "default_unavailable"))
        self.assertEqual(unavailable, sorted(U(n) for n in HELD_AT_CREATION))  # once per person
        self.assertEqual(self.default_logs(run), [])
        self.assertNotIn("defaults_assigned", self.pr(run))
        for n in HELD_AT_CREATION:
            self.assertEqual(self.assignments(self.uid(n)), set(), n)
            self.assertEqual(self.mark(n), PENDING, n)
        self.db.query(RoleV2).filter_by(id=self.user_role).update({"is_public": True})
        self.db.commit()
        run = self.run_sync()
        self.assertEqual(sorted(self.default_logs(run)), sorted(U(n) for n in HELD_AT_CREATION))

    def test_a_person_created_before_this_change_is_never_touched(self) -> None:
        self.run_sync(("clusters", "programs", "users"))
        rec = self.urec(6)
        rec.base = {k: v for k, v in rec.base.items() if k != "default_check"}
        self.db.commit()
        run = self.run_sync()
        self.assertEqual(self.assignments(self.uid(6)), set())
        self.assertNotIn(U(6), self.default_logs(run))
        self.assertIsNone(self.mark(6))

    def test_an_unlinked_person_is_closed_without_a_default(self) -> None:
        self.run_sync(("clusters", "programs", "users"))
        fay = self.uid(6)
        self.drop_user(6)
        self.run_sync(("users",))
        self.resolved_ok(self.item("user_deleted", U(6), entity="user").id, "keep")
        self.assertIsNone(self.urec(6).hub_id)
        self.assertEqual(self.mark(6), PENDING)
        run = self.run_sync()
        self.assertEqual(self.mark(6), DONE)
        self.assertEqual(self.assignments(fay), set())
        self.assertNotIn(U(6), self.default_logs(run))

    def test_a_person_whose_row_is_gone_is_closed(self) -> None:
        self.run_sync(("clusters", "programs", "users"))
        fay = self.uid(6)
        self.drop_user(6)  # else the next run would create her again
        self.db.query(UserV2).filter_by(id=fay).delete()
        self.db.commit()
        self.run_sync()
        self.assertEqual(self.mark(6), DONE)

    def test_a_refused_write_rolls_back_one_person_and_waits(self) -> None:
        self.run_sync(("clusters", "programs", "users"))
        real = UserWriter.ensure_default

        def refuse_fay(writer, rid, hu):
            if rid == U(6):
                raise RbacGraphError("refused_for_test", "Refused for the test.")
            return real(writer, rid, hu)

        with mock.patch.object(UserWriter, "ensure_default", refuse_fay):
            run = self.run_sync()
        self.assertEqual(self.mark(6), PENDING)
        self.assertEqual(self.assignments(self.uid(6)), set())
        errors = [l for l in self.logs(run, "user_error") if l.airtable_record_id == U(6)]
        self.assertEqual([l.old_value for l in errors], ["refused_for_test"])
        self.assertEqual(sorted(self.default_logs(run)), [U(8), U(9)])  # the others carry on
        self.assertEqual(self.pr(run)["defaults_assigned"], 2)
        run = self.run_sync()
        self.assertEqual(self.default_logs(run), [U(6)])

    def test_a_step_that_fails_leaves_the_mark_waiting(self) -> None:
        def boom(_ctx):
            raise RuntimeError("boom")

        runner = SyncRunner(
            session_factory=self.Session,
            executor=lambda fn: fn(),
            source_factory=lambda _config: self.source,
            settings_provider=lambda: self.settings,
            heartbeat_interval=None,
            step_functions={**STEP_FUNCTIONS, "program_roles": boom},
        )
        run = self.run_failing(runner)
        self.assertEqual(run.summary.get("failed_step"), "program_roles")
        for n in HELD_AT_CREATION + WITH_A_PAIR:
            self.assertEqual(self.mark(n), PENDING, n)  # the Users step committed them
            self.assertEqual(self.assignments(self.uid(n)), set(), n)
        self.assertEqual(self.default_logs(run), [])

    def test_a_failed_read_leaves_the_mark_waiting(self) -> None:
        self.run_sync(("clusters", "programs", "users"))

        class Failing:
            def field_names(self, _table_id):
                raise AirtableReadError("Airtable answered HTTP 503")

            def records(self, _table_id, _field_names):
                raise AirtableReadError("Airtable answered HTTP 503")

        runner = SyncRunner(
            session_factory=self.Session,
            executor=lambda fn: fn(),
            source_factory=lambda _config: Failing(),
            settings_provider=lambda: self.settings,
            heartbeat_interval=None,
        )
        run = self.run_failing(runner)
        for n in HELD_AT_CREATION:
            self.assertEqual(self.mark(n), PENDING, n)
            self.assertEqual(self.assignments(self.uid(n)), set(), n)
        self.assertEqual(self.default_logs(run), [])


# ---------------------------------------------------------
# Resolutions and bulk answers: checked at the next run
# ---------------------------------------------------------


class TestResolutions(DefaultCheckFixture):
    def test_create_new_is_checked_at_the_next_run(self) -> None:
        self.seed_namesake("Hal", "hal.other@example.org")
        self.run_sync()
        self.assertIsNone(self.urec(8).hub_id)  # possible_match holds Hal
        self.resolved_ok(self.item("possible_match", U(8), entity="user").id, "create_new")
        hal = self.uid(8)
        self.assertEqual(self.mark(8), PENDING)  # same commit as the new row
        self.assertEqual(self.assignments(hal), set())  # nothing given yet
        self.assertEqual(self.default_logs(None), [])
        run = self.run_sync()
        self.assertEqual(self.assignments(hal), {self.default()})  # his only pair is unmapped
        self.assertEqual(self.default_logs(run), [U(8)])
        self.assertEqual(self.mark(8), DONE)

    def test_create_new_with_a_pair_gets_none_at_the_next_run(self) -> None:
        self.seed_namesake("Bo", "bo.other@example.org")
        self.run_sync()
        self.resolved_ok(self.item("possible_match", U(2), entity="user").id, "create_new")
        self.assertEqual(self.mark(2), PENDING)
        run = self.run_sync()
        self.assertEqual(self.assignments(self.uid(2)), {(self.member_role, self.sid(P1), "airtable_sync")})
        self.assertEqual(self.default_logs(run), [])
        self.assertEqual(self.mark(2), DONE)

    def test_a_bulk_answer_creates_and_marks(self) -> None:
        self.seed_namesake("Hal", "hal.other@example.org")
        self.run_sync()
        item = self.item("possible_match", U(8), entity="user")
        res = self.client.post(
            "/v2/airtable-sync/items/bulk-resolve",
            json={"item_ids": [item.id], "choice": "create_new"},
            headers=self.auth(ADMIN_EMAIL),
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.mark(8), PENDING)
        self.run_sync()
        self.assertEqual(self.assignments(self.uid(8)), {self.default()})

    def test_a_default_given_at_creation_then_removed_is_never_given_again(self) -> None:
        # Gus: a namesake in the Hub (possible_match) and only a Don't-sync
        # row left (no_program_roles). "Assign default" first (it waits on
        # the match), then "Create new" applies both: created with the
        # default, `base.default` set, the mark still pending.
        self.seed_namesake("Gus", "gus.other@example.org")
        self.drop_pair(7, "recP2")
        self.run_sync()
        out = self.resolved_ok(self.item("no_program_roles", U(7), entity="user").id, "assign_default")
        self.assertFalse(out["outcome"]["applied"])
        self.resolved_ok(self.item("possible_match", U(7), entity="user").id, "create_new")
        gus = self.uid(7)
        self.assertEqual(self.assignments(gus), {self.default()})
        rec = self.urec(7)
        self.assertIs(rec.base["default"], True)
        self.assertEqual(rec.base["default_check"], PENDING)
        self.db.query(RoleAssignmentV2).filter_by(user_id=gus).delete()  # an admin removes it
        self.db.commit()
        run = self.run_sync()
        self.assertEqual(self.assignments(gus), set())  # the Hub's removal stands
        self.assertEqual(self.default_logs(run), [])
        self.assertEqual(self.mark(7), DONE)
        self.assertEqual(self.items("no_program_roles", entity="user"), [])

    def test_no_program_roles_assign_default_is_unchanged(self) -> None:
        # Gus: only a Don't-sync row left → no_program_roles → Assign default.
        self.drop_pair(7, "recP2")
        self.run_sync()
        self.resolved_ok(self.item("no_program_roles", U(7), entity="user").id, "assign_default")
        gus = self.uid(7)
        self.assertEqual(self.assignments(gus), {self.default()})
        rec = self.urec(7)
        self.assertIs(rec.base["default"], True)
        self.assertEqual(rec.base["default_check"], PENDING)
        self.assertEqual(self.default_logs(None), [U(7)])  # the resolution's own row
        run = self.run_sync()
        self.assertEqual(self.assignments(gus), {self.default()})  # never stacked
        self.assertEqual(self.default_logs(run), [])
        self.assertEqual(self.mark(7), DONE)
        self.assertEqual(self.items("no_program_roles", entity="user"), [])


# ---------------------------------------------------------
# Preview
# ---------------------------------------------------------


class TestPreview(DefaultCheckFixture):
    def test_a_preview_of_new_people_writes_nothing(self) -> None:
        before = self.hub_counts()
        run = self.run_sync(preview=True)
        self.assertEqual(self.hub_counts(), before)
        self.assertEqual(sorted(self.default_logs(run)), sorted(U(n) for n in HELD_AT_CREATION))
        for l in self.logs(run, "assignment_created"):
            if l.field == "default":
                self.assertIsNone(l.hub_id)
                self.assertIn('"assignment_id": null', l.new_value)
        self.assertEqual(self.pr(run)["defaults_assigned"], 3)

    def test_a_preview_of_pending_people(self) -> None:
        self.run_sync(("users",))  # created and marked, no scopes, no pairs
        before = self.hub_counts()
        run = self.run_sync(preview=True)
        self.assertEqual(self.hub_counts(), before)
        # Would get a pair: no row. Holds nothing and would get none: a row.
        self.assertEqual(sorted(self.default_logs(run)), sorted(U(n) for n in HELD_AT_CREATION))
        for n in HELD_AT_CREATION + WITH_A_PAIR:
            self.assertEqual(self.mark(n), PENDING, n)
            self.assertEqual(self.assignments(self.uid(n)), set(), n)

    def test_a_preview_skips_a_pending_person_who_holds_something(self) -> None:
        self.run_sync(("users",))
        self.add_assignment(self.uid(6), self.member_role, self.studio)
        run = self.run_sync(preview=True)
        self.assertNotIn(U(6), self.default_logs(run))

    def test_a_preview_never_logs_two_defaults_for_one_person(self) -> None:
        # Gus: no_program_roles answered "Assign default", applied only by
        # the next run (the item is closed here as if its apply had waited).
        self.drop_pair(7, "recP2")
        self.run_sync()
        item = self.item("no_program_roles", U(7), entity="user")
        item.status, item.resolution, item.resolved_by_email, item.resolved_at = "resolved", "assign_default", ADMIN_EMAIL, _now()
        self.db.commit()
        run = self.run_sync(preview=True)
        self.assertEqual(self.default_logs(run).count(U(7)), 1)  # the Users step's
        self.assertEqual(run.summary["steps"]["users"]["defaults_assigned"], 1)
        run = self.run_sync()  # for real: given once, at creation
        self.assertEqual(self.default_logs(run), [U(7)])
        self.assertEqual(self.assignments(self.uid(7)), {self.default()})
        self.assertEqual(self.mark(7), DONE)

    def test_the_check_skips_people_the_preview_gives_something(self) -> None:
        # The preview's hand-offs, read directly.
        logged: list[tuple] = []
        ctx = SimpleNamespace(
            db=self.db,
            dry_run=True,
            run_id=None,
            log=lambda entity, action, **kw: logged.append((entity, action, kw.get("airtable_record_id"))),
            commit=lambda: None,
            state={
                VIRTUAL_USERS: {
                    "recNEW1": HubUser(id=None, name="New One", work_email=None, alias_email=None, record_id="recNEW1", virtual=True),
                    "recNEW2": HubUser(id=None, name="New Two", work_email=None, alias_email=None, record_id="recNEW2", virtual=True),
                    "recNEW3": HubUser(id=None, name="New Three", work_email=None, alias_email=None, record_id="recNEW3", virtual=True),
                    U(1): HubUser(id=self.ada, name="Ada", work_email=None, alias_email=None, record_id=U(1), virtual=True),
                },
                default_check_module.PAIRED_PEOPLE: {"recNEW1"},
                DEFAULTED_PEOPLE: {"recNEW2"},
            },
        )
        out = default_check_module.default_check(ctx)
        self.assertEqual(logged, [("user", "assignment_created", "recNEW3")])  # Ada was only linked
        self.assertEqual(out, {"defaults_assigned": 1})


if __name__ == "__main__":
    import unittest

    unittest.main()
