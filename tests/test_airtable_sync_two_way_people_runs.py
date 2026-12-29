"""Airtable sync, 2-way through the middleware, phase C-5
(AI Docs/plan_airtable_middleware_2026-12-10.md MW55, MW56): a real run creates
in Airtable, by itself, the people whose "Sync to Airtable" is on.

  - who goes (on, whenever they were made), who is asked (not decided; a name
    missing; an address seen before), who is neither (off); 1-way
  - test mode: simulated once, never changes the setting, sent once live
    (Dana and Sam); a preview lists everyone who is on
  - refusals, by a run and by a click: the reason stays on the item across
    runs until one of the four sent values changes; a simulated one never
    blocks the first live run; what is not a refusal leaves nothing
  - a general failure, an unclear reply, the limit, a change during the run,
    an address already in Airtable, the direct source
  - a role given before the person was created goes in the next run, once

Reuses the C-4 fixture (test_airtable_sync_two_way_people). Reads and writes go
to the in-memory middleware: nothing leaves the process.

Run (from renphil-hub-backend/, with the venv python):
    PYTHONPATH=. .venv/Scripts/python.exe -m unittest tests.test_airtable_sync_two_way_people_runs
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_two_way_additions import Line, fail_when  # noqa: E402
from tests.test_airtable_sync_two_way_assignment_rows import EMPLOYEE, PROGRAM, RowsFixture  # noqa: E402
from tests.test_airtable_sync_two_way_assignments import DESIGNATION, P2, ROLES  # noqa: E402
from tests.test_airtable_sync_two_way_hr import R  # noqa: E402
from tests.test_airtable_sync_two_way_middleware import methods  # noqa: E402
from tests.test_airtable_sync_two_way_people import (  # noqa: E402
    ALIAS, DEE, DEE_CELLS, FIRST, FORBIDDEN_FIELDS, KIND, LAST, NEW, USERS, WORK, People, PeopleFixture,
)

from unittest import mock  # noqa: E402

import requests  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncRecordV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.services.airtable_sync import (  # noqa: E402
    airtable_reader, airtable_writer, middleware_sink, sent_markers, two_way,
)

WOULD = f"would_write_{KIND}"


def cells(first: str, last: str, work: str) -> dict:
    return {FIRST: first, LAST: last, WORK: work}


def first_is(name: str):
    return lambda fields: fields.get(FIRST) == name


class PeopleRuns(Line):
    def go(self, *, live: bool = True) -> None:
        """Synced, 2-way since an hour ago, the switches as asked."""
        self.ready()
        self.since()
        self.env()
        self.switch_users(live)
        self.sink.calls.clear()

    def on(self, first: str = "Sam", last: str = "Hub", **kw) -> int:
        kw.setdefault("email", f"{first.lower()}@renphil.org")
        return self.make_person(first, last, kw.pop("email"), send=kw.pop("send", True), **kw)

    def run_(self, preview: bool = False):
        run = self.sync(preview=preview)
        self.formula()
        self.assertEqual(run.status, "succeeded")
        return run

    # Line's two readers, through `run_logs`: the assignments fixture's `logs`
    # leaves out every entity but the pairs.
    def sync_run_rows(self, run, action: str = "airtable_written") -> list:
        return [r for r in self.run_logs(run, action) if r.actor_email == "sync run"]

    def stopped(self, run) -> list[tuple]:
        return [(r.old_value, r.actor_email) for r in self.run_logs(run, "airtable_auto_write_stopped")]

    def posted(self) -> list[dict]:
        return [row for c in self.user_posts() for row in c[2]]

    def assert_created(self, uid: int) -> str:
        user = self.user(uid)
        self.assertIsNotNone(user.airtable_record_id)
        self.assertIs(user.send_to_airtable, True)
        self.assertIsNone(self.person_rec(uid))
        self.assertEqual(self.hub_items(uid), [])
        return user.airtable_record_id

    def assert_asked(self, uid: int, *, refused: str | None = None):
        item = self.hub_item(uid)
        self.assertIsNone(self.user(uid).airtable_record_id)
        self.assertEqual((item.payload.get("refused") or {}).get("code"), refused)
        return item

    def listed(self, run) -> dict[int, str]:
        return {r.hub_id: r.old_value for r in self.run_logs(run, WOULD)}


class RunsFixture(PeopleRuns, PeopleFixture):
    pass


class CreateTests(RunsFixture):
    def test_everyone_who_is_on_is_created_whenever_they_were_made(self) -> None:
        self.go()
        new, old = self.on("New"), self.on("Old")
        self.backdate(UserV2, old, 60 * 24 * 400)
        run = self.run_()
        self.assertEqual(self.posted(), [cells("Old", "Hub", "old@renphil.org"), cells("New", "Hub", "new@renphil.org")])
        self.assertEqual(self.counts(run, "users"), {"additions_sent": 2})
        self.assertNotIn("hub_people_added", self.us(run))
        for uid in (new, old):
            rid = self.assert_created(uid)
            self.assertEqual(self.record(rid).hub_id, uid)
        self.assertEqual({r.hub_id for r in self.sync_run_rows(run)}, {new, old})
        self.sink.calls.clear()
        run = self.run_()  # quiet
        self.assertEqual((self.sink.writes(), self.counts(run, "users"), self.items(KIND)), ([], {}, []))
        self.assertEqual(self.items("user_deleted"), [])
        self.assertEqual(self.us(run).get("held", 0), 0)

    def test_also_when_two_way_has_no_since_date(self) -> None:
        self.go()
        self.since(None)
        uid = self.on()
        self.run_()
        self.assert_created(uid)

    def test_a_scheduled_run_creates_too(self) -> None:
        self.go()
        uid = self.on()
        run = self.run_any(("clusters", "programs", "users", "program_roles"), trigger="scheduled", scheduled_slot=phase6._now())
        self.assertEqual(run.status, "succeeded")
        self.assert_created(uid)

    def test_the_alias_goes_with_them(self) -> None:
        self.go()
        self.on(alias="sam@elsewhere.org")
        self.run_()
        self.assertEqual(self.posted(), [{**cells("Sam", "Hub", "sam@renphil.org"), ALIAS: "sam@elsewhere.org"}])

    def test_not_decided_is_asked_and_off_is_neither(self) -> None:
        self.go()
        undecided, off = self.on("Una", send=None), self.on("Olaf", send=False)
        run = self.run_()
        self.assertEqual(self.sink.writes(), [])
        self.assert_asked(undecided)
        self.assertEqual(self.hub_items(off), [])
        self.assertEqual(self.us(run)["hub_people_not_sent"], self.OFF + 1)

    def test_an_open_item_closes_when_the_run_creates_them(self) -> None:
        self.go()
        uid = self.on(send=None)
        self.run_()
        item = self.hub_item(uid)
        self.admin_edit(uid, send_to_airtable=True)
        self.run_()
        self.assert_created(uid)
        self.assertEqual(self.fresh(item.id).resolution, "auto_closed")

    def test_a_missing_name_is_asked_then_sent_once_filled_in(self) -> None:
        self.go()
        uid = self.on()
        self.edit_user(uid, first_name=None)
        self.run_()
        self.assertEqual(self.assert_asked(uid).payload["missing"], ["first_name"])
        self.assertEqual(self.sink.writes(), [])
        self.admin_edit(uid, first_name="Sam")
        self.run_()
        self.assert_created(uid)

    def test_an_address_seen_before_is_asked(self) -> None:
        self.go()
        uid = self.on()
        self.db.add(AirtableSyncRecordV2(entity="user", airtable_record_id=NEW, latest_airtable={"alias_email": "SAM@renphil.org"}))
        self.db.commit()
        self.run_()
        self.assertEqual(self.assert_asked(uid).payload["seen_in_airtable"], NEW)
        self.assertEqual(self.sink.writes(), [])

    def test_someone_a_match_item_names_is_not_created(self) -> None:
        self.go()
        uid = self.on()
        self.add_air_person(9, "Sam Hub", work="other@renphil.org", first="Sam", last="Hub")
        self.run_()
        self.assertTrue(self.items("possible_match"))
        self.assertEqual((self.user_posts(), self.hub_items(uid)), ([], []))

    def test_one_way_sends_and_lists_nothing(self) -> None:
        self.go()
        uid = self.on()
        self.set_mode("one_way")
        for preview in (False, True):
            run = self.run_(preview)
            self.assertEqual((self.sink.writes(), self.counts(run, "users"), self.items(KIND)), ([], {}, []))
            self.assertEqual(self.run_logs(run, WOULD), [])
        self.assertIsNone(self.person_rec(uid))

    def test_a_role_given_before_goes_in_the_next_run_once(self) -> None:
        self.go()
        self.switch()
        uid = self.on()
        self.db.add(
            RoleAssignmentV2(user_id=uid, role_id=self.lead_role, scope_id=self.scope_of(P2), source="manual", created_at=phase6._now())
        )
        self.db.commit()
        run = self.run_()
        rid = self.assert_created(uid)
        self.assertEqual([c[1] for c in self.sink.writes()], [USERS])  # not in the same run
        self.assertNotIn("removals", self.pr(run))
        self.assertEqual(self.items("assignment_removed"), [])
        self.sink.calls.clear()
        self.run_()
        self.run_()
        self.assertEqual(self.sink.writes(), [("POST", ROLES, [{EMPLOYEE: [rid], PROGRAM: [P2], DESIGNATION: "Program Lead"}])])
        self.assertEqual(self.items("no_program_roles"), [])


class TestModeTests(RunsFixture):
    def test_dana_and_sam(self) -> None:
        self.go(live=False)
        dana, sam = self.on("Dana", send=None), self.on("Sam")
        self.run_()
        self.accept(dana)
        for uid, setting in ((dana, None), (sam, True)):
            self.assertIs(self.user(uid).send_to_airtable, setting)
            self.assertEqual(self.person_marker(uid)["outcome"], "simulated")
        self.run_()
        self.assertEqual((self.sink.writes(), self.items(KIND)), ([], []))
        self.switch_users()
        run = self.run_()
        self.assertEqual(self.posted(), [cells("Sam", "Hub", "sam@renphil.org")])
        self.assert_created(sam)
        self.assert_asked(dana)
        self.assertIsNone(self.user(dana).send_to_airtable)
        self.assertEqual([r.hub_id for r in self.run_logs(run, "simulated_write_reopened")], [dana])
        self.accept(dana)
        self.assert_created(dana)  # a real Accept Hub sets it to on

    def test_the_used_up_answer_is_told_once_not_every_run(self) -> None:
        self.go(live=False)
        uid = self.on("Dana", send=None)
        self.run_()
        answered = self.hub_item(uid)
        self.accept(uid)
        self.switch_users()
        seen = []
        for _ in range(3):
            run = self.run_()
            self.assert_asked(uid)
            seen.append((self.us(run).get("items_spent", 0), [r.old_value for r in self.run_logs(run, "accept_hub_spent")]))
        self.assertEqual(seen, [(1, [str(answered.id)]), (0, []), (0, [])])

    def test_simulated_once_not_every_run(self) -> None:
        self.go(live=False)
        uid = self.on()
        before = self.user(uid).updated_at
        run = self.run_()
        self.assertEqual(self.counts(run, "users"), {"additions_simulated": 1})
        entry = self.person_marker(uid)
        self.assertEqual((entry["by"], entry["run_id"], entry["item_id"]), ("sync run", run.id, None))
        self.assertEqual(self.user(uid).updated_at, before)
        for _ in range(2):
            run = self.run_()
            self.assertEqual(self.counts(run, "users"), {})
            self.assertEqual(self.us(run)["airtable_writes_pending"], 1)
            self.assertEqual(self.person_marker(uid), entry)
        self.assertEqual((self.sink.writes(), self.items(KIND)), ([], []))

    def test_on_and_simulated_by_a_click_is_created_once_live(self) -> None:
        self.go(live=False)
        uid = self.on(send=None)
        self.run_()
        self.accept(uid)
        self.admin_edit(uid, send_to_airtable=True)
        self.switch_users()
        self.run_()
        self.assert_created(uid)

    def test_no_clear_reply_then_simulated_then_live_is_asked(self) -> None:
        self.go()
        uid = self.on()
        self.sink.fail["POST"] = requests.Timeout("slow")
        self.run_()
        self.sink.fail.clear()
        self.switch_users(False)
        self.run_()  # the row is not there: asked
        self.accept(uid)
        self.assertEqual(self.person_marker(uid)["outcome"], "simulated")
        self.switch_users()
        self.sink.calls.clear()
        self.run_()
        self.assert_asked(uid)
        self.assertEqual(self.sink.writes(), [])


class PreviewTests(RunsFixture):
    def test_everyone_who_is_on_is_listed_the_simulated_too(self) -> None:
        self.go(live=False)
        done = self.on("Done")
        self.run_()
        fresh, asked = self.on("Fresh"), self.on("Una", send=None)
        self.on("Olaf", send=False)
        self.sink.calls.clear()
        for live, word in ((False, "simulated"), (True, "live")):
            with self.subTest(word):
                self.switch_users(live)
                before = self.hub_counts()
                run = self.run_(preview=True)
                self.assertEqual(self.listed(run), {done: word, fresh: word})
                self.assertEqual([r.hub_id for r in self.run_logs(run, f"would_raise_{KIND}")], [asked])
                self.assertEqual(self.counts(run, "users"), {"additions_would_send": 2})
                self.assertNotIn("airtable_writes_pending", self.us(run))
                self.assertEqual((self.sink.writes(), self.hub_counts(), self.items(KIND)), ([], before, []))
                self.assertIsNone(self.person_rec(fresh))
                self.assertEqual(self.person_marker(done)["outcome"], "simulated")

    def test_the_people_switch_decides_the_word_not_the_scopes_one(self) -> None:
        self.go(live=False)
        self.settings.AIRTABLE_SYNC_WRITE_SCOPES = True
        uid = self.on()
        self.assertEqual(self.listed(self.run_(preview=True)), {uid: "simulated"})

    def test_those_over_the_limit_are_listed_too(self) -> None:
        self.settings.AIRTABLE_SYNC_AUTO_ADD_MAX = 1
        self.go(live=False)
        first, second = self.on("First"), self.on("Second")
        self.backdate(UserV2, first, 30)
        for live, word in ((False, "simulated"), (True, "live")):
            self.switch_users(live)
            run = self.run_(preview=True)
            self.assertEqual(self.listed(run), {first: word, second: f"{word}, later run"})
            self.assertEqual(self.counts(run, "users"), {"additions_would_send": 1, "additions_deferred": 1})

    def test_a_blocked_simulated_one_still_waits(self) -> None:
        self.go(live=False)
        uid = self.on()
        self.run_()
        self.edit_user(uid, first_name=None)
        run = self.run_(preview=True)
        self.assertEqual((self.listed(run), self.us(run)["airtable_writes_pending"]), ({}, 1))


class RefusedByARunTests(RunsFixture):
    def refused_run(self) -> tuple[int, int]:
        self.go()
        bad, good = self.on("Bad"), self.on("Good")
        self.undo = fail_when(self.sink, first_is("Bad"), 422)
        run = self.run_()
        self.assertEqual(self.counts(run, "users"), {"additions_failed": 1, "additions_sent": 1})
        refused = self.assert_asked(bad, refused="invalid_value").payload["refused"]
        self.assertEqual((refused["run_id"], refused["live"]), (run.id, True))
        self.assertEqual([r.hub_id for r in self.run_logs(run, "airtable_auto_write_refused")], [bad])
        self.assert_created(good)
        self.assertIsNone(self.person_rec(bad))
        self.undo()
        self.sink.calls.clear()
        return bad, good

    def test_it_is_an_item_the_others_go_and_no_run_retries_it(self) -> None:
        bad, _good = self.refused_run()
        for _ in range(2):
            self.run_()
        self.assertEqual(self.user_posts(), [])
        item = self.assert_asked(bad, refused="invalid_value")
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.accept(bad)
        self.assert_created(bad)

    def test_a_change_of_any_of_the_four_values_clears_it(self) -> None:
        changes = {"first_name": "Bea", "last_name": "Other", "work_email": "bea@renphil.org", "alias_email": "b@elsewhere.org"}
        bad, _good = self.refused_run()
        item = self.hub_item(bad)
        original = dict(item.payload["refused"])
        for field, value in changes.items():
            with self.subTest(field):
                self.run_()
                item = self.assert_asked(bad, refused="invalid_value")
                old = getattr(self.user(bad), field)
                self.edit_user(bad, **{field: value})
                run = self.run_(preview=True)
                self.assertEqual(self.listed(run), {bad: "live"})
                self.edit_user(bad, **{field: old})
        self.assertEqual(self.hub_item(bad).payload["refused"], original)
        self.edit_user(bad, last_name="Other")
        self.run_()
        self.assertEqual(len(self.user_posts()), 1)
        self.assert_created(bad)

    def test_off_then_a_run_then_on_clears_it(self) -> None:
        bad, _good = self.refused_run()
        self.admin_edit(bad, send_to_airtable=False)
        self.run_()
        self.assertEqual(self.hub_items(bad), [])
        self.admin_edit(bad, send_to_airtable=True)
        self.run_()
        self.assert_created(bad)

    def test_renaming_does_not_replace_the_item(self) -> None:
        self.go()
        uid = self.on(send=None)
        self.run_()
        item = self.hub_item(uid)
        self.admin_edit(uid, first_name="Samantha")
        self.run_()
        self.assertEqual(self.hub_item(uid).id, item.id)

    def test_a_simulated_refusal_stops_the_runs_only_until_live(self) -> None:
        self.go(live=False)
        uid = self.on()
        with mock.patch.object(airtable_writer.AirtableWriter, "create_user", side_effect=two_way.AirtableSyncError("invalid_value", "No.")) as create:
            for _ in range(3):
                self.run_()
            self.assertEqual(create.call_count, 1)  # not again every run
        self.assertIs(self.assert_asked(uid, refused="invalid_value").payload["refused"]["live"], False)
        self.switch_users()
        self.run_()
        self.assertEqual(len(self.user_posts()), 1)
        self.assert_created(uid)

    def test_a_real_refusal_still_blocks_after_the_simulated_one(self) -> None:
        self.go(live=False)
        uid = self.on()
        with mock.patch.object(airtable_writer.AirtableWriter, "create_user", side_effect=two_way.AirtableSyncError("invalid_value", "No.")):
            self.run_()
        self.switch_users()
        self.sink.fail["POST"] = 422
        self.run_()
        self.assertIs(self.assert_asked(uid, refused="invalid_value").payload["refused"]["live"], True)
        self.sink.fail.clear()
        self.run_()
        self.assertEqual(len(self.user_posts()), 1)

    def test_a_general_failure_keeps_a_carried_reason(self) -> None:
        self.go(live=False)
        uid = self.on()
        with mock.patch.object(airtable_writer.AirtableWriter, "create_user", side_effect=two_way.AirtableSyncError("invalid_value", "No.")):
            self.run_()
        self.switch_users()
        with mock.patch.object(airtable_writer.AirtableWriter, "create_user", side_effect=two_way.AirtableSyncError(middleware_sink.AIRTABLE_BUSY, "Busy.")):
            self.run_()
        self.assertIs(self.assert_asked(uid, refused="invalid_value").payload["refused"]["live"], False)
        self.run_()
        self.assert_created(uid)


class RefusedByAClickTests(RunsFixture):
    def clicked(self, how, code: str, *, live: bool = True) -> int:
        self.go(live=live)
        uid = self.on("Dee", "Hubmade", email=DEE, send=None)
        self.run_()
        self.sink.fail["POST"] = how
        self.refused(self.hub_item(uid).id, code)
        self.sink.fail.clear()
        self.sink.calls.clear()
        return uid

    def assert_kept(self, uid: int, code: str, *, live: bool = True) -> None:
        item = self.assert_asked(uid, refused=code)
        refused = item.payload["refused"]
        self.assertEqual(
            refused,
            {"code": code, "message": refused["message"], "by": phase6.ADMIN_EMAIL, "live": live,
             "values": {"first_name": "Dee", "last_name": "Hubmade", "work_email": DEE, "alias_email": None}},
        )
        self.assertTrue(refused["message"])

    def test_not_decided_refused_a_run_then_on_is_still_asked(self) -> None:
        """The owner's case (2026-12-28)."""
        uid = self.clicked(422, "invalid_value")
        self.assertIsNone(self.user(uid).send_to_airtable)
        self.assert_kept(uid, "invalid_value")
        self.run_()
        self.assert_kept(uid, "invalid_value")
        self.admin_edit(uid, send_to_airtable=True)
        for _ in range(2):
            self.run_()
            self.assert_kept(uid, "invalid_value")
        self.assertEqual(self.sink.writes(), [])
        self.edit_user(uid, last_name="Corrected")
        self.run_()
        self.assertEqual(self.posted(), [cells("Dee", "Corrected", DEE)])
        self.assert_created(uid)

    def test_every_answer_about_the_person_counts(self) -> None:
        for how, code in ((FORBIDDEN_FIELDS, "field_not_writable"), ((403, {}), "middleware_refused"), (405, "operation_not_allowed")):
            with self.subTest(code):
                self.tearDown()
                self.setUp()
                self.assert_kept(self.clicked(how, code), code)

    def test_the_duplicate_check_counts(self) -> None:
        for live in (True, False):
            with self.subTest(live=live):
                self.tearDown()
                self.setUp()
                self.go(live=live)
                uid = self.on("Dee", "Hubmade", email=DEE, send=None)
                self.run_()
                self.add_air_person(9, "Dee H.", work=DEE)
                self.refused(self.hub_item(uid).id, "airtable_record_exists")
                self.assert_kept(uid, "airtable_record_exists", live=live)

    def test_a_simulated_one_does_not_block_the_first_live_run(self) -> None:
        self.go(live=False)
        uid = self.on("Dee", "Hubmade", email=DEE, send=None)
        self.run_()
        self.add_air_person(9, "Dee H.", work=DEE)
        self.refused(self.hub_item(uid).id, "airtable_record_exists")
        self.tables[phase6.T_USERS]["records"].pop()  # gone from Airtable again
        self.admin_edit(uid, send_to_airtable=True)
        self.run_()
        self.assert_kept(uid, "airtable_record_exists", live=False)
        self.assertIsNone(self.person_marker(uid))  # not tried while switched off
        self.switch_users()
        self.run_()
        self.assert_created(uid)

    def test_what_is_not_a_refusal_leaves_nothing_and_the_run_sends(self) -> None:
        cases = {"429": 429, "401": 401}
        for name, how in cases.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                self.go()
                uid = self.on("Dee", "Hubmade", email=DEE, send=None)
                self.run_()
                self.sink.fail["POST"] = how
                self.refused(self.hub_item(uid).id, middleware_sink.AIRTABLE_BUSY if how == 429 else middleware_sink.MIDDLEWARE_KEY_REFUSED)
                self.sink.fail.clear()
                self.assert_asked(uid)
                self.admin_edit(uid, send_to_airtable=True)
                self.run_()
                self.assert_created(uid)

    def test_a_stale_click_and_missing_names_and_an_unclear_reply_leave_nothing(self) -> None:
        self.go()
        uid = self.on("Dee", "Hubmade", email=DEE, send=None)
        self.run_()
        item = self.hub_item(uid)
        self.edit_user(uid, name="Else")
        self.refused(item.id, "item_stale")
        self.assertNotIn("refused", self.fresh(item.id).payload)
        self.run_()
        with mock.patch.object(two_way, "_person_values", return_value={"first_name": None, "last_name": None, "work_email": DEE, "alias_email": None}), \
                mock.patch.object(two_way, "offers_accept_hub", return_value=True):
            row = self.fresh(item.id)
            row.payload = {**row.payload, "first_name": None, "last_name": None}
            self.db.commit()
            self.refused(item.id, two_way.NAMES_MISSING)
        self.assertNotIn("refused", self.fresh(item.id).payload)
        self.run_()
        self.sink.fail["POST"] = requests.Timeout("slow")
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.assertNotIn("refused", self.fresh(item.id).payload)
        self.assertEqual(self.person_marker(uid)["outcome"], "unknown")

    def test_only_an_item_still_open_keeps_it(self) -> None:
        uid = self.clicked(422, "invalid_value")
        item = self.hub_item(uid)
        exc = two_way.AirtableSyncError("invalid_value", "No.", status=422)
        two_way._keep_person_refusal(exc, item, live=True, actor_email="x@renphil.org")
        item.status, item.resolution = "resolved", "keep_hub"
        self.db.commit()
        exc.after_rollback(self.db)
        self.db.commit()
        self.assertEqual(self.fresh(item.id).payload["refused"]["by"], phase6.ADMIN_EMAIL)  # the first one, untouched


class FailureTests(RunsFixture):
    def test_a_general_failure_stops_the_writes_not_the_run(self) -> None:
        self.go()
        uids = [self.on("One"), self.on("Two")]
        self.sink.fail["POST"] = 429
        run = self.run_()
        self.assertEqual(self.counts(run, "users"), {"additions_failed": 1, "additions_deferred": 1})
        self.assertEqual(self.stopped(run), [(middleware_sink.AIRTABLE_BUSY, "sync run")])
        self.assertEqual(self.items(KIND), [])
        self.sink.fail.clear()
        self.run_()
        for uid in uids:
            self.assert_created(uid)

    def test_an_unclear_reply_is_never_sent_again_by_itself(self) -> None:
        self.go()
        first, second = self.on("First"), self.on("Second")
        self.backdate(UserV2, first, 30)
        self.sink.fail["POST"] = requests.Timeout("slow")
        run = self.run_()
        self.assertEqual(self.stopped(run), [(middleware_sink.OUTCOME_UNKNOWN, "sync run")])
        self.assertEqual((self.person_marker(first)["outcome"], self.person_marker(first)["run_id"]), ("unknown", run.id))
        self.assertEqual(self.items(KIND), [])
        self.sink.fail.clear()
        self.sink.calls.clear()
        for _ in range(2):
            self.run_()
        self.assertEqual([c[FIRST] for c in self.posted()], ["Second"])
        self.assert_created(second)
        self.assert_asked(first)
        self.admin_edit(first, send_to_airtable=False)
        self.run_()
        self.admin_edit(first, send_to_airtable=True)  # turning it on again is not a new decision
        self.run_()
        self.assert_asked(first)
        self.assertEqual(len(self.posted()), 1)

    def test_an_unclear_reply_links_if_the_row_turns_up(self) -> None:
        self.go()
        uid = self.on("Dee", "Hubmade", email=DEE)
        self.sink.fail["POST"] = requests.Timeout("slow")
        self.run_()
        self.sink.fail.clear()
        self.add_air_person(9, "Dee Hubmade", work=DEE, first="Dee", last="Hubmade")
        self.run_()
        self.assertEqual(self.user(uid).airtable_record_id, NEW)
        self.assertEqual(len(self.posted()), 1)

    def test_a_crash_after_the_create_makes_no_second_row(self) -> None:
        self.go()
        uid = self.on("Dee", "Hubmade", email=DEE)
        with mock.patch.object(two_way, "_link_created_user", side_effect=RuntimeError("boom")):
            run = self.run_()
        self.assertEqual([r[0] for r in self.stopped(run)], ["unexpected_error"])
        self.run_()
        self.assertIsNotNone(self.user(uid).airtable_record_id)  # by the address
        self.assertEqual(len(self.posted()), 1)

    def test_the_limit_oldest_first_simulated_ones_too(self) -> None:
        self.settings.AIRTABLE_SYNC_AUTO_ADD_MAX = 1
        for live, count in ((False, "additions_simulated"), (True, "additions_sent")):
            with self.subTest(live=live):
                self.tearDown()
                self.setUp()
                self.settings.AIRTABLE_SYNC_AUTO_ADD_MAX = 1
                self.go(live=live)
                young, old = self.on("Young"), self.on("Old")
                self.backdate(UserV2, old, 30)
                run = self.run_()
                self.assertEqual(self.counts(run, "users"), {count: 1, "additions_deferred": 1})
                self.assertEqual((self.items(KIND), self.person_rec(young), self.user(young).airtable_record_id), ([], None, None))
                self.assertEqual(self.counts(self.run_(), "users"), {count: 1})
                self.assertTrue(self.user(young).airtable_record_id if live else self.person_marker(young))

    def during(self, change) -> tuple[int, object]:
        """`change(uid)` is made after the scan, before the send."""
        self.go()
        uid = self.on()
        real = two_way.send_user_added

        def send(db, **kw):
            change(uid)
            return real(db, **kw)

        with mock.patch.object(two_way, "send_user_added", send):
            run = self.run_()
        self.assertEqual(self.user_posts(), [])
        self.assertEqual(self.counts(run, "users"), {"additions_deferred": 1})
        self.assertEqual(len(self.run_logs(run, "addition_hub_changed")), 1)
        self.assertEqual(self.items(KIND), [])
        return uid, run

    def test_an_edit_during_the_run_is_deferred(self) -> None:
        uid, _run = self.during(lambda uid: self.admin_edit(uid, first_name="Samuel"))
        self.run_()
        self.assertEqual(self.posted(), [cells("Samuel", "Hub", "sam@renphil.org")])
        self.assert_created(uid)

    def test_set_to_not_decided_during_the_run_is_not_sent(self) -> None:
        uid, _run = self.during(lambda uid: self.admin_edit(uid, send_to_airtable=None))
        self.run_()
        self.assert_asked(uid)

    def test_switched_off_during_the_run_is_not_sent(self) -> None:
        self.during(lambda uid: self.admin_edit(uid, send_to_airtable=False))

    def test_an_address_already_in_airtable_is_only_read_then_an_item(self) -> None:
        for held in ({"work": "sam@renphil.org"}, {"work": "x@renphil.org", "alias": "sam@renphil.org"}):
            with self.subTest(held):
                self.tearDown()
                self.setUp()
                self.go()
                uid = self.on()
                real = airtable_writer.AirtableWriter.create_user

                def create(writer, *args, _held=held):
                    self.add_air_person(9, "Somebody Else", **_held)  # since this run's read
                    return real(writer, *args)

                with mock.patch.object(airtable_writer.AirtableWriter, "create_user", create):
                    self.run_()
                self.assertEqual(set(methods(self.sink.calls)), {"GET"})
                self.assert_asked(uid, refused="airtable_record_exists")


class DirectSourceRunTests(PeopleRuns, People, RowsFixture):
    def test_the_writes_stop_once_and_nothing_is_sent(self) -> None:
        self.ready()
        self.switch_users()
        self.on("One")
        self.on("Two")
        with mock.patch.object(two_way, "SINK_FACTORY", None):
            run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(self.stopped(run), [(airtable_reader.TWO_WAY_SOURCE_CODE, "sync run")])
        self.assertEqual(self.counts(run, "users"), {"additions_failed": 1, "additions_deferred": 1})
        self.assertEqual((self.sink.calls, self.items(KIND)), ([], []))


if __name__ == "__main__":
    phase6.unittest.main()
