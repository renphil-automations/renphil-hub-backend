"""
Airtable 2-way sync, after the middleware (plan_airtable_middleware_2026-12-10
§5.3, phase C-2, second half): what a RUN does with the markers a write left.

  - the settle rule: an `unknown` marker (the create's answer never came, or
    its row could not be linked) waits for the first run that STARTED after
    the send and whose step did not fail. That run's read tells: the row is
    there (linked by the ordinary 1-way matching) or it is not (the entry
    ends, the slim `sent_once` stays, the thing is asked about again with
    Accept Hub; a run never sends it by itself);
  - `latest_airtable["row_ids"]` of a pair's record;
  - old data (entries of the bridge design) is ignored, never acted on;
  - `scripts/cleanup_two_way_sent_markers.py`: its pure transformation only.
    The script itself is never run here, and no database is touched.

Reuses the 2-way fixtures (real runner, steps and router, a fake reader, the
real sink over an in-memory middleware). Airtable is never called.

Run (from renphil-hub-backend/, with the venv python):
    PYTHONPATH=. .venv/Scripts/python.exe -m unittest tests.test_airtable_sync_two_way_settle
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import ALL_STEPS, T_CLUSTERS, T_PROGRAMS, T_ROLES  # noqa: E402

import copy  # noqa: E402
import re  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest import mock  # noqa: E402

import requests  # noqa: E402

from tests.test_airtable_sync_middleware import SETTINGS as DIRECT_SETTINGS  # noqa: E402
from tests.test_airtable_sync_middleware import MiddlewareRunCase, airtable_tables, entity_source, mw_tables  # noqa: E402
from tests.test_airtable_sync_phase2 import FakeSource  # noqa: E402
from tests.test_airtable_sync_two_way_additions import Line  # noqa: E402
from tests.test_airtable_sync_two_way_assignment_rows import (  # noqa: E402
    ADDED,
    CONFIRM,
    GONE,
    MOVED,
    OTHER_ID,
    P3,
    MoveFixture,
    PutBackFixture,
    RowsFixture,
)
from tests.test_airtable_sync_two_way_assignments import CHANGED, P1, P2, REMOVED, key, rowid  # noqa: E402
from tests.test_airtable_sync_two_way_hr import R, TwoWayHrFixture  # noqa: E402
from tests.test_airtable_sync_two_way_new_scopes import HUB_ADDED, NewScopeFixture  # noqa: E402
from tests.test_airtable_sync_two_way_scopes import ADMIN_EMAIL, C_SPACE, STEPS, _cluster, _program  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncRecordV2, AirtableSyncRunV2  # noqa: E402
from app.db_v2.models.scope import ScopeV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.services import rbac_assignment_service  # noqa: E402
from app.services.airtable_sync import designations, middleware_sink, program_roles_step, scopes_step, sent_markers, two_way  # noqa: E402
from scripts import cleanup_two_way_sent_markers as cleanup_script  # noqa: E402

CONFIRMED = "airtable_write_confirmed"
NOT_CREATED = sent_markers.ACTION_NOT_CREATED
UNKNOWN_COUNT = sent_markers.COUNT_UNKNOWN
APP = Path(__file__).resolve().parents[1] / "app"


class Markers:
    """Helpers on any 2-way fixture: a `hub:` record's marker and its time."""

    HUB_ENTITY = "assignment_hub"

    def hub_sent(self, hub_id: int) -> dict | None:
        rec = self.hub_rec(hub_id)
        return rec.hub_sent if rec is not None else None

    def sent_at(self, hub_id: int, minutes: int) -> None:
        """Say the marker was sent `minutes` from now (negative: ago)."""
        rec = self.hub_rec(hub_id)
        entry = dict(rec.hub_sent[sent_markers.ROW])
        entry["at"] = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        rec.hub_sent = {**rec.hub_sent, sent_markers.ROW: entry}
        self.db.commit()

    def assert_ended(self, hub_id: int, reason: str) -> None:
        sent = self.hub_sent(hub_id)
        self.assertEqual(list(sent), [sent_markers.SENT_ONCE], sent)
        self.assertEqual(sent[sent_markers.SENT_ONCE]["reason"], reason)
        self.assertEqual(sorted(sent[sent_markers.SENT_ONCE]), ["at", "reason"])  # slim: no row id, no value

    def failing_run(self, cls, method: str) -> AirtableSyncRunV2:
        with mock.patch.object(cls, method, side_effect=RuntimeError("the step broke")):
            run = self.run_any(self.STEPS_RUN)
        self.assertEqual(run.status, "failed")
        return run


# ─────────────────────────────────────────────────────────────────────────────
# The names (decision 13)
# ─────────────────────────────────────────────────────────────────────────────


class NameTests(phase6.unittest.TestCase):
    def test_the_approved_names(self) -> None:
        self.assertEqual(sent_markers.ACTION_OUTCOME_UNKNOWN, "airtable_write_outcome_unknown")
        self.assertEqual(sent_markers.ACTION_NOT_CREATED, "airtable_write_not_created")
        self.assertEqual(sent_markers.COUNT_UNKNOWN, "airtable_writes_unknown")
        self.assertEqual(sent_markers.ROW_IDS, "row_ids")

    def test_an_outcome_of_any_other_type_is_no_marker_never_an_error(self) -> None:
        for odd in (["unknown"], {"unknown": 1}, ("unknown",), 1, True, None, 1.5, b"unknown"):
            self.assertIsNone(sent_markers.marker_of({"row": {"outcome": odd}}), odd)
        for odd in (None, "row", ["row"], 3, {"row": None}, {"row": []}, {"row": "unknown"}):
            self.assertIsNone(sent_markers.marker_of(odd), odd)
        self.assertEqual(sent_markers.marker_of({"row": {"outcome": "unknown"}}), {"outcome": "unknown"})

    def test_sent_before(self) -> None:
        run = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
        before = sent_markers.sent_before
        self.assertTrue(before({"at": "2026-12-14T11:59:59+00:00"}, run))
        self.assertTrue(before({"at": "2026-12-14T11:59:59"}, run))  # no zone: UTC
        self.assertTrue(before({"at": "2026-12-14T11:59:59+00:00"}, run.replace(tzinfo=None)))
        self.assertFalse(before({"at": "2026-12-14T12:00:00+00:00"}, run))  # the same instant: wait
        self.assertFalse(before({"at": "2026-12-14T12:00:01+00:00"}, run))
        # Unreadable or missing: the entry keeps waiting, it is never ended.
        for entry in ({"at": "yesterday"}, {"at": None}, {"at": 5}, {}, None, "x"):
            self.assertFalse(before(entry, run), entry)
        self.assertFalse(before({"at": "2026-12-14T11:59:59+00:00"}, None))


# ─────────────────────────────────────────────────────────────────────────────
# Program Roles: a create (an assignment made by hand)
# ─────────────────────────────────────────────────────────────────────────────


class RoleSettleTests(Markers, Line, RowsFixture):
    STEPS_RUN = ALL_STEPS

    def unknown(self) -> tuple[AirtableSyncItemV2, int]:
        """Cy's hand-made Program Lead on Ocean Lab, Accept Hub clicked, the
        create's answer never came."""
        item, aid = self.added()
        self.switch()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        self.assertEqual(self.marker(aid)["outcome"], "unknown")
        return item, aid

    def test_not_seen_by_the_next_run_it_ends_and_is_asked_again(self) -> None:
        item, aid = self.unknown()
        run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertIsNone(self.marker(aid))
        self.assert_ended(aid, sent_markers.REASON_NOT_CREATED)
        (row,) = self.logs(run, NOT_CREATED)
        self.assertEqual((row.airtable_record_id, row.old_value, row.new_value), (key(3, P2), "added", "timeout"))
        self.assertNotIn(UNKNOWN_COUNT, self.pr(run))
        self.assertNotIn("airtable_writes_pending", self.pr(run))
        self.assertEqual(self.logs(run, CONFIRMED), [])
        # Asked about, with Accept Hub; the run itself sent nothing.
        again = self.item(ADDED, key(3, P2))
        self.assertIn("accept_hub", self.listed_choices(again.id))
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.assignment(aid).source, "manual")
        self.assertIsNone(self.pair_rec(3, P2))
        # The next runs are quiet about it: still asked, never sent.
        run = self.sync()
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(len(self.creates()), 1)
        self.assert_ended(aid, sent_markers.REASON_NOT_CREATED)

    def test_a_row_in_the_read_is_seen_even_when_the_marker_is_newer_than_the_run(self) -> None:
        # The click's answer timed out while a run was starting: the marker
        # is later than the run's start, the run's read shows the row, and
        # the admin deleted the assignment meanwhile. Never given back.
        _item, aid = self.unknown()
        self.sent_at(aid, 60)
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.add_row(90, R(3), P2, "Program Lead")
        run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(self.roles_of(3, P2), [])
        self.assertEqual(self.logs(run, "assignment_created", key(3, P2)), [])
        self.assertEqual(self.open_kinds(3, P2), [REMOVED])
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(len(self.logs(run, CONFIRMED)), 1)

    def test_a_marker_newer_than_the_run_whose_row_is_not_in_the_read_still_waits(self) -> None:
        _item, aid = self.unknown()
        self.sent_at(aid, 60)
        run = self.sync()
        self.assertEqual(self.marker(aid)["outcome"], "unknown")
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(self.pr(run)[UNKNOWN_COUNT], 1)

    def test_accept_hub_after_it_ended_sends_it(self) -> None:
        _item, aid = self.unknown()
        self.sync()
        self.answer_ok(self.item(ADDED, key(3, P2)).id)
        self.assertEqual(len(self.creates()), 2)
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.pair_rec(3, P2).managed_assignment_id, aid)
        self.assertIsNone(self.hub_rec(aid))

    def test_seen_by_the_next_run_it_is_linked_by_the_ordinary_matching(self) -> None:
        item, aid = self.unknown()
        new_row = self.add_row(90, R(3), P2, "Program Lead")  # the row was made after all
        run = self.sync()
        self.assertIsNone(self.hub_rec(aid))
        pair = self.pair_rec(3, P2)
        self.assertEqual((pair.managed_assignment_id, self.assignment(aid).source), (aid, "airtable_sync"))
        self.assertEqual(pair.latest_airtable[sent_markers.ROW_IDS], [new_row])
        (row,) = self.logs(run, CONFIRMED)
        self.assertEqual((row.airtable_record_id, row.old_value), (key(3, P2), "added"))
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(self.items(ADDED), [])
        self.db.expire_all()
        self.assertNotEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(len(self.roles_of(3, P2)), 1)  # no duplicate assignment

    def test_seen_with_another_designation_ends_it_and_sends_nothing(self) -> None:
        _item, aid = self.unknown()
        self.add_row(90, R(3), P2, "Member")  # the pair is there, with another role
        run = self.sync()
        self.assertIsNone(self.marker(aid))
        self.assertEqual(len(self.logs(run, CONFIRMED)), 1)
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(len(self.creates()), 1)
        # The pair is adopted for THAT assignment: its role is neither
        # replaced nor doubled, the base is what Airtable shows, and the
        # difference is asked about as a Hub-side change.
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(self.roles_of(3, P2), [(self.lead_role, "airtable_sync")])
        pair = self.pair_rec(3, P2)
        self.assertEqual((pair.managed_assignment_id, pair.base["role_id"]), (aid, self.member_role))
        self.assertEqual(self.open_kinds(3, P2), [CHANGED])
        for _ in range(2):
            self.sync()
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.roles_of(3, P2), [(self.lead_role, "airtable_sync")])

    def test_a_run_that_started_before_the_send_does_not_settle_it(self) -> None:
        _item, aid = self.unknown()
        self.sent_at(aid, 60)  # sent "after" every run that follows
        entry = self.marker(aid)
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.marker(aid), entry)
            self.assertEqual(self.pr(run)[UNKNOWN_COUNT], 1)
            self.assertNotIn("airtable_writes_pending", self.pr(run))
            self.assertEqual(self.logs(run, NOT_CREATED), [])
            self.assertEqual([r.old_value for r in self.logs(run, "airtable_write_pending")], ["unknown"])
        self.assertEqual(len(self.creates()), 1)
        self.sent_at(aid, -60)
        run = self.sync()
        self.assertNotIn(UNKNOWN_COUNT, self.pr(run))
        self.assert_ended(aid, sent_markers.REASON_NOT_CREATED)

    def test_a_seen_pair_is_settled_even_by_a_run_that_started_before_the_send(self) -> None:
        # (Rewritten: was "..._is_not_settled_by_a_run_that_started_before_
        # the_send". A row in the read proves it exists, whenever the marker
        # was written; only "not created" needs a later run.)
        _item, aid = self.unknown()
        self.sent_at(aid, 60)
        self.add_row(90, R(3), P2, "Program Lead")
        run = self.sync()
        self.assertEqual(len(self.logs(run, CONFIRMED)), 1)
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(self.pair_rec(3, P2).managed_assignment_id, aid)  # the marker's own assignment, no new one
        self.assertEqual(self.roles_of(3, P2), [(self.lead_role, "airtable_sync")])
        self.assertEqual(len(self.creates()), 1)

    def test_a_time_that_cannot_be_read_keeps_it_waiting(self) -> None:
        _item, aid = self.unknown()
        rec = self.hub_rec(aid)
        rec.hub_sent = {sent_markers.ROW: {**rec.hub_sent[sent_markers.ROW], "at": "some time ago"}}
        self.db.commit()
        run = self.sync()
        self.assertEqual(self.marker(aid)["outcome"], "unknown")
        self.assertEqual(self.pr(run)[UNKNOWN_COUNT], 1)
        self.assertEqual(len(self.creates()), 1)

    def test_a_preview_settles_nothing(self) -> None:
        _item, aid = self.unknown()
        entry = self.marker(aid)
        run = self.sync(preview=True)
        self.assertEqual(self.marker(aid), entry)
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.sync()
        self.assert_ended(aid, sent_markers.REASON_NOT_CREATED)

    def test_a_step_that_fails_leaves_the_entry_untouched(self) -> None:
        _item, aid = self.unknown()
        entry = self.marker(aid)
        run = self.failing_run(program_roles_step._ProgramRolesStep, "scan_added")
        self.assertEqual(self.marker(aid), entry)
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(len(self.creates()), 1)
        # The first run that does not fail settles it.
        run = self.sync()
        self.assertEqual(len(self.logs(run, NOT_CREATED)), 1)
        self.assert_ended(aid, sent_markers.REASON_NOT_CREATED)

    def test_a_row_that_could_not_be_linked_is_linked_by_the_next_run(self) -> None:
        item, aid = self.added()
        self.switch()
        self.sink.created_record_id = OTHER_ID  # the create answers another id than the row's
        self.answer_ok(item.id)
        self.assertEqual((self.marker(aid)["outcome"], self.marker(aid)["cause"]), ("unknown", sent_markers.CAUSE_NOT_LINKED))
        run = self.sync()
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual((self.pair_rec(3, P2).managed_assignment_id, self.assignment(aid).source), (aid, "airtable_sync"))
        self.assertEqual(len(self.logs(run, CONFIRMED)), 1)
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.items(ADDED), [])

    def test_the_assignment_deleted_meanwhile_drops_the_record(self) -> None:
        _item, aid = self.unknown()
        self.db.delete(self.assignment(aid))
        self.db.commit()
        self.sync()
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.roles_of(3, P2), [])

    # ── the row exists, and an admin changed the assignment meanwhile ────
    # (HEAD's rule for a row adopted by its copy row id, now by its pair:
    # the pair is adopted for THAT assignment, nothing is ever inserted.)

    def not_linked(self) -> tuple[AirtableSyncItemV2, int]:
        """The same create, answered, but its row could not be linked (the
        Record ID safety rule): the row IS in Airtable."""
        item, aid = self.added()
        self.switch()
        self.sink.created_record_id = OTHER_ID
        self.answer_ok(item.id)
        self.assertEqual((self.marker(aid)["outcome"], self.marker(aid)["cause"]), ("unknown", sent_markers.CAUSE_NOT_LINKED))
        return item, aid

    def delete_assignment(self, aid: int) -> None:
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()

    def assert_not_given_back(self, aid: int, run) -> None:
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(self.roles_of(3, P2), [])  # nothing is granted
        self.assertEqual(self.logs(run, "assignment_created", key(3, P2)), [])
        self.assertEqual(self.open_kinds(3, P2), [REMOVED])  # asked: removed in the Hub
        pair = self.pair_rec(3, P2)
        self.assertEqual((pair.managed_assignment_id, pair.base["role_id"]), (None, self.lead_role))
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(len(self.logs(run, CONFIRMED)), 1)
        self.assertEqual(len(self.creates()), 1)
        for _ in range(2):  # nor by any later run
            self.sync()
            self.assertEqual(self.roles_of(3, P2), [])
            self.assertEqual(self.open_kinds(3, P2), [REMOVED])

    def test_the_assignment_deleted_meanwhile_is_not_given_back(self) -> None:
        _item, aid = self.unknown()
        self.delete_assignment(aid)
        self.add_row(90, R(3), P2, "Program Lead")  # the row was made after all
        self.assert_not_given_back(aid, self.sync())

    def test_the_assignment_of_a_not_linked_row_deleted_meanwhile_is_not_given_back(self) -> None:
        _item, aid = self.not_linked()
        self.delete_assignment(aid)
        self.assert_not_given_back(aid, self.sync())

    def test_a_one_way_run_does_not_give_it_back_either(self) -> None:
        _item, aid = self.unknown()
        self.delete_assignment(aid)
        self.add_row(90, R(3), P2, "Program Lead")
        self.set_mode("one_way")
        run = self.sync()
        self.assertEqual(self.roles_of(3, P2), [])
        self.assertEqual(self.logs(run, "assignment_created", key(3, P2)), [])
        self.assertEqual(self.pair_rec(3, P2).managed_assignment_id, None)
        self.assertIsNone(self.hub_rec(aid))
        self.sync()
        self.assertEqual(self.roles_of(3, P2), [])

    def assert_adopted_and_asked_about(self, aid: int, run) -> None:
        # THAT assignment (not a second one beside it), its role kept.
        self.assertEqual(self.roles_of(3, P2), [(self.advisor_role, "airtable_sync")])
        self.assertEqual(self.logs(run, "assignment_created", key(3, P2)), [])
        pair = self.pair_rec(3, P2)
        self.assertEqual((pair.managed_assignment_id, pair.base["role_id"]), (aid, self.lead_role))  # Rule 1
        self.assertEqual(self.open_kinds(3, P2), [CHANGED])
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(len(self.creates()), 1)
        self.sync()
        self.assertEqual(self.roles_of(3, P2), [(self.advisor_role, "airtable_sync")])

    def test_a_role_changed_meanwhile_is_adopted_by_its_pair_and_asked_about(self) -> None:
        _item, aid = self.unknown()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.add_row(90, R(3), P2, "Program Lead")
        self.assert_adopted_and_asked_about(aid, self.sync())

    def test_a_role_changed_after_a_not_linked_row_is_adopted_by_its_pair_and_asked_about(self) -> None:
        _item, aid = self.not_linked()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.assert_adopted_and_asked_about(aid, self.sync())

    def test_deleted_meanwhile_but_held_otherwise_adopts_the_identical_row(self) -> None:
        _item, aid = self.unknown()
        self.delete_assignment(aid)
        other = self.give_by_hand(3, self.lead_role, P2)
        self.add_row(90, R(3), P2, "Program Lead")
        self.sync()
        self.assertEqual(self.roles_of(3, P2), [(self.lead_role, "airtable_sync")])
        self.assertEqual(self.pair_rec(3, P2).managed_assignment_id, other)
        self.assertIsNone(self.hub_rec(aid))

    def test_a_seen_pair_that_is_held_keeps_its_marker_until_it_is_compared(self) -> None:
        _item, aid = self.unknown()
        self.delete_assignment(aid)
        self.add_row(90, R(3), P2, "Program Lead")
        twin = self.add_row(91, R(3), P2, "Program Lead")  # a duplicate pair: held, not compared
        entry = self.marker(aid)
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.marker(aid), entry)  # not ended: its row is there, its pair not linked yet
            self.assertEqual(self.pr(run)[UNKNOWN_COUNT], 1)
            self.assertEqual(self.logs(run, CONFIRMED) + self.logs(run, NOT_CREATED), [])
            self.assertEqual(self.roles_of(3, P2), [])
        self.drop_row(twin)
        run = self.sync()
        self.assertNotIn(UNKNOWN_COUNT, self.pr(run))
        self.assertEqual(self.roles_of(3, P2), [])  # compared now: still not given back
        self.assertEqual(self.logs(run, "assignment_created", key(3, P2)), [])
        self.assertIn(REMOVED, self.open_kinds(3, P2))
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(len(self.creates()), 1)

    def test_a_preview_reads_the_deleted_assignment_as_a_real_run_would(self) -> None:
        _item, aid = self.unknown()
        self.delete_assignment(aid)
        self.add_row(90, R(3), P2, "Program Lead")
        entry = self.marker(aid)
        run = self.sync(preview=True)
        self.assertEqual(self.logs(run, "assignment_created", key(3, P2)), [])  # it would not be given back
        self.assertEqual(self.marker(aid), entry)  # and a preview settles nothing
        self.assertIsNone(self.pair_rec(3, P2))
        self.assertEqual(self.roles_of(3, P2), [])


class RoleAutomaticTests(Markers, Line, RowsFixture):
    """Automatic additions (2-way since): an entry that ended is an item, a
    run never sends it by itself again."""

    STEPS_RUN = ALL_STEPS

    def test_an_ended_entry_is_never_automatic_again(self) -> None:
        self.ready()
        self.since()
        self.switch()
        aid = self.give_by_hand(3, self.lead_role, P2)
        self.sink.fail["POST"] = requests.Timeout("no answer")
        first = self.sync()
        self.sink.fail.clear()
        self.assertEqual((self.marker(aid)["outcome"], self.marker(aid)["run_id"]), ("unknown", first.id))
        # The run that sent it started before the send: it did not settle it.
        self.assertEqual(self.logs(first, NOT_CREATED), [])
        self.sink.calls.clear()
        # The run that ends it asks about it at once: it does not try to
        # send it again (which the send's own check would only defer, with
        # no item until the run after).
        second = self.sync()
        self.assertEqual(len(self.logs(second, NOT_CREATED)), 1)
        self.assertEqual(self.counts(second, "program_roles"), {})
        self.assertEqual(self.logs(second, "addition_hub_changed"), [])
        self.assertEqual([i.airtable_record_id for i in self.items(ADDED)], [key(3, P2)])
        self.assertEqual(self.pr(second)["hub_assignments_added"], 1)
        for _ in range(3):
            self.sync()
        self.assertEqual(self.creates(), [])
        self.assert_ended(aid, sent_markers.REASON_NOT_CREATED)
        self.assertEqual([i.airtable_record_id for i in self.items(ADDED)], [key(3, P2)])
        # Only the click sends it.
        self.answer_ok(self.item(ADDED, key(3, P2)).id)
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.pair_rec(3, P2).managed_assignment_id, aid)


# ─────────────────────────────────────────────────────────────────────────────
# Program Roles: a put-back and a move
# ─────────────────────────────────────────────────────────────────────────────


class PutBackSettleTests(Markers, Line, PutBackFixture):
    STEPS_RUN = ALL_STEPS

    def unknown(self) -> tuple[AirtableSyncItemV2, int]:
        item = self.gone()
        aid = self.rec(1, P2).managed_assignment_id
        self.switch()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        self.assertEqual((self.marker(aid)["outcome"], self.marker(aid)["kind"]), ("unknown", "put_back"))
        return item, aid

    def test_not_seen_it_ends_and_the_gone_row_is_asked_about_again(self) -> None:
        _item, aid = self.unknown()
        run = self.sync()
        self.assert_ended(aid, sent_markers.REASON_NOT_CREATED)
        self.assertEqual([r.old_value for r in self.logs(run, NOT_CREATED)], ["put_back"])
        again = self.item(GONE, key(1, P2))
        self.assertIn("accept_hub", self.listed_choices(again.id))
        self.assertEqual(len(self.creates()), 1)
        # Nothing was decided for the admin: the Hub role is still there.
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.rec(1, P2).managed_assignment_id, aid)
        # And the click works again.
        self.answer_ok(again.id)
        self.assertEqual(len(self.creates()), 2)
        self.assertIsNone(self.marker(aid))

    def test_seen_it_is_over_and_nothing_is_asked(self) -> None:
        _item, aid = self.unknown()
        new_row = self.add_row(92, R(1), P2, "Advisor")  # the row was made after all
        run = self.sync()
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(len(self.logs(run, CONFIRMED)), 1)
        self.assertEqual(self.items(GONE), [])
        rec = self.rec(1, P2)
        self.assertEqual((rec.managed_assignment_id, rec.latest_airtable[sent_markers.ROW_IDS]), (aid, [new_row]))
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(len(self.creates()), 1)

    def test_the_hub_row_removed_meanwhile_is_not_given_back(self) -> None:
        _item, aid = self.unknown()
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.add_row(92, R(1), P2, "Advisor")  # the row was made after all
        run = self.sync()
        self.assertEqual(self.roles_of(1, P2), [])
        self.assertEqual(self.logs(run, "assignment_created", key(1, P2)), [])
        self.assertEqual(self.open_kinds(1, P2), [REMOVED])
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual(len(self.creates()), 1)

    def test_while_it_waits_nothing_is_asked_retired_or_removed(self) -> None:
        _item, aid = self.unknown()
        self.sent_at(aid, 60)
        run = self.sync()
        self.assertEqual(self.pr(run)[UNKNOWN_COUNT], 1)
        self.assertEqual(self.marker(aid)["outcome"], "unknown")
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.rec(1, P2).managed_assignment_id, aid)
        self.assertEqual(len(self.creates()), 1)


class MoveSettleTests(Markers, Line, MoveFixture):
    STEPS_RUN = ALL_STEPS

    def unknown(self) -> tuple[AirtableSyncItemV2, int]:
        item, aid = self.moved()
        self.switch()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN, CONFIRM)
        self.sink.fail.clear()
        self.assertEqual((self.marker(aid)["outcome"], self.marker(aid)["kind"]), ("unknown", "move"))
        return item, aid

    def test_an_assignment_another_pair_agrees_on_now_stays_that_pairs(self) -> None:
        # Unknown marker for (Cy, Ocean Lab). The admin then moves that
        # assignment to Third, where Airtable has (Cy, Third) too; the Ocean
        # Lab row was made after all. Third keeps its row; Ocean Lab's is
        # gone in the Hub and asked about.
        item, aid = self.added()
        self.switch()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=None, scope_id=self.scope_of(P3))
        self.db.commit()
        self.add_row(91, R(3), P3, "Program Lead")
        self.add_row(90, R(3), P2, "Program Lead")
        for _ in range(2):
            run = self.sync()
            self.assertEqual(run.status, "succeeded")
            third, ocean = self.pair_rec(3, P3), self.pair_rec(3, P2)
            self.assertEqual((third.managed_assignment_id, third.base["scope_id"]), (aid, self.scope_of(P3)))
            self.assertEqual((ocean.managed_assignment_id, ocean.base["scope_id"]), (None, self.scope_of(P2)))
            self.assertEqual(self.open_kinds(3, P3), [])
            self.assertEqual(self.open_kinds(3, P2), [REMOVED])
            self.assertEqual(self.roles_of(3, P2), [])
            self.assertEqual(self.roles_of(3, P3), [(self.lead_role, "airtable_sync")])
            self.assertEqual(self.assignment(aid).scope_id, self.scope_of(P3))

    def test_not_seen_it_ends_and_the_move_is_asked_about_again(self) -> None:
        _item, aid = self.unknown()
        run = self.sync()
        self.assert_ended(aid, sent_markers.REASON_NOT_CREATED)
        self.assertEqual([r.old_value for r in self.logs(run, NOT_CREATED)], ["move"])
        self.assertEqual([c[0] for c in self.sink.writes()], ["POST"])  # the run wrote nothing, deleted nothing
        self.assertEqual(len(self.air_rows(1, P1)), 1)
        again = self.item(MOVED, key(1))
        self.assertIn("accept_hub", self.listed_choices(again.id))
        self.answer_ok(again.id, data=CONFIRM)
        self.assertEqual([c[0] for c in self.sink.writes()], ["POST", "POST", "DELETE"])
        self.assertEqual(self.pair_rec(1, P3).managed_assignment_id, aid)

    def test_a_new_row_that_could_not_be_linked_is_linked_by_the_next_run(self) -> None:
        item, aid = self.moved()
        self.switch()
        self.sink.created_record_id = OTHER_ID
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.marker(aid)["cause"], sent_markers.CAUSE_NOT_LINKED)
        writes = len(self.sink.writes())
        run = self.sync()
        self.assertIsNone(self.hub_rec(aid))
        self.assertEqual((self.pair_rec(1, P3).managed_assignment_id, self.assignment(aid).source), (aid, "airtable_sync"))
        self.assertEqual(len(self.logs(run, CONFIRMED)), 1)
        self.assertEqual(len(self.sink.writes()), writes)
        self.assertEqual(len(self.roles_of(1, P3)), 1)
        self.assertEqual(self.items(MOVED), [])

    def not_linked(self) -> tuple[AirtableSyncItemV2, int]:
        """The move's click, answered: the new row is in Airtable and the old
        one deleted, but the new row could not be linked."""
        item, aid = self.moved()
        self.switch()
        self.sink.created_record_id = OTHER_ID
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual((self.marker(aid)["kind"], self.marker(aid)["cause"]), ("move", sent_markers.CAUSE_NOT_LINKED))
        return item, aid

    def assert_the_moved_row_is_not_given_back(self, aid: int, run) -> None:
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(self.roles_of(1, P3), [])  # nothing is granted on the new program
        self.assertEqual(self.roles_of(1, P1), [])  # nor given back on the old one
        self.assertEqual(self.logs(run, "assignment_created", key(1, P3)), [])
        self.assertEqual(self.open_kinds(1, P3), [REMOVED])
        self.assertEqual(self.pair_rec(1, P3).managed_assignment_id, None)
        self.assertIsNone(self.hub_rec(aid))
        self.sync()
        self.assertEqual((self.roles_of(1, P3), self.roles_of(1, P1)), ([], []))

    def test_the_moved_assignment_deleted_meanwhile_is_not_given_back(self) -> None:
        _item, aid = self.unknown()
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.add_row(97, R(1), P3, "Member")  # the new row was made after all; the old one is still there
        writes = len(self.sink.writes())
        self.assert_the_moved_row_is_not_given_back(aid, self.sync())
        self.assertEqual(len(self.sink.writes()), writes)  # a run writes nothing

    def test_the_moved_assignment_of_a_not_linked_row_deleted_meanwhile_is_not_given_back(self) -> None:
        _item, aid = self.not_linked()
        rbac_assignment_service.delete_assignment(self.db, aid)
        self.db.commit()
        self.assert_the_moved_row_is_not_given_back(aid, self.sync())

    def test_a_moved_assignment_whose_role_changed_meanwhile_is_adopted_and_asked_about(self) -> None:
        _item, aid = self.not_linked()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.lead_role, scope_id=None)
        self.db.commit()
        run = self.sync()
        self.assertEqual(self.roles_of(1, P3), [(self.lead_role, "airtable_sync")])  # THAT assignment, alone
        self.assertEqual(self.logs(run, "assignment_created", key(1, P3)), [])
        pair = self.pair_rec(1, P3)
        self.assertEqual((pair.managed_assignment_id, pair.base["role_id"]), (aid, self.member_role))
        self.assertEqual(self.open_kinds(1, P3), [CHANGED])
        self.assertIsNone(self.hub_rec(aid))

    def test_a_run_never_writes_for_a_move_whose_row_was_made_after_all(self) -> None:
        _item, aid = self.unknown()
        self.add_row(97, R(1), P3, "Member")  # the new row exists; the old one was never deleted
        for _ in range(2):
            self.sync()
        self.assertIsNone(self.marker(aid))
        self.assertEqual([c[0] for c in self.sink.writes()], ["POST"])
        self.assertEqual(len(self.air_rows(1, P1)), 1)  # a run deletes no row
        self.assertEqual(len(self.roles_of(1, P3)), 1)


# ─────────────────────────────────────────────────────────────────────────────
# Clusters and programs
# ─────────────────────────────────────────────────────────────────────────────


class ScopeMarkers(Markers):
    def hub_rec(self, scope_id: int):  # the scope fixture's, kept explicit for `Markers`
        self.db.expire_all()
        return self.db.query(AirtableSyncRecordV2).filter_by(entity="scope_hub", airtable_record_id=f"hub:{scope_id}").one_or_none()


class ScopeSettleTests(ScopeMarkers, Line, NewScopeFixture):
    STEPS_RUN = STEPS

    NEW_C = "recCLUSTERMOON001"

    def unknown(self, *, programs: bool = False) -> tuple[int, int, AirtableSyncItemV2]:
        cid, pid = self.ready()
        self.sync()
        self.switch_scopes()
        self.sink.calls.clear()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        sid = pid if programs else cid
        item = self.hub_item(sid)
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        self.assertEqual(self.marker(sid)["outcome"], "unknown")
        return cid, pid, item

    def test_not_seen_by_the_next_run_it_ends_and_is_asked_again(self) -> None:
        cid, _pid, _item = self.unknown()
        run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertIsNone(self.marker(cid))
        self.assert_ended(cid, sent_markers.REASON_NOT_CREATED)
        (row,) = self.logs(run, NOT_CREATED)
        self.assertEqual(row.airtable_record_id, f"hub:{cid}")
        self.assertNotIn(UNKNOWN_COUNT, self.step(run, "clusters"))
        self.assertNotIn("airtable_writes_pending", self.step(run, "clusters"))
        again = self.hub_item(cid)
        self.assertIn("accept_hub", self.listed_choices(again.id))
        self.assertEqual(len(self.creates()), 1)
        self.assertIsNone(self.get_scope(cid).airtable_record_id)
        run = self.sync()
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(len(self.creates()), 1)

    def test_accept_hub_after_it_ended_sends_it(self) -> None:
        cid, _pid, _item = self.unknown()
        self.sync()
        out = self.answer_ok(self.hub_item(cid).id)
        self.assertEqual(len(self.creates()), 2)
        self.assertEqual(self.get_scope(cid).airtable_record_id, out["outcome"]["airtable"]["row_id"])
        self.assertIsNone(self.hub_rec(cid))

    def test_seen_by_the_next_run_it_is_linked_by_its_name(self) -> None:
        cid, _pid, _item = self.unknown()
        clusters = self.scope_count("cluster")
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPImoon", self.NEW_C, "Moon Base"))
        run = self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, self.NEW_C)
        self.assertIsNone(self.hub_rec(cid))
        self.assertEqual(self.scope_count("cluster"), clusters)  # no duplicate
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(self.items(HUB_ADDED, rid=f"hub:{cid}"), [])  # the open item closed
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, _item.id).resolution, "auto_closed")
        self.assertEqual(len(self.creates()), 1)

    def test_seen_under_the_name_sent_after_a_hub_rename(self) -> None:
        cid, _pid, _item = self.unknown()
        clusters = self.scope_count("cluster")
        scope = self.get_scope(cid)
        scope.name = "Moon Base Renamed"  # the Hub renamed it after the send
        self.db.commit()
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPImoon", self.NEW_C, "Moon Base"))
        run = self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, self.NEW_C)
        self.assertEqual(self.scope_count("cluster"), clusters)  # no second "Moon Base"
        self.assertIsNone(self.hub_rec(cid))
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(len(self.creates()), 1)

    def sent_name_taken_twice(self) -> tuple[int, int]:
        """Sent as "Moon Base" (outcome unknown), then renamed in the Hub;
        another unlinked cluster is named "Moon Base" now, and the row the
        create made is in Airtable. Returns (the sent scope, the other)."""
        cid, _pid, _item = self.unknown()
        scope = self.get_scope(cid)
        scope.name = "Moon Base Renamed"
        self.db.commit()
        row = ScopeV2(
            key="moon_base_2", name="Moon Base", type="cluster", origin="Hub", is_universal=False, is_public=False, is_system=False,
            created_at=phase6._now(),
        )
        self.db.add(row)
        self.db.commit()
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPImoon", self.NEW_C, "Moon Base"))
        return cid, row.id

    NEW_P = "recPROGLUNARLAB01"

    def program_seen(self) -> int:
        """A Hub-made program whose create has an unknown outcome, and the
        row it made in Airtable."""
        _cid, pid, _item = self.unknown(programs=True)
        self.tables[T_PROGRAMS]["records"].append(_program("recAPIlunp", self.NEW_P, "Lunar Lab", C_SPACE))
        return pid

    def assert_never_an_alias(self) -> None:
        # The row loses its cluster and is named like the cluster "Space":
        # a hand-made program's row would be that cluster now (C2).
        fields = self.air(T_PROGRAMS, self.NEW_P)
        fields.pop("Cluster Record Id", None)
        fields["Name"] = "Space"
        run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(self.logs(run, "program_is_cluster", self.NEW_P), [])
        self.assertNotIn("is_cluster", self.rec("program", self.NEW_P).base)

    def test_a_program_linked_by_a_run_through_its_marker_is_flagged_as_the_hubs(self) -> None:
        pid = self.program_seen()
        self.sync()
        self.assertEqual(self.get_scope(pid).airtable_record_id, self.NEW_P)
        base = self.rec("program", self.NEW_P).base
        self.assertEqual((base["name"], base[scopes_step.HUB_CREATED]), ("Lunar Lab", True))
        self.assert_never_an_alias()

    def program_ambiguous(self) -> tuple[int, int]:
        pid = self.program_seen()
        scope = self.get_scope(pid)
        scope.name = "Lunar Lab Renamed"
        self.db.commit()
        row = ScopeV2(
            key="lunar_lab_2", name="Lunar Lab", type="program", origin="Hub", is_universal=False, is_public=False, is_system=False,
            created_at=phase6._now(),
        )
        self.db.add(row)
        self.db.commit()
        self.sync()
        return pid, row.id

    def test_a_program_linked_by_the_admin_through_its_marker_is_flagged_as_the_hubs(self) -> None:
        pid, _other = self.program_ambiguous()
        self.link_ambiguous(pid, self.NEW_P)
        self.assertTrue(self.rec("program", self.NEW_P).base[scopes_step.HUB_CREATED])
        self.assertIsNone(self.hub_rec(pid))
        self.sync()
        self.assertTrue(self.rec("program", self.NEW_P).base[scopes_step.HUB_CREATED])
        self.assert_never_an_alias()

    def test_a_program_without_a_marker_linked_by_the_admin_is_not_flagged(self) -> None:
        _pid, other = self.program_ambiguous()
        self.link_ambiguous(other, self.NEW_P)
        self.assertEqual(self.rec("program", self.NEW_P).base, {"name": "Lunar Lab"})

    def test_linked_base(self) -> None:
        base = scopes_step.linked_base
        flagged = {"name": "A", scopes_step.HUB_CREATED: True}
        self.assertEqual(base("A", "program", {"outcome": "unknown", "type": "program"}), flagged)
        for marker in (None, {}, {"outcome": "simulated"}, "unknown", ["unknown"]):
            self.assertEqual(base("A", "program", marker), {"name": "A"}, marker)
        for scope_type in ("cluster", None):
            self.assertEqual(base("A", scope_type, {"outcome": "unknown"}), {"name": "A"})

    def link_ambiguous(self, scope_id: int, rid: str | None = None) -> None:
        item = self.item("scope_ambiguous_match", rid or self.NEW_C)
        res = self.client.post(
            f"/v2/airtable-sync/items/{item.id}/resolve", json={"choice": "link", "data": {"scope_id": scope_id}},
            headers=self.auth(ADMIN_EMAIL),
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.db.expire_all()

    def test_a_row_with_the_sent_name_that_is_held_keeps_the_marker_waiting(self) -> None:
        cid, other = self.sent_name_taken_twice()
        for _ in range(2):
            run = self.sync()
            self.assertEqual(run.status, "succeeded")
            item = self.item("scope_ambiguous_match", self.NEW_C)
            self.assertEqual(sorted(c["scope_id"] for c in item.payload["candidates"]), sorted([cid, other]))
            # The row may be the one the create made: not "not created".
            self.assertEqual(self.marker(cid)["outcome"], "unknown")
            self.assertEqual(self.logs(run, NOT_CREATED), [])
            self.assertEqual(self.step(run, "clusters")[UNKNOWN_COUNT], 1)
            # Nothing is offered for the scope, so no second row can be made.
            self.assertEqual(self.items(HUB_ADDED, rid=f"hub:{cid}"), [])
            self.assertEqual(len(self.creates()), 1)
        # The admin says the row is the sent scope's: linked, the marker over.
        self.link_ambiguous(cid)
        self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, self.NEW_C)
        self.assertIsNone(self.hub_rec(cid))
        self.assertEqual(len(self.creates()), 1)

    def test_once_the_row_is_another_scopes_the_marker_ends(self) -> None:
        cid, other = self.sent_name_taken_twice()
        self.sync()
        self.link_ambiguous(other)
        run = self.sync()
        self.assertEqual(self.get_scope(other).airtable_record_id, self.NEW_C)
        self.assertIsNone(self.marker(cid))
        self.assert_ended(cid, sent_markers.REASON_NOT_CREATED)
        self.assertEqual(len(self.logs(run, NOT_CREATED)), 1)
        self.assertIn("accept_hub", self.listed_choices(self.hub_item(cid).id))

    def test_a_run_that_started_before_the_send_does_not_settle_it(self) -> None:
        cid, _pid, _item = self.unknown()
        self.sent_at(cid, 60)
        entry = self.marker(cid)
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.marker(cid), entry)
            self.assertEqual(self.step(run, "clusters")[UNKNOWN_COUNT], 1)
            self.assertNotIn("airtable_writes_pending", self.step(run, "clusters"))
            self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(len(self.creates()), 1)
        self.sent_at(cid, -60)
        self.sync()
        self.assert_ended(cid, sent_markers.REASON_NOT_CREATED)

    def test_a_preview_settles_nothing(self) -> None:
        cid, _pid, _item = self.unknown()
        entry = self.marker(cid)
        run = self.sync(preview=True)
        self.assertEqual(self.marker(cid), entry)
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.sync()
        self.assert_ended(cid, sent_markers.REASON_NOT_CREATED)

    def test_a_step_that_fails_leaves_the_entry_untouched(self) -> None:
        cid, _pid, _item = self.unknown()
        entry = self.marker(cid)
        run = self.failing_run(scopes_step._ScopeStep, "summary")
        self.assertEqual(self.marker(cid), entry)
        self.assertEqual(self.logs(run, NOT_CREATED), [])
        self.assertEqual(len(self.creates()), 1)
        run = self.sync()
        self.assertEqual(len(self.logs(run, NOT_CREATED)), 1)
        self.assert_ended(cid, sent_markers.REASON_NOT_CREATED)

    def test_a_program_whose_outcome_is_unknown_is_never_taken_for_a_c2_alias(self) -> None:
        _cid, pid, _item = self.unknown(programs=True)
        programs = self.scope_count("program")
        # The program row was made after all, and a cluster row with its
        # name appears too: the row is the Hub's program, not an alias.
        self.tables[T_PROGRAMS]["records"].append(_program("recAPIlunp", "recPROGLUNARLAB01", "Lunar Lab", C_SPACE))
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPIlun", "recCLUSTERLUNAR01", "Lunar Lab"))
        run = self.sync()
        self.assertEqual(self.logs(run, "program_is_cluster", "recPROGLUNARLAB01"), [])
        self.assertEqual(self.get_scope(pid).airtable_record_id, "recPROGLUNARLAB01")
        self.assertEqual(self.get_scope(pid).type, "program")
        self.assertEqual(self.scope_count("program"), programs)
        self.assertIsNone(self.hub_rec(pid))
        self.assertEqual(len(self.creates()), 1)


class ScopeAutomaticTests(ScopeMarkers, Line, NewScopeFixture):
    STEPS_RUN = STEPS

    def test_an_ended_entry_is_never_automatic_again(self) -> None:
        self.synced()
        self.since()
        self.switch_scopes()
        cid = self.make_scope("Moon Base", "cluster")
        self.sink.fail["POST"] = requests.Timeout("no answer")
        first = self.sync()
        self.sink.fail.clear()
        self.assertEqual(self.marker(cid)["outcome"], "unknown")
        self.assertEqual(self.logs(first, NOT_CREATED), [])  # its own run does not settle it
        self.sink.calls.clear()
        for _ in range(3):
            self.sync()
        self.assertEqual(self.creates(), [])
        self.assert_ended(cid, sent_markers.REASON_NOT_CREATED)
        self.assertEqual([i.airtable_record_id for i in self.items(HUB_ADDED)], [f"hub:{cid}"])
        self.answer_ok(self.hub_item(cid).id)
        self.assertEqual(len(self.creates()), 1)


# ─────────────────────────────────────────────────────────────────────────────
# row_ids (R19)
# ─────────────────────────────────────────────────────────────────────────────


def hub_people_off(test) -> None:
    """Middleware phase C-4: the fixtures' own Hub-made people (Admin,
    Member) would each get a `user_hub_added` item in a 2-way run. Their
    "Sync to Airtable" is off for a test that expects no item at all."""
    test.db.query(UserV2).filter(UserV2.airtable_record_id.is_(None)).update({"send_to_airtable": False})
    test.db.commit()


class RowIdsTests(RowsFixture):
    def ids(self, n: int, program: str) -> list | None:
        return (self.pair_rec(n, program).latest_airtable or {}).get(sent_markers.ROW_IDS)

    def test_every_pair_carries_the_id_of_its_row(self) -> None:
        self.ready()
        self.assertEqual(self.ids(1, P1), [rowid("recAPIr1")])
        self.assertEqual(self.ids(1, P2), [rowid("recAPIr1b")])
        for rec in self.db.query(AirtableSyncRecordV2).filter_by(entity="program_role"):
            if rec.latest_airtable:
                self.assertEqual(len(rec.latest_airtable[sent_markers.ROW_IDS]), 1, rec.airtable_record_id)

    def test_it_is_the_api_id_never_a_field(self) -> None:
        self.ready()
        fields = self.row("recAPIr1")
        self.assertNotIn(sent_markers.ROW_IDS, fields)
        fields["row_ids"] = ["recNOTAROWID00001"]  # a column of that name changes nothing
        self.sync()
        self.assertEqual(self.ids(1, P1), [rowid("recAPIr1")])

    def test_a_row_replaced_in_airtable_gives_the_new_id(self) -> None:
        self.ready()
        hub_people_off(self)
        self.drop_row("recAPIr1b")
        new_row = self.add_row(92, R(1), P2, "Advisor")
        run = self.sync()
        self.assertEqual(self.ids(1, P2), [new_row])
        # The id is no part of what is compared: nothing changed, nothing asked.
        self.assertEqual(self.items(), [])
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(run.status, "succeeded")

    def test_a_duplicate_pair_carries_every_id(self) -> None:
        self.ready()
        twin = self.add_row(93, R(1), P2, "Advisor")
        self.sync()
        self.assertEqual(sorted(self.ids(1, P2)), sorted([rowid("recAPIr1b"), twin]))

    def test_a_pair_gone_from_airtable_keeps_what_the_last_read_left(self) -> None:
        self.ready()
        self.drop_row("recAPIr1b")
        self.sync()
        self.assertEqual(self.ids(1, P2), [rowid("recAPIr1b")])  # no row was read: nothing is saved

    def test_a_preview_saves_nothing(self) -> None:
        self.ready()
        self.drop_row("recAPIr1b")
        self.add_row(92, R(1), P2, "Advisor")
        self.sync(preview=True)
        self.assertEqual(self.ids(1, P2), [rowid("recAPIr1b")])


class RowIdsSourceTests(MiddlewareRunCase):
    """Both source modes: the id is the record's own id, whatever its fields."""

    def ids(self) -> dict:
        self.db.expire_all()
        return {
            r.airtable_record_id: (r.latest_airtable or {}).get(sent_markers.ROW_IDS)
            for r in self.db.query(AirtableSyncRecordV2).filter_by(entity="program_role")
        }

    def test_the_middleware_source(self) -> None:
        tables = mw_tables()
        tables["program_roles"].append(
            ("recR9", {"employee_record_id": ["recU1"], "original_program_record_id": ["recP1"], "designation": "Member"})
        )
        self.source = entity_source(tables)
        run = self.run_once()
        self.assertEqual(run.status, "succeeded", run.error)
        self.assertEqual(run.summary["source"], "middleware")
        ids = self.ids()
        self.assertEqual(sorted(map(sorted, ids.values())), [["recR1", "recR9"], ["recR2"]])

    def test_the_direct_source(self) -> None:
        self.settings = SimpleNamespace(**DIRECT_SETTINGS)
        tables = airtable_tables()
        self.source = FakeSource(tables)
        run = self.run_once()
        self.assertEqual(run.status, "succeeded", run.error)
        read = sorted(r["id"] for r in tables[T_ROLES]["records"])
        saved = sorted(i for ids in self.ids().values() if ids for i in ids)
        self.assertTrue(saved)
        self.assertTrue(set(saved) <= set(read), (saved, read))


# ─────────────────────────────────────────────────────────────────────────────
# Old data: entries of the bridge design
# ─────────────────────────────────────────────────────────────────────────────

OLD_ROW = {"key": "x", "row_id": "recOLDCOPYROW0001", "simulated": False, "designation": "Advisor", "program_bridge": "recPROGOLD0000001"}
OLD_MOVE = {"to_key": "recUSER0000000001|recPROGTHIRDPRG01", "row_id": "recOLDCOPYROW0002", "simulated": True}


class OldRoleDataTests(Markers, RowsFixture):
    def old(self, rec: AirtableSyncRecordV2, sent: dict) -> dict:
        rec.hub_sent = copy.deepcopy(sent)
        self.db.commit()
        return copy.deepcopy(sent)

    def test_an_old_entry_on_a_pairs_record_changes_nothing(self) -> None:
        self.ready()
        hub_people_off(self)
        sent = self.old(self.pair_rec(1, P2), {"row": OLD_ROW, "move": OLD_MOVE, "program_bridge": "recPROGOLD0000001"})
        for preview in (True, False, False):
            run = self.sync(preview=preview)
            self.assertEqual(run.status, "succeeded")
            self.assertEqual(self.pair_rec(1, P2).hub_sent, sent)
            for name in ("airtable_writes_pending", UNKNOWN_COUNT, "airtable_writes_confirmed"):
                self.assertNotIn(name, self.pr(run))
        self.assertEqual(self.items(), [])
        self.assertEqual(self.sink.calls, [])

    def test_an_old_entry_does_not_hide_a_row_airtable_dropped(self) -> None:
        self.ready()
        self.old(self.pair_rec(1, P2), {"row": {**OLD_ROW, "simulated": True}})
        self.drop_row("recAPIr1b")
        run = self.sync()
        self.item(GONE, key(1, P2))  # asked, as with no entry at all
        self.assertNotIn("airtable_writes_pending", self.pr(run))
        self.assertEqual(self.sink.writes(), [])

    def test_an_old_entry_on_a_hub_record_is_asked_about_as_if_it_were_not_there(self) -> None:
        self.ready()
        aid = self.give_by_hand(3, self.lead_role, P2)
        rec = two_way.hub_record(self.db, "assignment_hub", aid, create=True)
        sent = self.old(rec, {"row": {"key": key(3, P2), "assignment_id": aid, "row_id": "recOLDCOPYROW0001", "simulated": True}})
        for _ in range(2):
            run = self.sync()
            self.assertEqual(run.status, "succeeded")
            self.assertNotIn("airtable_writes_pending", self.pr(run))
            self.assertNotIn(UNKNOWN_COUNT, self.pr(run))
        self.item(ADDED, key(3, P2))
        self.assertEqual(self.hub_sent(aid), sent)  # not ended, not rewritten: the cleanup script's job
        self.assertEqual(self.sink.writes(), [])

    def test_odd_shapes_do_not_break_a_run(self) -> None:
        self.ready()
        aid = self.give_by_hand(3, self.lead_role, P2)
        rec = two_way.hub_record(self.db, "assignment_hub", aid, create=True)
        for odd in (
            {"row": "recOLDCOPYROW0001"},
            {"row": ["x"]},
            {"row": {"outcome": "sent"}},
            {"row": {"outcome": "unknown"}},  # a marker with no kind, no key, no time
            {"row": {"outcome": "unknown", "kind": "added", "key": 7, "at": None}},
            {"row": {"outcome": "simulated", "kind": "teleport", "key": key(3, P2)}},
            # Values of a type that can't be looked up in a set (stored JSON
            # may hold anything): no marker, or a marker without that id.
            {"row": {"outcome": ["unknown"]}},
            {"row": {"outcome": {"is": "unknown"}, "kind": "added", "key": key(3, P2)}},
            {"row": {"outcome": 1, "kind": "added", "key": key(3, P2)}},
            {"row": {"outcome": "unknown", "kind": ["added"], "key": key(3, P2)}},
            {"row": {"outcome": "unknown", "kind": {"a": 1}, "key": key(3, P2)}},
            {"row": {"outcome": "simulated", "kind": "added", "key": key(3, P2), "assignment_id": [1], "user_id": {"a": 1}}},
            {"row": {"outcome": "unknown", "kind": "move", "key": key(3, P2), "from_key": ["x"], "assignment_id": "7", "at": ["now"]}},
            {"row": {"outcome": "simulated", "kind": "move", "key": key(3, P2), "from_key": {"x": 1}, "user_id": [3]}},
            {"sent_once": "yes"},
            {"move": 3, "program_bridge": None},
        ):
            self.old(rec, odd)
            for preview in (True, False):
                run = self.sync(preview=preview)
                self.assertEqual(run.status, "succeeded", odd)
            self.assertEqual(self.sink.writes(), [], odd)
            rec = self.hub_rec(aid) or two_way.hub_record(self.db, "assignment_hub", aid, create=True)


class OldScopeDataTests(ScopeMarkers, NewScopeFixture):
    def test_an_old_entry_on_a_hub_record_is_asked_about_as_if_it_were_not_there(self) -> None:
        cid, _pid = self.ready()
        rec = two_way.hub_record(self.db, "scope_hub", cid, create=True)
        sent = {"row": {"value": "Moon Base", "type": "cluster", "simulated": True, "row_id": "recOLDCOPYROW0001"}}
        rec.hub_sent = copy.deepcopy(sent)
        self.db.commit()
        for _ in range(2):
            run = self.sync()
            self.assertEqual(run.status, "succeeded")
            self.assertNotIn("airtable_writes_pending", self.step(run, "clusters"))
        self.hub_item(cid)
        self.assertEqual(self.hub_sent(cid), sent)
        self.assertEqual(self.sink.writes(), [])

    def test_old_bridge_entries_on_a_program_record_change_nothing(self) -> None:
        self.ready()
        self.db.expire_all()
        rec = self.db.query(AirtableSyncRecordV2).filter_by(entity="program").order_by(AirtableSyncRecordV2.id).first()
        sent = {"cluster_bridge": "recCLUSTEROLD0001, recCLUSTEROLD0002", "program_bridge": "x", "row": {"row_id": "recOLDCOPYROW0001"}}
        rec.hub_sent = copy.deepcopy(sent)
        self.db.commit()
        rid = rec.airtable_record_id
        for preview in (True, False, False):
            run = self.sync(preview=preview)
            self.assertEqual(run.status, "succeeded")
            self.assertEqual(self.rec("program", rid).hub_sent, sent)
        self.assertEqual(self.items("scope_deleted"), [])
        self.assertEqual(self.sink.writes(), [])


class OldHrDataTests(TwoWayHrFixture):
    """HR Accept Hub is withdrawn: the Users step no longer reads the HR
    entries an old click left (it used to wait for them, or reopen them)."""

    def test_an_old_hr_entry_is_not_read(self) -> None:
        self.linked_and_agreed()
        hub_people_off(self)
        self.switch_users()
        self.db.expire_all()
        rec = self.record(R(1))
        sent = {
            "first_name": {"value": "Adah", "simulated": True, "at": "2026-11-01T10:00:00+00:00", "item_id": 1},
            "start_date": {"value": "2020-01-01", "simulated": False, "at": "2026-11-01T10:00:00+00:00"},
        }
        rec.hub_sent = copy.deepcopy(sent)
        self.db.commit()
        open_before = sorted(i.id for i in self.items())
        for preview in (True, False, False):
            run = self.run_sync(preview=preview)
            self.assertEqual(run.status, "succeeded")
            self.db.expire_all()
            self.assertEqual(self.record(R(1)).hub_sent, sent)
            self.assertNotIn("airtable_writes_pending", run.summary["steps"]["users"])
        self.assertEqual(sorted(i.id for i in self.items()), open_before)  # nothing reopened, nothing asked
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual([r.action for r in self.two_way_logs(R(1))], [])


# ─────────────────────────────────────────────────────────────────────────────
# The cleanup script (its pure part; it is never run against a database)
# ─────────────────────────────────────────────────────────────────────────────

NOW = "2026-12-14T09:00:00+00:00"


class CleanupScriptTests(phase6.unittest.TestCase):
    def clean(self, hub_sent):
        before = copy.deepcopy(hub_sent)
        out = cleanup_script.clean_hub_sent(hub_sent, now=NOW)
        self.assertEqual(hub_sent, before)  # pure: the input is not modified
        return out

    def test_an_old_row_entry_becomes_the_slim_marker(self) -> None:
        new, changed = self.clean({"row": {"key": "a|b", "row_id": "recOLDCOPYROW0001", "simulated": False}})
        self.assertTrue(changed)
        self.assertEqual(new, {"sent_once": {"reason": "old_data", "at": NOW}})
        self.assertIsNotNone(sent_markers.sent_once_of(new))
        self.assertIsNone(sent_markers.marker_of(new))

    def test_every_old_shape_of_the_entry(self) -> None:
        for old in ("recOLDCOPYROW0001", None, [], {}, {"outcome": "sent"}, {"simulated": True}, {"value": "Moon Base", "row_id": "rec1"}):
            new, changed = self.clean({"row": old})
            self.assertEqual((new, changed), ({"sent_once": {"reason": "old_data", "at": NOW}}, True), old)

    def test_the_other_keys_are_left_exactly_as_they_are(self) -> None:
        others = {"move": {"row_id": "rec2"}, "program_bridge": "x", "cluster_bridge": "y", "kept_after_delete": {"at": "t"}, "designation": {"value": "Member"}}
        new, changed = self.clean({"row": {"row_id": "rec1"}, **others})
        self.assertTrue(changed)
        self.assertEqual(new, {**others, "sent_once": {"reason": "old_data", "at": NOW}})

    def test_a_slim_marker_already_there_is_kept(self) -> None:
        once = {"reason": "not_created", "at": "2026-12-01T00:00:00+00:00"}
        new, changed = self.clean({"row": {"row_id": "rec1"}, "sent_once": once})
        self.assertEqual((new, changed), ({"sent_once": once}, True))

    def test_a_current_marker_is_never_touched(self) -> None:
        for outcome in ("unknown", "simulated"):
            sent = {"row": {"outcome": outcome, "at": NOW, "kind": "added", "key": "a|b"}}
            self.assertEqual(self.clean(sent), (sent, False))

    def test_nothing_to_do(self) -> None:
        for sent in (None, {}, {"sent_once": {"reason": "x", "at": NOW}}, {"move": {}}, {"first_name": {"value": "A"}}, "text", ["row"], 3):
            new, changed = self.clean(sent)
            self.assertFalse(changed, sent)
            self.assertEqual(new, sent)

    def test_it_is_idempotent(self) -> None:
        new, _ = self.clean({"row": {"row_id": "rec1"}, "move": {}})
        self.assertEqual(self.clean(new), (new, False))

    def test_the_other_old_keys_are_only_reported(self) -> None:
        other = cleanup_script.other_old_keys
        self.assertEqual(other("program_role", {"move": {}, "program_bridge": "x", "row": {}}), ["move", "program_bridge"])
        self.assertEqual(other("program", {"cluster_bridge": "x"}), ["cluster_bridge"])
        self.assertEqual(other("user", {"first_name": {"value": "A"}}), ["hr"])
        self.assertEqual(other("user", {"sent_once": {"reason": "x"}, "row": {"outcome": "unknown"}}), [])
        self.assertEqual(other("program_role", {"designation": {"value": "Member"}}), [])
        for odd in (None, "x", [], 3):
            self.assertEqual(other("user", odd), [])

    def test_a_database_url_is_masked(self) -> None:
        text = cleanup_script.mask(
            'could not connect: postgresql+psycopg2://someone:npg_AbC123xyz@ep-some-host.aws.neon.tech/db?sslmode=require failed, '
            "password npg_ZZtop99 again"
        )
        for secret in ("someone", "npg_", "ep-some-host", "neon.tech", "sslmode"):
            self.assertNotIn(secret, text)
        self.assertIn("<REDACTED_URL>", text)
        self.assertIn("<REDACTED>", text)
        self.assertEqual(cleanup_script.mask(RuntimeError("plain")), "plain")

    def test_an_error_is_printed_without_its_statement_and_parameters(self) -> None:
        from sqlalchemy.exc import IntegrityError

        class Driver(Exception):
            pass

        orig = Driver('duplicate key value violates unique constraint "x"\nDETAIL:  Key (name)=(Lunar Lab) already exists.')
        params = {"hub_sent": '{"row": {"value": "Lunar Lab", "by": "admin@example.org"}}'}
        exc = IntegrityError("UPDATE airtable_sync_records SET hub_sent=%(hub_sent)s", params, orig)
        self.assertIn("admin@example.org", str(exc))  # what a plain print would show
        text = cleanup_script.safe_error(exc)
        self.assertEqual(text, 'duplicate key value violates unique constraint "x"')
        # An error with no driver error behind it, and a URL in its text.
        plain = RuntimeError(
            "could not connect to postgresql://someone:npg_AbC123xyz@ep-some-host.aws.neon.tech/db\n"
            "[SQL: UPDATE x]\n[parameters: {'hub_sent': 'admin@example.org'}]"
        )
        text = cleanup_script.safe_error(plain)
        for secret in ("admin@example.org", "parameters", "SQL", "npg_", "ep-some-host", "someone"):
            self.assertNotIn(secret, text)
        self.assertEqual(cleanup_script.safe_error(RuntimeError("")), "")
        self.assertLessEqual(len(cleanup_script.safe_error(RuntimeError("x" * 5000))), 300)
        source = Path(cleanup_script.__file__).read_text(encoding="utf-8")
        self.assertIn("{safe_error(exc)}", source)
        self.assertNotIn("{mask(exc)}", source)

    def test_the_app_is_imported_inside_the_try_only(self) -> None:
        # An import of the app at module level fails outside `main`'s try, as
        # a traceback. Every line before `def main` that imports is stdlib.
        source = Path(cleanup_script.__file__).read_text(encoding="utf-8")
        top = [l for l in source.split("def main")[0].splitlines() if l.startswith(("import ", "from "))]
        self.assertTrue(top)
        self.assertEqual([l for l in top if "app" in l.split()[1].split(".")], [])
        body = source.split("def main")[1]
        self.assertLess(body.index("try:"), body.index("_markers()"))

    def test_an_old_cluster_link_entry_is_only_reported(self) -> None:
        old = {"op": "add", "text": "recA, recB", "list": ["recA", "recB"], "at": NOW}
        new = {"op": "add", "list": ["recA", "recB"], "simulated": False, "at": NOW}
        other = cleanup_script.other_old_keys
        self.assertEqual(other("program", {"cluster:recCLUSTER0000001": old}), ["cluster_link"])
        self.assertEqual(other("program", {"cluster:recCLUSTER0000001": new}), [])
        self.assertEqual(other("cluster", {"cluster:recCLUSTER0000001": old}), [])
        self.assertEqual(other("program", {"cluster:recCLUSTER0000001": "text", 3: old}), [])
        sent = {"cluster:recCLUSTER0000001": old}
        self.assertEqual(self.clean(sent), (sent, False))  # never changed
        # The code agrees on what "old" is: such an entry is no pending link.
        self.assertEqual(scopes_step.link_entries({"cluster:recCLUSTER0000001": old, "cluster:recCLUSTER0000002": new}), {"recCLUSTER0000002": new})

    def test_the_script_is_a_dry_run_unless_told_and_prints_no_setting(self) -> None:
        source = Path(cleanup_script.__file__).read_text(encoding="utf-8")
        self.assertIn('"--commit"', source)
        self.assertIn("trans.rollback()", source)
        for forbidden in ("get_settings", "os.environ", "DATABASE_URL_V2)", "engine_v2.url)", "import traceback", "print_exc"):
            self.assertNotIn(forbidden, source, forbidden)


# ─────────────────────────────────────────────────────────────────────────────
# The removed design stays removed
# ─────────────────────────────────────────────────────────────────────────────


class RemovedDesignTests(phase6.unittest.TestCase):
    def sources(self) -> dict[str, str]:
        return {str(p.relative_to(APP)): p.read_text(encoding="utf-8") for p in APP.rglob("*.py")}

    def test_no_removed_setting_is_read_anywhere_in_the_app(self) -> None:
        kept = {"AIRTABLE_SYNC_WRITE_USERS", "AIRTABLE_SYNC_WRITE_SCOPES", "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES"}
        for name, text in self.sources().items():
            found = set(re.findall(r"AIRTABLE_SYNC_WRITE_[A-Z_]+", text))
            self.assertEqual(found - kept, set(), name)
            self.assertNotIn("MOVE_BY_UPDATE", text, name)

    def test_the_settings_object_has_the_switches_and_the_limit_only(self) -> None:
        from app.config import Settings

        fields = set(Settings.model_fields)
        self.assertEqual(
            {f for f in fields if f.startswith("AIRTABLE_SYNC_WRITE")},
            {"AIRTABLE_SYNC_WRITE_USERS", "AIRTABLE_SYNC_WRITE_SCOPES", "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES"},
        )
        self.assertIn("AIRTABLE_SYNC_AUTO_ADD_MAX", fields)

    def test_the_sync_package_has_no_formula_no_removed_name(self) -> None:
        for name, text in self.sources().items():
            if "airtable_sync" not in name.replace("\\", "/"):
                continue
            for gone in ("filterByFormula", "row_not_seen", "airtable_bridge_unchanged", "hub_programs_origin_unset", "pick_designation"):
                self.assertNotIn(gone, text, (name, gone))

    def test_the_guard_and_the_switches_are_where_c3_left_them(self) -> None:
        # (Rewritten for C-3: was "the guard is still there", with creating
        # programs off. The guard now refuses 2-way on the direct source;
        # creating programs is on (MW40); the options gate stays off.)
        from types import SimpleNamespace

        from app.services.airtable_sync import airtable_reader

        self.assertIsNone(airtable_reader.two_way_source_problem(SimpleNamespace(AIRTABLE_SYNC_SOURCE="middleware")))
        self.assertIsNotNone(airtable_reader.two_way_source_problem(SimpleNamespace(AIRTABLE_SYNC_SOURCE="airtable")))
        self.assertTrue(middleware_sink.PROGRAM_CREATE_ENABLED)
        self.assertFalse(designations.DESIGNATION_OPTIONS_READY)


if __name__ == "__main__":
    phase6.unittest.main()
