"""Airtable sync: one assignment, two pairs (the hazard in §5 of
AI Docs/session_handoff_2026-11-24_airtable_two_way_2w8.md).

An admin moves a synced assignment to another program in the Hub and
Airtable's row moves to the same program. The new pair's first link adopts the
assignment, while the old pair's record still managed it: the old pair must
retire quietly, never ask, remove, keep or replace the assignment the new pair
gives.

Reuses 2W-8's fixture; Airtable is never called.
"""

from __future__ import annotations

# First: the fixture's module sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests import test_airtable_sync_two_way_assignment_rows as rows2w8  # noqa: E402
from tests.test_airtable_sync_phase6 import T_PROGRAMS, T_ROLES  # noqa: E402
from tests.test_airtable_sync_two_way_assignments import C1, P1, P2, key  # noqa: E402
from tests.test_airtable_sync_two_way_hr import R  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncRecordV2  # noqa: E402
from app.services import rbac_assignment_service  # noqa: E402
from app.services.airtable_sync.program_roles_step import claims_on, taken_over  # noqa: E402

REMOVED = "assignment_removed"
CONFLICT = "assignment_conflict"
HUB_REMOVED = "assignment_hub_removed"
MOVED = "assignment_hub_moved"
P3, PALIAS = rows2w8.P3, rows2w8.PALIAS
PALIAS2 = "recPROGALIAS00002"


class SharedFixture(rows2w8.RowsFixture):
    """Cy is Member on Space Science (pair A); pair B is Cy on Ocean Lab."""

    MODE = "two_way"

    def setUp(self) -> None:
        super().setUp()
        self.ready(self.MODE)
        self.aid = self.managed(3).id

    def add_air(self, program: str, designation: str = "Member", *, first: bool = False) -> None:
        rows = self.tables[T_ROLES]["records"]
        rows.insert(0 if first else len(rows), phase6.role_row(90 + len(rows), R(3), program, designation))

    def drop_air(self, program: str) -> None:
        rows = self.tables[T_ROLES]["records"]
        rows[:] = [r for r in rows if r not in self.air_rows(3, program)]

    def move_both(self) -> None:
        self.move_hub_row(3, P2)
        self.air(3)["Original Program Record ID"] = P2

    def move_row(self, program: str) -> None:
        rbac_assignment_service.update_assignment(self.db, self.aid, role_id=None, scope_id=self.scope_of(program))
        self.db.commit()

    def b_adopts(self) -> None:
        """Both records point at the row, as the code before this fix left
        them (pair A's Airtable row is the caller's business)."""
        a = self.rec(3)
        base, managed = dict(a.base), a.managed_assignment_id
        self.move_hub_row(3, P2)
        if not self.air_rows(3, P2):
            self.add_air(P2)
        self.sync()
        a = self.rec(3)
        a.base, a.managed_assignment_id = base, managed
        self.db.commit()

    def assert_b_gives_it(self) -> None:
        row = self.assignment(self.aid)
        self.assertIsNotNone(row)
        self.assertEqual((row.role_id, row.scope_id, row.source), (self.member_role, self.scope_of(P2), "airtable_sync"))
        self.assertEqual(self.pair_rec(3, P2).managed_assignment_id, self.aid)
        self.assertEqual(self.open_kinds(3, P2), [])

    def assert_a_retired(self) -> None:
        a = self.pair_rec(3, P1)
        self.assertEqual((a.base, a.managed_assignment_id), (None, None))
        self.assertEqual(self.open_kinds(3, P1), [])

    def assert_managed_by_log(self, run) -> None:
        logs = [(l.field, l.new_value) for l in self.logs(run, "pair_retired", key(3))]
        self.assertEqual(logs, [("managed_by", key(3, P2))])


class BothModes:
    """Every test here runs in 2-way and in 1-way."""

    # ── pair A gone from Airtable ───────────────────────────────────────

    def test_the_same_move_on_both_sides_retires_the_old_pair_quietly(self) -> None:
        self.move_both()
        run = self.sync()
        self.assert_b_gives_it()
        self.assert_a_retired()
        self.assertEqual(self.items(REMOVED, status=None), [])
        self.assertEqual(len(self.logs(run, "pair_retired", key(3))), 1)
        self.assertEqual(self.pr(run)["adopted"], 1)
        again = self.sync()
        self.assertEqual(self.logs(again, rid=key(3)), [])
        self.assert_b_gives_it()

    def test_adopted_in_an_earlier_run(self) -> None:
        self.b_adopts()
        self.drop_air(P1)
        run = self.sync()
        self.assert_managed_by_log(run)
        self.assert_a_retired()
        self.assert_b_gives_it()

    def test_the_other_way_round_of_the_keys(self) -> None:
        """The move back: the old pair's key now sorts BEFORE the new one's."""
        self.assertLess(key(3, P2), key(3, P1))
        self.move_both()
        self.sync()
        a = self.pair_rec(3, P2)  # now the OLD pair
        base = dict(a.base)
        self.move_row(P1)
        self.air(3, P2)["Original Program Record ID"] = P1
        self.sync()
        for legacy in (False, True):
            if legacy:
                a = self.pair_rec(3, P2)
                a.base, a.managed_assignment_id, a.hub_id = base, self.aid, self.user_id(3)
                self.db.commit()
                run = self.sync()
                self.assertEqual([(l.field, l.new_value) for l in self.logs(run, "pair_retired", key(3, P2))], [("managed_by", key(3))])
            self.assertEqual(self.items(REMOVED, status=None), [])
            self.assertEqual((self.pair_rec(3, P2).base, self.pair_rec(3, P2).managed_assignment_id), (None, None))
            self.assertEqual(self.rec(3).managed_assignment_id, self.aid)
            self.assertEqual(self.roles_of(3, P1), [(self.member_role, "airtable_sync")])

    def test_a_preview_says_the_same_and_writes_nothing(self) -> None:
        self.move_both()
        run = self.sync(preview=True)
        self.assert_managed_by_log(run)
        self.assertEqual(self.logs(run, "would_raise_assignment_removed"), [])
        a = self.rec(3)
        self.assertEqual((a.base["scope_id"], a.managed_assignment_id), (self.scope_of(P1), self.aid))
        self.assertIsNone(self.pair_rec(3, P2))

    def test_an_adopted_row_moved_on_is_not_the_old_pairs(self) -> None:
        """Pair B adopted it, an admin then changed its role: it matches
        neither pair, and still isn't A's to remove."""
        self.b_adopts()
        rbac_assignment_service.update_assignment(self.db, self.aid, role_id=self.lead_role, scope_id=None)
        self.db.commit()
        self.drop_air(P1)
        run = self.sync()
        self.assert_managed_by_log(run)
        self.assertEqual(self.items(REMOVED, status=None), [])
        self.assertEqual(self.roles_of(3, P2), [(self.lead_role, "airtable_sync")])

    def test_both_pairs_gone_asks_once_for_the_pair_that_gives_it(self) -> None:
        self.b_adopts()
        self.drop_air(P1)
        self.drop_air(P2)
        # Airtable still has Cy somewhere, or the person is asked about instead.
        self.add_air(PALIAS)
        run = self.sync()
        self.assert_managed_by_log(run)
        self.assert_a_retired()
        self.assertEqual(self.open_kinds(3, P2), [REMOVED])
        self.answer_ok(self.item(REMOVED, key(3, P2)).id, "remove")
        self.assertIsNone(self.assignment(self.aid))

    # ── an item already open, remembered answers ────────────────────────

    def open_item(self):
        """`assignment_removed` open for A (its row moved by hand, A gone
        from Airtable), then B adopts the row."""
        self.move_hub_row(3, P2)
        self.drop_air(P1)
        self.add_air(PALIAS)
        self.sync()
        item = self.item(REMOVED, key(3))
        self.db.add(
            AirtableSyncRecordV2(
                entity="program_role",
                airtable_record_id=key(3, P2),
                hub_id=self.user_id(3),
                base={"role_id": self.member_role, "scope_id": self.scope_of(P2), "designation": "Member"},
                managed_assignment_id=self.aid,
            )
        )
        self.db.commit()
        self.add_air(P2)
        return item

    def test_an_open_item_is_closed_by_the_next_run(self) -> None:
        item = self.open_item()
        self.sync()
        self.db.expire_all()
        self.assertEqual((item.status, item.resolution), ("resolved", "auto_closed"))
        self.assert_a_retired()
        self.assert_b_gives_it()

    def test_a_click_on_an_open_item_never_touches_the_row(self) -> None:
        for choice in ("remove", "keep"):
            with self.subTest(choice):
                if choice == "keep":
                    self.tearDown()
                    self.setUp()
                item = self.open_item()
                out = self.answer_ok(item.id, choice)
                self.assertEqual(out["outcome"], {"applied": True, "assignment_found": False})
                self.assert_a_retired()
                self.assert_b_gives_it()
                self.assertIsNone(self.pair_rec(3, P1).hub_sent)
                self.sync()
                self.assert_b_gives_it()

    def test_a_remembered_answer_is_not_applied(self) -> None:
        for choice in ("remove", "keep"):
            with self.subTest(choice):
                if choice == "keep":
                    self.tearDown()
                    self.setUp()
                item = self.open_item()
                item.status, item.resolution, item.resolved_at = "resolved", choice, phase6._now()
                self.db.commit()
                self.sync()
                self.assert_a_retired()
                self.assert_b_gives_it()

    # ── pair A still in Airtable ────────────────────────────────────────

    def test_dont_sync_retires_quietly(self) -> None:
        self.map_designation("Skip me", None, action="dont_sync")
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                if not legacy:
                    self.tearDown()
                    self.setUp()
                    self.map_designation("Skip me", None, action="dont_sync")
                    self.move_hub_row(3, P2)
                    self.add_air(P2)
                    self.sync()
                else:
                    self.b_adopts()
                self.set_air(3, "Skip me")
                run = self.sync()
                if legacy:
                    self.assert_managed_by_log(run)
                self.assert_a_retired()
                self.assert_b_gives_it()
                self.assertEqual(self.items(REMOVED, status=None), [])

    def test_dont_sync_in_the_run_that_adopts_whatever_the_order(self) -> None:
        for first in (True, False):
            with self.subTest(first=first):
                if not first:
                    self.tearDown()
                    self.setUp()
                self.map_designation("Skip me", None, action="dont_sync")
                self.move_hub_row(3, P2)
                self.add_air(P2, first=first)
                self.set_air(3, "Skip me")
                self.sync()
                # A before B: asked in that run, closed by the next one.
                self.sync()
                self.assert_a_retired()
                self.assert_b_gives_it()

    def test_a_designation_change_never_replaces_the_other_pairs_row(self) -> None:
        for choice in ("accept_airtable", "keep_current"):
            with self.subTest(choice):
                if choice == "keep_current":
                    self.tearDown()
                    self.setUp()
                self.b_adopts()
                self.set_air(3, "Program Lead")
                self.sync()
                item = self.item(CONFLICT, key(3))
                self.assertIsNone(item.payload["hub"])
                self.answer_ok(item.id, choice)
                self.sync()
                self.assert_b_gives_it()
                given = [(self.lead_role, "airtable_sync")] if choice == "accept_airtable" else []
                self.assertEqual(self.roles_of(3, P1), given)

    def test_an_open_conflict_from_before_is_checked_at_the_click(self) -> None:
        """The conflict was raised with the Hub row, B adopted it since."""
        self.move_hub_row(3, P2)
        self.set_air(3, "Program Lead")
        self.sync()
        item = self.item(CONFLICT, key(3))
        self.assertIsNotNone(item.payload["hub"])
        self.db.add(
            AirtableSyncRecordV2(
                entity="program_role", airtable_record_id=key(3, P2), hub_id=self.user_id(3), managed_assignment_id=self.aid,
                base={"role_id": self.member_role, "scope_id": self.scope_of(P2), "designation": "Member"},
            )
        )
        self.db.commit()
        self.add_air(P2)
        self.answer_ok(item.id, "accept_airtable")
        self.assert_b_gives_it()
        self.assertEqual(self.roles_of(3, P1), [(self.lead_role, "airtable_sync")])
        self.sync()
        self.assert_b_gives_it()

    def test_a_row_that_matches_neither_pair_is_never_replaced(self) -> None:
        """Both records point at it and an admin changed its role since: A's
        Accept Airtable gives A's role, the row stays."""
        self.b_adopts()
        rbac_assignment_service.update_assignment(self.db, self.aid, role_id=self.advisor_role, scope_id=None)
        self.db.commit()
        self.set_air(3, "Program Lead")
        self.sync()
        item = self.item(CONFLICT, key(3))
        self.assertEqual(item.payload["hub"]["assignment_id"], self.aid)  # nobody's agreed row: not taken over
        self.answer_ok(item.id, "accept_airtable")
        self.assertEqual(self.roles_of(3, P2), [(self.advisor_role, "airtable_sync")])
        self.assertEqual(self.roles_of(3, P1), [(self.lead_role, "airtable_sync")])

    def test_adoption_detaches_the_old_pair(self) -> None:
        for first in (True, False):  # B's row before / after A's in the table
            with self.subTest(first=first):
                if not first:
                    self.tearDown()
                    self.setUp()
                self.move_hub_row(3, P2)
                self.add_air(P2, first=first)
                run = self.sync()
                a = self.rec(3)
                self.assertIsNone(a.managed_assignment_id)
                self.assertEqual(a.base["scope_id"], self.scope_of(P1))
                self.assertEqual(len(self.logs(run, "hub_differs", key(3))), 1)
                self.assert_b_gives_it()

    # ── nothing else changes ────────────────────────────────────────────

    def test_an_ordinary_removal_still_asks(self) -> None:
        self.drop_air(P1)
        self.add_air(PALIAS)
        run = self.sync()
        item = self.item(REMOVED, key(3))
        self.assertEqual(self.logs(run, "pair_retired"), [])
        self.answer_ok(item.id, "remove")
        self.assertIsNone(self.assignment(self.aid))

    def test_a_removal_of_a_row_moved_by_hand_only_still_asks(self) -> None:
        self.move_hub_row(3, P2)
        self.drop_air(P1)
        self.add_air(PALIAS)
        self.sync()
        self.answer_ok(self.item(REMOVED, key(3)).id, "keep")
        self.assertEqual(self.roles_of(3, P2), [(self.member_role, "manual")])

    def test_another_persons_stale_pointer_claims_nothing(self) -> None:
        """A record of another Hub user pointing at the row is no claim."""
        other = self.rec(2)
        other.managed_assignment_id = self.aid
        self.db.commit()
        self.assertEqual([c.key for c in claims_on(self.db, self.assignment(self.aid))], [key(3)])
        self.drop_air(P1)
        self.add_air(PALIAS)
        self.sync()
        self.assertEqual(self.open_kinds(3, P1), [REMOVED])


class TwoWaySharedRowTests(BothModes, SharedFixture):
    MODE = "two_way"


class OneWaySharedRowTests(BothModes, SharedFixture):
    MODE = "one_way"

    def test_still_in_airtable_raises_nothing(self) -> None:
        self.b_adopts()
        run = self.sync()
        self.assertEqual(self.items(rid=key(3)), [])
        self.assertEqual([l.new_value for l in self.logs(run, "hub_differs", key(3))], [None])


class TwoWayOnlyTests(SharedFixture):
    """Owner, 2026-11-24: pair A still in Airtable, its row taken over by B →
    `assignment_hub_removed`."""

    def removed_item(self):  # type: ignore[override]
        self.b_adopts()
        self.sync()
        return self.item(HUB_REMOVED, key(3))

    def test_still_in_airtable_asks_hub_removed(self) -> None:
        item = self.removed_item()
        self.assertIsNone(item.payload["hub"])
        self.assertEqual(self.open_kinds(3, P1), [HUB_REMOVED])
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assert_b_gives_it()

    def test_the_same_without_an_earlier_state(self) -> None:
        self.move_hub_row(3, P2)
        self.add_air(P2, first=True)
        self.sync()
        self.assertEqual(self.open_kinds(3, P1), [HUB_REMOVED])
        self.assert_b_gives_it()

    def test_accept_hub_deletes_as_row_only(self) -> None:
        item = self.removed_item()
        self.switch()
        self.sink.calls.clear()
        self.answer_ok(item.id, data={"confirm_delete": True})
        self.assertEqual(self.air_rows(3, P1), [])
        self.assertEqual(len(self.air_rows(3, P2)), 1)
        self.assert_b_gives_it()
        self.sync()
        self.assert_a_retired()
        self.assert_b_gives_it()

    def test_keep_in_hub_only_is_remembered(self) -> None:
        self.answer_ok(self.removed_item().id, "keep_hub")
        self.sync()
        self.assertEqual(self.open_kinds(3, P1), [])
        self.assert_b_gives_it()

    def test_put_back_on_an_open_item_is_stale(self) -> None:
        # Asked while the row was still A's, so put back is offered.
        self.drop_air(P1)
        self.add_air(PALIAS)
        self.sync()
        item = self.item(REMOVED, key(3))
        self.assertIn("accept_hub", self.listed_choices(item.id))
        self.sink.calls.clear()
        self.move_hub_row(3, P2)
        self.add_air(P2)
        self.db.add(
            AirtableSyncRecordV2(
                entity="program_role", airtable_record_id=key(3, P2), hub_id=self.user_id(3), managed_assignment_id=self.aid,
                base={"role_id": self.member_role, "scope_id": self.scope_of(P2), "designation": "Member"},
            )
        )
        self.db.commit()
        self.switch()
        self.refused(item.id, "item_stale")
        self.assertEqual(self.sink.calls, [])
        self.assert_b_gives_it()

    def test_a_move_click_on_a_taken_row_is_stale(self) -> None:
        """`assignment_hub_moved` open, then B's record adopts the row."""
        self.move_hub_row(3, P2)
        self.sync()
        item = self.item(MOVED, key(3))
        self.add_air(P2)
        self.db.add(
            AirtableSyncRecordV2(
                entity="program_role", airtable_record_id=key(3, P2), hub_id=self.user_id(3), managed_assignment_id=self.aid,
                base={"role_id": self.member_role, "scope_id": self.scope_of(P2), "designation": "Member"},
            )
        )
        self.db.commit()
        self.switch()
        self.sink.calls.clear()
        self.refused(item.id, "item_stale", data={"confirm_move": True})
        self.assertEqual(self.sink.calls, [])
        self.assert_b_gives_it()


class ClusterAliasTests(SharedFixture):
    """Two program rows that ARE one cluster (C2): both pairs agree on ONE
    assignment, so it is shared, not taken over."""

    def setUp(self) -> None:
        super().setUp()
        for n, rid in enumerate((PALIAS, PALIAS2)):
            self.tables[T_PROGRAMS]["records"].append({"id": f"recAPIpa{n}", "fields": {"Name": "Space", "Record ID": rid}})
            self.add_air(rid)
        self.sync()
        self.sync()
        self.shared = self.pair_rec(3, PALIAS).managed_assignment_id

    def test_setup_both_pairs_share_the_row(self) -> None:
        self.assertIsNotNone(self.shared)
        self.assertEqual(self.pair_rec(3, PALIAS2).managed_assignment_id, self.shared)
        run = self.sync()
        self.assertEqual(self.logs(run, "hub_differs", key(3, PALIAS)) + self.logs(run, "hub_differs", key(3, PALIAS2)), [])
        self.assertEqual(self.items(rid=key(3, PALIAS)) + self.items(rid=key(3, PALIAS2)), [])

    def test_one_gone_retires_quietly_the_last_one_asks(self) -> None:
        self.drop_air(PALIAS)
        self.sync()
        self.assertEqual(self.open_kinds(3, PALIAS), [])
        self.assertIsNone(self.pair_rec(3, PALIAS).base)
        self.assertEqual(self.roles_of(3, C1), [(self.member_role, "airtable_sync")])
        self.drop_air(PALIAS2)
        self.sync()
        self.assertEqual(self.open_kinds(3, PALIAS2), [REMOVED])

    def test_a_shared_row_is_not_taken_over(self) -> None:
        row = self.assignment(self.shared)
        claims = claims_on(self.db, row)
        self.assertEqual([c.key for c in claims], [key(3, PALIAS), key(3, PALIAS2)])
        for c in claims:
            self.assertFalse(taken_over(claims, c.key, row))

    def test_a_click_on_an_open_removal_never_touches_a_shared_row(self) -> None:
        for choice in ("remove", "keep"):
            with self.subTest(choice):
                if choice == "keep":
                    self.tearDown()
                    self.setUp()
                # Asked while only the first pair gave the row.
                second = self.pair_rec(3, PALIAS2)
                base = dict(second.base)
                second.base, second.managed_assignment_id = None, None
                self.db.commit()
                self.drop_air(PALIAS)
                self.drop_air(PALIAS2)
                self.sync()
                item = self.item(REMOVED, key(3, PALIAS))
                second = self.pair_rec(3, PALIAS2)
                second.base, second.managed_assignment_id = base, self.shared
                self.db.commit()
                out = self.answer_ok(item.id, choice)
                self.assertEqual(out["outcome"], {"applied": True, "assignment_found": False})
                self.assertEqual(self.roles_of(3, C1), [(self.member_role, "airtable_sync")])
                self.assertIsNone(self.pair_rec(3, PALIAS).base)
                self.assertEqual(self.pair_rec(3, PALIAS2).managed_assignment_id, self.shared)

    def test_both_gone_at_once_asks_once(self) -> None:
        self.drop_air(PALIAS)
        self.drop_air(PALIAS2)
        for preview in (True, False):
            run = self.sync(preview=preview)
            if preview:
                self.assertEqual(len(self.logs(run, "would_raise_assignment_removed")), 1)
        self.assertEqual(len(self.items(REMOVED)), 1)

    def test_a_role_change_of_one_keeps_the_others_row(self) -> None:
        self.air(3, PALIAS)["Designation"] = "Program Lead"
        self.sync()
        self.assertEqual(
            self.roles_of(3, C1), [(self.member_role, "airtable_sync"), (self.lead_role, "airtable_sync")]
        )
        self.assertEqual(self.pair_rec(3, PALIAS2).managed_assignment_id, self.shared)
        self.assertNotEqual(self.pair_rec(3, PALIAS).managed_assignment_id, self.shared)


class SentMoveTests(rows2w8.MoveFixture):
    """2W-8's own moves still behave (its module tests them fully)."""

    def test_a_sent_move_of_a_row_the_old_pair_never_let_go(self) -> None:
        # (Rewritten for C-2: a move is a create then a delete, linked at
        # the click; no automation fills the row in later.)
        aid, _part = self.click()
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)
        self.sync()
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)
        self.assertIsNone(self.rec(1).managed_assignment_id)
        self.assertEqual(self.items(REMOVED, status=None), [])

    def test_a_preview_of_a_half_done_move_asks_nothing_about_the_old_pair(self) -> None:
        """The move's create went through, its delete failed, then the old
        row was deleted by hand: the preview adopts in memory only."""
        item, aid = self.moved()
        self.switch()
        self.sink.fail["DELETE"] = 401
        self.refused(item.id, "move_delete_failed", data=rows2w8.CONFIRM)
        self.sink.fail.clear()
        self.assertEqual(self.rec(1).managed_assignment_id, aid)
        self.drop_row(self.old_row())
        run = self.sync(preview=True)
        self.assertEqual(self.logs(run, "would_raise_assignment_removed"), [])
        self.sync()
        self.assertEqual(self.items(REMOVED, status=None), [])
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)
