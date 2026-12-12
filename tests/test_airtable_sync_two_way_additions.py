"""Airtable sync, 2-way phase 2W-9A (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.17, §5.2 D23, §9 rows "Runs write additions only", "Automatic additions",
"Simulated then live"; owner calls of 2026-11-25): what was ADDED in the Hub
after 2-way was switched on is written by the run itself.

  - the line: `created_at` after `two_way_since`, 2-way, a real run
  - clusters and programs, cluster links, assignments; a scheduled run too
  - every "item instead" case; the limit; a general failure; a refusal; one
    commit per write; a crash between the write and its commit; a retry
  - Rule 1 after an automatic write; edits, deletes, moves and put-backs never
  - D23: a simulated entry whose switch is on now comes back as its item

Reuses the earlier phases' fixtures (a fake reader and a fake sink over the
SAME rows; the test plays the colleague's automation). Airtable is never called.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import ADMIN_EMAIL, T_CLUSTERS, T_PROGRAMS, T_ROLES  # noqa: E402
from tests.test_airtable_sync_two_way_assignment_rows import ADDED as ROLE_ADDED  # noqa: E402
from tests.test_airtable_sync_two_way_assignment_rows import EMP_BRIDGE, P3, PROG_BRIDGE, MoveFixture, RowsFixture  # noqa: E402
from tests.test_airtable_sync_two_way_assignments import P1, P2, key  # noqa: E402
from tests.test_airtable_sync_two_way_cluster_links import ADDED as LINK_ADDED  # noqa: E402
from tests.test_airtable_sync_two_way_cluster_links import BRIDGE, C_CLIMATE, REMOVED_AT, REMOVED_HUB, LinkFixture  # noqa: E402
from tests.test_airtable_sync_two_way_hr import R, TwoWayHrFixture, http_error  # noqa: E402
from tests.test_airtable_sync_two_way_new_scopes import HUB_ADDED  # noqa: E402
from tests.test_airtable_sync_two_way_scopes import C_AI, C_SPACE, P_OCEAN, P_SCI, STEPS  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2, AirtableSyncRunV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2  # noqa: E402
from app.services import rbac_assignment_service  # noqa: E402
from app.services.airtable_sync import notifications, two_way  # noqa: E402
from app.services.airtable_sync.items import ItemBook  # noqa: E402
from app.services.airtable_sync.runner import SyncRunner  # noqa: E402
from app.services.airtable_sync.settings_service import get_settings_row  # noqa: E402

NEW_C = "recNEWCLUSTERAA01"
NEW_P = "recNEWPROGRAMAA01"


class Line:
    """Helpers on any fixture: the two_way_since line, runs, summaries."""

    def since(self, minutes: int | None = 60) -> None:
        """2-way was switched on `minutes` ago (None: NULL)."""
        self.db.expire_all()
        row = get_settings_row(self.db)
        row.two_way_since = None if minutes is None else phase6._now() - timedelta(minutes=minutes)
        self.db.commit()

    def backdate(self, model, row_id: int, minutes: int = 120) -> None:
        self.db.expire_all()
        self.db.get(model, row_id).created_at = phase6._now() - timedelta(minutes=minutes)
        self.db.commit()

    def counts(self, run, step: str) -> dict:
        return {k: v for k, v in run.summary["steps"][step].items() if k.startswith("additions_")}

    def run_any(self, steps, **start) -> AirtableSyncRunV2:
        """A run that may fail, or be scheduled."""
        runner: SyncRunner = self.make_runner()
        db = self.Session()
        try:
            started = runner.start(db, steps=list(steps), preview=False, **start)
            db.commit()
        finally:
            db.close()
        runner.launch(started)
        self.db.expire_all()
        return self.db.get(AirtableSyncRunV2, started.run_id)

    def sync_run_rows(self, run, action: str = "airtable_written") -> list[AirtableSyncLogV2]:
        return [r for r in self.logs(run, action) if r.actor_email == "sync run"]

    def creates(self) -> list[tuple]:
        return [c for c in self.sink.calls if c[0] == "create"]

    def no_calls(self) -> None:
        self.assertEqual(self.sink.calls, [])


class FailByName:
    """Make a sink's create fail for one name (a refused row)."""

    @staticmethod
    def install(sink, name: str, error: Exception) -> None:
        real = sink.create

        def create(table, fields):
            if fields.get("Name") == name:
                sink.calls.append(("create", table.table_id, dict(fields)))
                raise error
            return real(table, fields)

        sink.create = create


# ─────────────────────────────────────────────────────────────────────────────
# Clusters and programs
# ─────────────────────────────────────────────────────────────────────────────


class ScopeBase(Line, LinkFixture):
    def live(self, *, origin: bool = True, switch: bool = True) -> tuple[int, int]:
        """2-way since an hour ago; a cluster and a program made since."""
        self.synced()
        self.since()
        if origin:
            self.origin_on()
        self.switch_scopes(switch)
        return self.make_scope("Moon Base", "cluster"), self.make_scope("Lunar Lab", "program")

    def sent_row(self, scope_id: int) -> dict | None:
        rec = self.hub_rec(scope_id)
        return (rec.hub_sent or {}).get("row") if rec is not None else None


class ScopeAdditionTests(ScopeBase):
    def test_a_run_creates_both_rows_and_records_them_as_sent(self) -> None:
        cid, pid = self.live()
        run = self.sync()
        self.assertEqual(
            self.creates(),
            [("create", T_CLUSTERS, {"Name": "Moon Base"}), ("create", T_PROGRAMS, {"Name": "Lunar Lab", "Origin": "Hub"})],
        )
        self.assertEqual(self.counts(run, "clusters"), {"additions_sent": 1})
        self.assertEqual(self.counts(run, "programs"), {"additions_sent": 1})
        self.assertEqual(self.items(HUB_ADDED, status=None), [])
        entry = self.sent_row(cid)
        self.assertEqual(
            {k: entry[k] for k in ("value", "by", "item_id", "run_id", "simulated", "row_id")},
            {"value": "Moon Base", "by": "sync run", "item_id": None, "run_id": run.id, "simulated": False, "row_id": "recNEWROW00000001"},
        )
        self.assertIsNone(self.get_scope(cid).airtable_record_id)  # Rule 1
        rows = self.sync_run_rows(run)
        self.assertEqual([(r.entity, r.airtable_record_id, r.resolution_item_id) for r in rows],
                         [("cluster", f"hub:{cid}", None), ("program", f"hub:{pid}", None)])

    def test_once_then_pending_then_confirmed(self) -> None:
        cid, _pid = self.live()
        self.sync()
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        self.assertEqual(self.step(run, "clusters")["airtable_writes_pending"], 1)
        self.fill_record_id(T_CLUSTERS, "recNEWROW00000001", NEW_C)
        run = self.sync()
        self.no_calls()
        self.assertEqual(self.step(run, "clusters")["airtable_writes_confirmed"], 1)
        scope = self.get_scope(cid)
        self.assertEqual((scope.airtable_record_id, scope.origin), (NEW_C, "Hub"))
        self.assertIsNone(self.hub_rec(cid))

    def test_a_scheduled_run_writes_too(self) -> None:
        self.live()
        run = self.run_any(STEPS, trigger="scheduled", scheduled_slot=phase6._now())
        self.assertEqual((run.status, len(self.creates())), ("succeeded", 2))

    def test_the_backlog_is_an_item(self) -> None:
        cid, pid = self.live()
        self.backdate(ScopeV2, cid)
        run = self.sync()
        self.assertEqual([c[1] for c in self.creates()], [T_PROGRAMS])
        self.assertEqual(self.hub_item(cid).payload["hub"], "Moon Base")
        self.assertEqual(self.counts(run, "clusters"), {})

    def test_made_exactly_when_it_was_switched_on_is_the_backlog(self) -> None:
        cid, _pid = self.live()
        self.db.expire_all()
        get_settings_row(self.db).two_way_since = self.db.get(ScopeV2, cid).created_at
        self.db.commit()
        self.sync()
        self.hub_item(cid)
        self.assertNotIn(T_CLUSTERS, [c[1] for c in self.creates()])

    def test_two_way_since_null_means_nothing_is_automatic(self) -> None:
        cid, pid = self.live()
        self.since(None)
        self.sync()
        self.no_calls()
        self.hub_item(cid)
        self.hub_item(pid)

    def test_one_way_writes_and_lists_nothing(self) -> None:
        self.live()
        self.set_mode("one_way")
        run = self.sync()
        self.no_calls()
        self.assertEqual((self.items(HUB_ADDED), self.counts(run, "clusters")), ([], {}))

    def test_a_preview_lists_and_writes_nothing(self) -> None:
        cid, pid = self.live()
        before = self.hub_counts()
        run = self.sync(preview=True)
        self.no_calls()
        self.assertEqual(self.hub_counts(), before)
        self.assertEqual(
            [(r.action, r.hub_id, r.old_value) for r in self.logs(run) if r.action.startswith("would_write")],
            [("would_write_scope_hub_added", cid, "live"), ("would_write_scope_hub_added", pid, "live")],
        )
        self.assertEqual(self.logs(run, "would_raise_scope_hub_added"), [])
        self.assertEqual(self.counts(run, "clusters"), {"additions_would_send": 1})

    def test_a_preview_says_when_it_would_only_simulate(self) -> None:
        self.live(switch=False)
        run = self.sync(preview=True)
        self.assertEqual({r.old_value for r in self.logs(run, "would_write_scope_hub_added")}, {"simulated"})

    def test_a_program_without_the_origin_setting_is_only_counted(self) -> None:
        self.live(origin=False)
        run = self.sync()
        self.assertEqual([c[1] for c in self.creates()], [T_CLUSTERS])
        self.assertEqual(self.step(run, "programs")["hub_programs_origin_unset"], 1)

    def test_a_scope_the_sync_made_is_never_an_addition(self) -> None:
        """Origin Airtable, with no Record ID (an admin cleared it)."""
        cid, _pid = self.live()
        self.db.get(ScopeV2, cid).origin = "Airtable"
        self.db.commit()
        self.sync()
        self.hub_item(cid)
        self.assertNotIn(T_CLUSTERS, [c[1] for c in self.creates()])

    def test_a_new_program_carries_its_linked_clusters(self) -> None:
        _cid, pid = self.live()
        self.put_under(C_SPACE, pid)
        self.sync()
        self.assertEqual(self.creates()[1][2], {"Name": "Lunar Lab", "Origin": "Hub", BRIDGE: C_SPACE})

    def test_keep_in_hub_only_before_is_no_item_and_no_write(self) -> None:
        cid, pid = self.live()
        self.since(None)
        self.sync()
        self.answer_ok(self.hub_item(cid).id, "keep_hub")
        self.since()
        self.sync()
        self.assertEqual([c[1] for c in self.creates()], [T_PROGRAMS])
        self.assertEqual(self.items(HUB_ADDED), [])
        # Renamed afterwards: it was a decision once, so it is asked (owner).
        self.db.get(ScopeV2, cid).name = "Moon Base Two"
        self.db.commit()
        self.sink.calls.clear()
        self.sync()
        self.no_calls()
        self.assertEqual(self.hub_item(cid).payload["hub"], "Moon Base Two")

    def test_an_open_item_of_the_same_thing_is_closed_by_the_write(self) -> None:
        cid, _pid = self.live()
        self.since(None)
        self.sync()
        item = self.hub_item(cid)
        self.since()
        run = self.sync()
        self.db.expire_all()
        item = self.db.get(AirtableSyncItemV2, item.id)
        self.assertEqual((item.status, item.resolution), ("resolved", "auto_closed"))
        self.assertEqual(len(self.logs(run, "item_auto_closed", f"hub:{cid}")), 1)
        self.assertEqual(self.step(run, "clusters")["items_closed"], 1)

    def test_something_airtable_deleted_and_an_admin_kept_is_never_written(self) -> None:
        """In the next run, in any later one, and with a marker that says so:
        the scope is Hub-made and newer than `two_way_since`."""
        cid, _pid = self.live()
        self.sync()
        self.fill_record_id(T_CLUSTERS, "recNEWROW00000001", NEW_C)
        self.sync()
        self.tables[T_CLUSTERS]["records"] = [r for r in self.tables[T_CLUSTERS]["records"] if r["id"] != "recNEWROW00000001"]
        self.sync()
        self.answer_ok(self.item("scope_deleted", NEW_C).id, "keep_hub_only")
        self.sink.calls.clear()
        for _ in range(2):
            self.sync()
            self.no_calls()
            self.hub_item(cid)

    def test_a_kept_scope_renamed_is_still_an_item(self) -> None:
        self.test_something_airtable_deleted_and_an_admin_kept_is_never_written()
        self.db.query(ScopeV2).filter_by(name="Moon Base").one().name = "Moon Base Two"
        self.db.commit()
        self.sync()
        self.no_calls()


class ScopeFailureTests(ScopeBase):
    def test_a_refused_one_is_an_item_with_the_reason_and_the_others_go(self) -> None:
        cid, pid = self.live()
        FailByName.install(self.sink, "Moon Base", http_error(422, "INVALID"))
        second = self.make_scope("Mars Base", "cluster")
        run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(self.counts(run, "clusters"), {"additions_failed": 1, "additions_sent": 1})
        self.assertEqual(self.counts(run, "programs"), {"additions_sent": 1})
        item = self.hub_item(cid)
        self.assertEqual((item.payload["refused"]["code"], item.payload["refused"]["run_id"]), ("airtable_write_failed", run.id))
        self.assertTrue(item.payload["refused"]["message"])
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assertIsNotNone(self.sent_row(second))
        self.assertIsNone(self.sent_row(cid))
        self.assertEqual([r.hub_id for r in self.logs(run, "airtable_auto_write_refused")], [cid])

    def test_only_accept_hub_retries_it(self) -> None:
        cid, _pid = self.live()
        real = self.sink.create
        FailByName.install(self.sink, "Moon Base", http_error(422))
        self.sync()
        self.sink.calls.clear()
        self.sink.create = real
        run = self.sync()
        self.no_calls()
        item = self.hub_item(cid)
        self.assertEqual(item.payload["refused"]["code"], "airtable_write_failed")  # the reason stays
        self.assertEqual(item.last_run_id, run.id)
        self.answer_ok(item.id)
        self.assertEqual(len(self.creates()), 1)
        entry = self.sent_row(cid)
        self.assertEqual((entry["by"], entry["item_id"], "run_id" in entry), (ADMIN_EMAIL, item.id, False))

    def test_a_changed_thing_is_tried_again(self) -> None:
        cid, _pid = self.live()
        FailByName.install(self.sink, "Moon Base", http_error(422))
        self.sync()
        item = self.hub_item(cid)
        self.db.get(ScopeV2, cid).name = "Moon Base Two"
        self.db.commit()
        self.sync()
        self.assertEqual(self.creates()[-1][2], {"Name": "Moon Base Two"})
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "resolved")

    def test_a_general_failure_stops_the_writes_not_the_run(self) -> None:
        cid, pid = self.live()
        second = self.make_scope("Mars Base", "cluster")
        self.sink.fail["find"] = http_error(401)
        run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(self.counts(run, "clusters"), {"additions_failed": 1, "additions_deferred": 1})
        self.assertEqual(self.counts(run, "programs"), {"additions_deferred": 1})
        stopped = self.logs(run, "airtable_auto_write_stopped")
        self.assertEqual([(r.old_value, r.actor_email) for r in stopped], [("airtable_token_refused", "sync run")])
        self.assertEqual(self.items(HUB_ADDED), [])
        self.assertEqual(len([c for c in self.sink.calls if c[0] == "find"]), 1)
        del self.sink.fail["find"]
        self.sync()
        self.assertEqual([self.sent_row(s) is not None for s in (cid, second, pid)], [True] * 3)

    def test_an_unexpected_error_stops_the_writes_not_the_run(self) -> None:
        self.live()
        with mock.patch.object(two_way, "_refuse_name_clash", side_effect=RuntimeError("boom")):
            run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertEqual([r.new_value for r in self.logs(run, "airtable_auto_write_stopped")], ["RuntimeError"])
        self.sync()
        self.assertEqual(len(self.creates()), 2)

    def test_an_open_item_survives_a_general_failure(self) -> None:
        cid, pid = self.live()
        self.since(None)
        self.sync()
        self.since()
        self.sink.fail["find"] = http_error(401)
        self.sync()
        self.hub_item(cid)
        self.hub_item(pid)

    def test_the_limit_oldest_first_simulated_too_per_table(self) -> None:
        self.settings.AIRTABLE_SYNC_AUTO_ADD_MAX = 1
        cid, pid = self.live(switch=False)
        older = self.make_scope("Mars Base", "cluster")
        self.backdate(ScopeV2, older, 30)
        run = self.sync()
        self.assertEqual(self.counts(run, "clusters"), {"additions_simulated": 1, "additions_deferred": 1})
        self.assertEqual(self.counts(run, "programs"), {"additions_simulated": 1})
        self.assertIsNotNone(self.sent_row(older))
        self.assertIsNone(self.sent_row(cid))
        self.assertEqual(self.items(HUB_ADDED), [])
        run = self.sync()
        self.assertEqual(self.counts(run, "clusters"), {"additions_simulated": 1})
        self.assertIsNotNone(self.sent_row(cid))

    def test_the_default_limit_is_25(self) -> None:
        self.live()
        for n in range(26):
            self.make_scope(f"Cluster {n:02d}", "cluster")
        run = self.sync()
        self.assertEqual(self.counts(run, "clusters"), {"additions_sent": 25, "additions_deferred": 2})

    def test_a_limit_of_zero_defers_everything(self) -> None:
        self.settings.AIRTABLE_SYNC_AUTO_ADD_MAX = 0
        self.live()
        run = self.sync()
        self.no_calls()
        self.assertEqual(self.counts(run, "clusters"), {"additions_deferred": 1})

    def test_a_deferred_one_with_an_open_item_keeps_it(self) -> None:
        cid, _pid = self.live()
        self.since(None)
        self.sync()
        self.since()
        self.settings.AIRTABLE_SYNC_AUTO_ADD_MAX = 0
        self.sync()
        self.hub_item(cid)

    def test_one_commit_per_write_a_later_failure_keeps_the_record(self) -> None:
        cid, _pid = self.live()
        with mock.patch.object(ItemBook, "finish", side_effect=RuntimeError("boom")):
            run = self.run_any(STEPS)
        self.assertEqual(run.status, "failed")
        self.assertIsNotNone(self.sent_row(cid))
        self.assertEqual(len(self.sync_run_rows(run)), 1)

    def test_a_retried_attempt_does_not_send_again(self) -> None:
        self.live()
        slot = phase6._now()
        with mock.patch.object(ItemBook, "finish", side_effect=RuntimeError("boom")):
            first = self.run_any(STEPS, trigger="scheduled", scheduled_slot=slot)
        second = self.run_any(STEPS, trigger="scheduled", scheduled_slot=slot)
        self.assertEqual((first.status, second.status), ("failed", "succeeded"))
        self.assertEqual(sorted(c[2]["Name"] for c in self.creates()), ["Lunar Lab", "Moon Base"])
        self.assertEqual(self.step(second, "clusters")["airtable_writes_pending"], 1)

    def test_a_crash_between_the_write_and_its_commit_never_makes_a_second_row(self) -> None:
        cid, _pid = self.live()
        self.sync()
        self.db.delete(self.hub_rec(cid))
        self.db.commit()
        self.sink.calls.clear()
        self.sync()  # the row has the name: the normal matching is about it
        self.assertEqual([c for c in self.creates() if c[1] == T_CLUSTERS], [])
        self.fill_record_id(T_CLUSTERS, "recNEWROW00000001", NEW_C)
        self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, NEW_C)

    def test_a_row_airtable_made_meanwhile_is_an_item(self) -> None:
        """Not in this run's snapshot, but there at the write."""
        cid, _pid = self.live()
        real = self.sink.find

        def find(table, formula):
            rows = real(table, formula)
            return rows or ([{"id": "recX", "fields": {"Name": "Moon Base"}}] if "moon base" in formula else rows)

        self.sink.find = find
        self.sync()
        self.assertEqual(self.hub_item(cid).payload["refused"]["code"], "airtable_record_exists")
        self.assertNotIn(T_CLUSTERS, [c[1] for c in self.creates()])

    def test_the_switch_off_simulates_and_is_not_asked_again(self) -> None:
        cid, _pid = self.live(switch=False)
        run = self.sync()
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(self.counts(run, "clusters"), {"additions_simulated": 1})
        self.assertEqual(len(self.sync_run_rows(run, "airtable_write_simulated")), 2)
        self.assertTrue(self.sent_row(cid)["simulated"])
        run = self.sync()
        self.assertEqual((self.sink.writes(), self.counts(run, "clusters"), self.items(HUB_ADDED)), ([], {}, []))

    def test_the_run_note_says_what_was_sent(self) -> None:
        self.live()
        FailByName.install(self.sink, "Moon Base", http_error(422))
        run = self.sync()
        line = notifications.finished_line(self.db, run)
        self.assertTrue(line.endswith(", 1 Hub changes, 1 sent to Airtable, 1 could not be sent"), line)

    def test_the_run_note_in_test_mode(self) -> None:
        self.live(switch=False)
        line = notifications.finished_line(self.db, self.sync())
        self.assertTrue(line.endswith(", 2 sent to Airtable (simulated)"), line)

    def test_the_hub_changed_under_the_run(self) -> None:
        cid, _pid = self.live()
        real = two_way.send_scope_added

        def send(db, **kw):
            if kw["scope_id"] == cid:
                db.get(ScopeV2, cid).name = "Renamed"
                db.commit()
            return real(db, **kw)

        with mock.patch.object(two_way, "send_scope_added", send):
            run = self.sync()
        self.assertNotIn(T_CLUSTERS, [c[1] for c in self.creates()])
        self.assertEqual(self.counts(run, "clusters"), {"additions_deferred": 1})
        self.assertEqual(self.items(HUB_ADDED), [])
        self.sync()
        self.assertIn(("create", T_CLUSTERS, {"Name": "Renamed"}), self.creates())


# ─────────────────────────────────────────────────────────────────────────────
# Cluster links
# ─────────────────────────────────────────────────────────────────────────────


class LinkAdditionTests(ScopeBase):
    def on(self, *, switch: bool = True) -> None:
        self.synced()
        self.since()
        self.switch_scopes(switch)

    def texts(self) -> list[str]:
        return [c[3][BRIDGE] for c in self.bridge_updates()]

    def edge_id(self, cluster: str, program: str) -> int:
        self.db.expire_all()
        return self.db.query(ScopeEdgeV2.id).filter_by(parent_scope_id=self.sid(cluster), child_scope_id=self.sid(program)).one()[0]

    def test_a_run_writes_the_full_list_then_it_is_confirmed(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        run = self.sync()
        self.assertEqual(self.texts(), [f"{C_SPACE},{C_CLIMATE}"])
        self.assertEqual(self.counts(run, "programs"), {"additions_sent": 1})
        self.assertEqual(self.links(), [])
        entry = self.entry(P_OCEAN, C_CLIMATE)
        self.assertEqual((entry["op"], entry["by"], entry["run_id"], entry["item_id"]), ("add", "sync run", run.id, None))
        self.assertEqual(self.base_clusters(P_OCEAN), [C_SPACE])  # Rule 1
        self.assertEqual([r.airtable_record_id for r in self.sync_run_rows(run)], [P_OCEAN])
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        self.assertEqual(self.step(run, "programs")["airtable_writes_pending"], 1)
        self.automation(P_OCEAN)
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)
        self.assertEqual(self.edges(P_OCEAN)[C_CLIMATE], "manual")
        self.no_calls()

    def test_several_new_links_of_one_program_build_on_each_other(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        self.put_under(C_AI, P_OCEAN)
        run = self.sync()
        self.assertEqual(self.texts(), [f"{C_SPACE},{C_CLIMATE}", f"{C_SPACE},{C_CLIMATE},{C_AI}"])
        self.assertEqual(self.counts(run, "programs"), {"additions_sent": 2})

    def test_also_when_the_automation_runs_between_the_two(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        self.put_under(C_AI, P_OCEAN)
        real = self.sink.update

        def update(table, row_id, fields):
            out = real(table, row_id, fields)
            self.automation(P_OCEAN)
            return out

        self.sink.update = update
        run = self.sync()
        self.assertEqual(self.counts(run, "programs"), {"additions_sent": 2})
        self.assertEqual(self.texts()[-1].split(","), [C_SPACE, C_CLIMATE, C_AI])
        self.assertEqual(self.links(), [])

    def test_someone_elses_change_meanwhile_is_an_item(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        real = self.sink.find

        def find(table, formula):
            rows = real(table, formula)
            for r in rows:
                if r["id"] == "recAPIpoc":
                    r["fields"]["Cluster Record Id"] = [C_SPACE, C_AI]
            return rows

        self.sink.find = find
        self.sync()
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.link(LINK_ADDED, P_OCEAN, C_CLIMATE).payload["refused"]["code"], "item_stale")

    def test_a_bridge_someone_else_filled_is_an_item(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        self.air(T_PROGRAMS, P_OCEAN)[BRIDGE] = C_AI
        self.sync()
        self.assertEqual(self.texts(), [])
        self.link(LINK_ADDED, P_OCEAN, C_CLIMATE)

    def test_the_backlog_and_the_preview(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        run = self.sync(preview=True)
        self.no_calls()
        self.assertEqual([r.field for r in self.logs(run, "would_write_cluster_edge_hub_added")], [C_CLIMATE])
        self.backdate(ScopeEdgeV2, self.edge_id(C_CLIMATE, P_OCEAN))
        self.sync()
        self.no_calls()
        self.link(LINK_ADDED, P_OCEAN, C_CLIMATE)

    def test_one_way_writes_nothing(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        self.set_mode("one_way")
        self.sync()
        self.no_calls()

    def test_kept_after_airtable_dropped_it_is_never_written(self) -> None:
        self.on()
        self.set_cri(P_OCEAN, None)
        self.sync()
        self.answer_ok(self.link(REMOVED_AT, P_OCEAN, C_SPACE).id, "keep")
        self.sink.calls.clear()
        # The sync made this edge after 2-way was switched on.
        for _ in range(2):
            self.sync()
            self.no_calls()
        self.assertEqual(self.links(), [])
        # Even when the remembered Keep is lost (the record linked anew).
        rec = self.rec("program", P_OCEAN)
        rec.hub_sent = None
        self.db.commit()
        self.sync()
        self.no_calls()
        self.link(LINK_ADDED, P_OCEAN, C_SPACE)

    def test_a_hand_made_link_airtable_dropped_is_never_written(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        self.set_cri(P_OCEAN, [C_SPACE, C_CLIMATE])
        self.sync()  # agreed
        self.set_cri(P_OCEAN, [C_SPACE])
        for _ in range(3):  # the base forgets it after the first
            self.sync()
            self.no_calls()
            self.link(LINK_ADDED, P_OCEAN, C_CLIMATE)
        # Taken out and put back by an admin: a new link, so an addition.
        self.drop_edge(C_CLIMATE, P_OCEAN)
        self.put_under(C_CLIMATE, P_OCEAN)
        self.sync()
        self.assertEqual(self.texts(), [f"{C_SPACE},{C_CLIMATE}"])

    def test_a_sent_link_airtable_dropped_later_is_never_written_again(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        self.sync()
        self.automation(P_OCEAN)
        self.sync()
        self.set_cri(P_OCEAN, [C_SPACE])
        self.sink.calls.clear()
        for _ in range(2):
            self.sync()
            self.no_calls()
            self.link(LINK_ADDED, P_OCEAN, C_CLIMATE)

    def test_keep_in_hub_only_then_made_again_is_an_item(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        self.since(None)
        self.sync()
        self.answer_ok(self.link(LINK_ADDED, P_OCEAN, C_CLIMATE).id, "keep_hub")
        self.since()
        self.sync()
        self.assertEqual(self.links(), [])
        self.drop_edge(C_CLIMATE, P_OCEAN)
        # SQLite gives the new edge the old one's id; a real database does not.
        self.raw_edge(self.sid(C_AI), self.sid(P_OCEAN))
        self.put_under(C_CLIMATE, P_OCEAN)
        self.db.query(AirtableSyncItemV2).filter_by(kind=LINK_ADDED).update({"fingerprint": "old"})
        self.db.commit()
        self.sync()
        self.assertEqual([t for t in self.texts() if C_CLIMATE in t], [])
        self.link(LINK_ADDED, P_OCEAN, C_CLIMATE)

    def test_links_and_programs_share_the_programs_limit_oldest_first(self) -> None:
        self.settings.AIRTABLE_SYNC_AUTO_ADD_MAX = 1
        self.on()
        self.origin_on()
        pid = self.make_scope("Lunar Lab", "program")
        self.put_under(C_CLIMATE, P_OCEAN)
        self.backdate(ScopeEdgeV2, self.edge_id(C_CLIMATE, P_OCEAN), 30)
        run = self.sync()
        self.assertEqual((len(self.texts()), self.creates()), (1, []))
        self.assertEqual(self.counts(run, "programs"), {"additions_sent": 1, "additions_deferred": 1})
        self.sync()
        self.assertIsNotNone(self.sent_row(pid))

    def test_already_there_needs_no_write_and_no_item(self) -> None:
        self.on()
        self.put_under(C_CLIMATE, P_OCEAN)
        real = self.sink.find

        def find(table, formula):
            rows = real(table, formula)
            for r in rows:
                if r["id"] == "recAPIpoc":
                    r["fields"]["Cluster Record Id"] = [C_SPACE, C_CLIMATE]
            return rows

        self.sink.find = find
        run = self.sync()
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.links(), [])
        self.assertEqual(len(self.sync_run_rows(run, "airtable_already_equal")), 1)

    def test_a_new_cluster_with_an_existing_program_takes_several_runs(self) -> None:
        self.on()
        cid = self.make_scope("Moon Base", "cluster")
        self.put_under(cid, P_OCEAN)
        self.sync()
        self.assertEqual((len(self.creates()), self.texts()), (1, []))
        self.fill_record_id(T_CLUSTERS, "recNEWROW00000001", NEW_C)
        self.sync()
        self.assertEqual(self.texts(), [f"{C_SPACE},{NEW_C}"])

    def test_a_removed_link_is_never_sent_by_a_run(self) -> None:
        self.on()
        self.drop_edge(C_SPACE, P_OCEAN)
        self.sync()
        self.no_calls()
        self.link(REMOVED_HUB, P_OCEAN, C_SPACE)

    # ── D23 ──────────────────────────────────────────────────────────────

    def test_d23_a_simulated_link_comes_back_as_its_item(self) -> None:
        self.on(switch=False)
        self.put_under(C_CLIMATE, P_OCEAN)
        self.sync()
        self.assertTrue(self.entry(P_OCEAN, C_CLIMATE)["simulated"])
        self.sync()
        self.assertEqual(self.links(), [])  # the switch is still off
        self.switch_scopes(True)
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        item = self.link(LINK_ADDED, P_OCEAN, C_CLIMATE)
        self.assertEqual(len(self.logs(run, "simulated_write_reopened", P_OCEAN)), 1)
        self.assertEqual(self.step(run, "programs").get("airtable_writes_pending", 0), 0)
        # Not asked twice, still open, still no write.
        run = self.sync()
        self.no_calls()
        self.assertEqual(self.link(LINK_ADDED, P_OCEAN, C_CLIMATE).id, item.id)
        self.assertEqual(self.logs(run, "simulated_write_reopened", P_OCEAN), [])
        self.answer_ok(item.id)
        self.assertEqual(self.texts(), [f"{C_SPACE},{C_CLIMATE}"])
        self.assertFalse(self.entry(P_OCEAN, C_CLIMATE)["simulated"])

    def test_d23_keep_in_hub_only_is_quiet_for_good(self) -> None:
        self.on(switch=False)
        self.put_under(C_CLIMATE, P_OCEAN)
        self.sync()
        self.switch_scopes(True)
        self.sync()
        self.answer_ok(self.link(LINK_ADDED, P_OCEAN, C_CLIMATE).id, "keep_hub")
        self.sink.calls.clear()
        for _ in range(2):
            self.sync()
            self.no_calls()
        self.assertEqual(self.links(), [])

    def test_d23_a_simulated_link_is_in_nobody_elses_list(self) -> None:
        """Another link sent for real must not carry the simulated one along."""
        self.on(switch=False)
        self.put_under(C_CLIMATE, P_OCEAN)
        self.sync()
        self.switch_scopes(True)
        self.put_under(C_AI, P_OCEAN)
        self.sync()
        self.assertEqual(self.texts(), [f"{C_SPACE},{C_AI}"])
        self.link(LINK_ADDED, P_OCEAN, C_CLIMATE)

    def test_d23_a_simulated_removal_comes_back(self) -> None:
        self.on(switch=False)
        self.drop_edge(C_SPACE, P_OCEAN)
        self.sync()
        self.answer_ok(self.link(REMOVED_HUB, P_OCEAN, C_SPACE).id)
        self.sync()
        self.assertEqual(self.links(), [])
        self.switch_scopes(True)
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        self.link(REMOVED_HUB, P_OCEAN, C_SPACE)
        self.assertEqual(len(self.logs(run, "simulated_write_reopened", P_OCEAN)), 1)
        self.assertNotIn(C_SPACE, self.edges(P_OCEAN))

    def test_d23_a_simulated_put_back_comes_back(self) -> None:
        self.on(switch=False)
        self.set_cri(P_OCEAN, None)
        self.sync()
        self.answer_ok(self.link(REMOVED_AT, P_OCEAN, C_SPACE).id)
        self.sync()
        self.assertEqual(self.links(), [])
        self.switch_scopes(True)
        self.sync()
        self.link(REMOVED_AT, P_OCEAN, C_SPACE)
        self.assertEqual(self.texts(), [])


class ScopeD23Tests(ScopeBase):
    def simulated(self) -> int:
        cid, _pid = self.live(switch=False)
        self.sync()
        self.switch_scopes(True)
        self.sink.calls.clear()
        return cid

    def test_a_simulated_create_comes_back_as_its_item_never_a_write(self) -> None:
        cid = self.simulated()
        run = self.sync()
        self.no_calls()
        item = self.hub_item(cid)
        self.assertEqual([r.field for r in self.logs(run, "simulated_write_reopened", f"hub:{cid}")], ["row"])
        self.assertEqual(self.step(run, "clusters")["simulated_writes_reopened"], 1)
        self.sync()
        self.no_calls()
        self.assertEqual(self.hub_item(cid).id, item.id)
        self.answer_ok(item.id)
        self.assertEqual([c[2] for c in self.creates()], [{"Name": "Moon Base"}])
        self.assertFalse(self.sent_row(cid)["simulated"])
        self.sync()
        self.assertEqual([i for i in self.items(HUB_ADDED) if i.hub_id == cid], [])

    def test_also_one_an_admin_clicked(self) -> None:
        cid, _pid = self.live(switch=False)
        self.since(None)
        self.sync()
        self.answer_ok(self.hub_item(cid).id)
        self.switch_scopes(True)
        self.since()
        self.sync()
        self.hub_item(cid)
        self.assertNotIn(T_CLUSTERS, [c[1] for c in self.creates()])

    def test_keep_in_hub_only_is_quiet_for_good(self) -> None:
        cid = self.simulated()
        self.sync()
        self.answer_ok(self.hub_item(cid).id, "keep_hub")
        self.sync()
        self.no_calls()
        self.assertEqual([i for i in self.items(HUB_ADDED) if i.hub_id == cid], [])

    def test_the_switch_off_again_is_quiet(self) -> None:
        cid = self.simulated()
        self.sync()
        self.switch_scopes(False)
        self.sync()
        self.assertEqual(self.items(HUB_ADDED), [])

    def test_one_way_reopens_nothing(self) -> None:
        self.simulated()
        self.set_mode("one_way")
        run = self.sync()
        self.assertEqual((self.items(HUB_ADDED), self.logs(run, "simulated_write_reopened")), ([], []))

    def test_a_preview_shows_it_and_changes_nothing(self) -> None:
        cid = self.simulated()
        before = self.hub_counts()
        run = self.sync(preview=True)
        self.assertEqual([r.hub_id for r in self.logs(run, "would_raise_scope_hub_added")][0], cid)
        self.assertEqual(self.hub_counts(), before)

    def test_a_simulated_rename_comes_back(self) -> None:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        self.sync()
        self.answer_ok(self.item("scope_name_hub_changed", C_SPACE).id)
        self.sync()
        self.assertEqual(self.items("scope_name_hub_changed"), [])
        self.switch_scopes(True)
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        item = self.item("scope_name_hub_changed", C_SPACE)
        self.assertEqual(len(self.logs(run, "simulated_write_reopened", C_SPACE)), 1)
        self.sync()
        self.assertEqual(self.item("scope_name_hub_changed", C_SPACE).id, item.id)
        self.answer_ok(item.id)
        self.assertEqual(len(self.updates()), 1)
        self.sync()
        self.assertEqual(self.items("scope_name_hub_changed"), [])

    def test_a_simulated_rename_kept_is_quiet(self) -> None:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        self.sync()
        self.answer_ok(self.item("scope_name_hub_changed", C_SPACE).id)
        self.switch_scopes(True)
        self.sync()
        self.answer_ok(self.item("scope_name_hub_changed", C_SPACE).id, "keep_hub")
        self.sync()
        self.assertEqual(self.items("scope_name_hub_changed"), [])

    def test_a_real_one_is_never_reopened(self) -> None:
        self.live()
        self.sync()
        run = self.sync()
        self.assertEqual((self.items(HUB_ADDED), self.logs(run, "simulated_write_reopened")), ([], []))


# ─────────────────────────────────────────────────────────────────────────────
# Assignments
# ─────────────────────────────────────────────────────────────────────────────


class RoleBase(Line, RowsFixture):
    def on(self, *, switch: bool = True) -> None:
        self.ready()
        self.since()
        self.switch(switch)

    def given(self, n: int = 3, role: int | None = None, program: str = P2, **kw) -> int:
        self.on(**kw)
        return self.give_by_hand(n, role if role is not None else self.lead_role, program)


class RoleAdditionTests(RoleBase):
    def test_a_run_creates_the_row_then_it_is_adopted(self) -> None:
        aid = self.given()
        run = self.sync()
        self.assertEqual(
            self.writes(), [("create", T_ROLES, {"Designation": "Program Lead", EMP_BRIDGE: R(3), PROG_BRIDGE: P2})]
        )
        self.assertEqual(self.counts(run, "program_roles"), {"additions_sent": 1})
        self.assertEqual(self.items(ROLE_ADDED, status=None), [])
        entry = self.sent_row(aid)
        self.assertEqual((entry["by"], entry["run_id"], entry["item_id"], entry["key"]), ("sync run", run.id, None, key(3, P2)))
        self.assertEqual(self.assignment(aid).source, "manual")  # Rule 1
        self.assertIsNone(self.pair_rec(3, P2))
        row = self.sync_run_rows(run)[0]
        self.assertEqual((row.airtable_record_id, row.entity), (key(3, P2), "program_role"))
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        self.assertEqual(self.pr(run)["airtable_writes_pending"], 1)
        self.automation(entry["row_id"])
        run = self.sync()
        self.no_calls()
        self.assertEqual(self.pr(run)["airtable_writes_confirmed"], 1)
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertIsNone(self.hub_rec(aid))

    def test_a_scheduled_run_writes_too(self) -> None:
        self.given()
        run = self.run_any(phase6.ALL_STEPS, trigger="scheduled", scheduled_slot=phase6._now())
        self.assertEqual((run.status, len(self.writes())), ("succeeded", 1))

    def test_one_given_by_delegation_is_automatic_too(self) -> None:
        aid = self.given()
        self.db.get(RoleAssignmentV2, aid).granted_by_user_id = self.member
        self.db.commit()
        self.sync()
        self.assertEqual(len(self.writes()), 1)

    def test_rule_1_the_row_vanishes_and_nothing_is_lost(self) -> None:
        aid = self.given()
        self.sync()
        self.drop_row(self.sent_row(aid)["row_id"])
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        self.assertEqual((self.assignment(aid).source, self.pr(run)["airtable_writes_pending"]), ("manual", 1))

    def test_the_backlog_is_an_item_also_when_edited_since(self) -> None:
        aid = self.given()
        self.backdate(RoleAssignmentV2, aid)
        self.sync()
        self.assertEqual(self.writes(), [])
        self.item(ROLE_ADDED, key(3, P2))
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.member_role, scope_id=None)
        self.db.commit()
        self.sync()
        self.assertEqual(self.writes(), [])
        self.item(ROLE_ADDED, key(3, P2))

    def test_one_edited_before_its_first_run_is_still_an_addition(self) -> None:
        aid = self.given()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.member_role, scope_id=None)
        self.db.commit()
        self.sync()
        self.assertEqual(self.writes()[0][2]["Designation"], "Member")

    def test_null_one_way_and_preview_write_nothing(self) -> None:
        self.given()
        run = self.sync(preview=True)
        self.no_calls()
        self.assertEqual(len(self.logs(run, "would_write_assignment_hub_added")), 1)
        self.assertEqual(self.logs(run, "would_raise_assignment_hub_added"), [])
        self.set_mode("one_way")
        self.sync()
        self.no_calls()
        self.set_mode()
        self.since(None)
        self.sync()
        self.no_calls()
        self.item(ROLE_ADDED, key(3, P2))

    def test_a_role_is_sent_with_its_one_designation(self) -> None:
        # One Designation per role: there is never a pick to wait for.
        self.given(role=self.advisor_role)
        self.sync()
        self.assertEqual(self.writes()[0][2]["Designation"], "Advisor")

    def test_two_hand_made_roles_need_a_pick(self) -> None:
        self.given()
        self.give_by_hand(3, self.member_role, P2)
        self.sync()
        self.no_calls()
        self.assertEqual(len(self.item(ROLE_ADDED, key(3, P2)).payload["assignments"]), 2)

    def test_an_item_that_no_longer_needs_a_pick_is_closed_by_the_write(self) -> None:
        self.given()
        other = self.give_by_hand(3, self.member_role, P2)
        self.sync()
        item = self.item(ROLE_ADDED, key(3, P2))
        rbac_assignment_service.delete_assignment(self.db, other)
        self.db.commit()
        self.sync()
        self.assertEqual(len(self.writes()), 1)
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution, "auto_closed")

    def test_keep_in_hub_only_then_the_role_changed_is_an_item(self) -> None:
        aid = self.given()
        self.since(None)
        self.sync()
        self.answer_ok(self.item(ROLE_ADDED, key(3, P2)).id, "keep_hub")
        self.since()
        self.sync()
        self.assertEqual((self.writes(), self.items(ROLE_ADDED)), ([], []))
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.member_role, scope_id=None)
        self.db.commit()
        self.sync()
        self.assertEqual(self.writes(), [])
        self.item(ROLE_ADDED, key(3, P2))

    def test_keep_in_hub_only_then_moved_is_an_item(self) -> None:
        aid = self.given()
        self.tables[T_PROGRAMS]["records"].append({"id": "recAPIp3", "fields": {"Name": "Third", "Record ID": P3}})
        self.since(None)
        self.sync()
        self.answer_ok(self.item(ROLE_ADDED, key(3, P2)).id, "keep_hub")
        self.since()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=None, scope_id=self.scope_of(P3))
        self.db.commit()
        self.sync()
        self.assertEqual(self.writes(), [])
        self.item(ROLE_ADDED, key(3, P3))

    def test_kept_after_airtable_dropped_it_is_never_written(self) -> None:
        self.on()
        self.tables[T_ROLES]["records"] = [r for r in self.tables[T_ROLES]["records"] if r["fields"].get("Employee Record ID") != R(1) or r["fields"]["Original Program Record ID"] != P2]
        self.sync()
        self.answer_ok(self.item("assignment_removed", key(1, P2)).id, "keep")
        self.sink.calls.clear()
        for _ in range(2):
            self.sync()
            self.no_calls()
        self.assertEqual(self.items(ROLE_ADDED), [])

    def test_one_kept_after_airtable_dropped_it_then_moved_is_an_item(self) -> None:
        """The marker is on the old pair; the assignment itself carries on."""
        self.on()
        row_id = self.air_rows(1, P2)[0]["id"]
        aid = self.pair_rec(1, P2).managed_assignment_id
        self.drop_row(row_id)
        self.sync()
        self.answer_ok(self.item("assignment_removed", key(1, P2)).id, "keep")
        self.tables[T_PROGRAMS]["records"].append({"id": "recAPIp3", "fields": {"Name": "Third", "Record ID": P3}})
        self.sync()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.lead_role, scope_id=self.scope_of(P3))
        self.db.commit()
        self.sink.calls.clear()
        self.sync()
        self.no_calls()
        self.item(ROLE_ADDED, key(1, P3))

    def test_a_refused_one_is_an_item_and_the_others_go(self) -> None:
        aid = self.given()
        other = self.give_by_hand(2, self.lead_role, P2)
        real = self.sink.create

        def create(table, fields):
            if fields[EMP_BRIDGE] == R(3):
                raise http_error(422)
            return real(table, fields)

        self.sink.create = create
        run = self.sync()
        self.assertEqual(self.counts(run, "program_roles"), {"additions_failed": 1, "additions_sent": 1})
        item = self.item(ROLE_ADDED, key(3, P2))
        self.assertEqual(item.payload["refused"]["code"], "airtable_write_failed")
        self.assertIsNone(self.sent_row(aid))
        self.assertIsNotNone(self.sent_row(other))
        self.sink.create = real
        self.sync()
        self.assertIsNone(self.sent_row(aid))
        self.answer_ok(self.item(ROLE_ADDED, key(3, P2)).id)
        self.assertIsNotNone(self.sent_row(aid))

    def test_a_crash_between_the_write_and_its_commit_is_an_item(self) -> None:
        aid = self.given()
        self.sync()
        row_id = self.sent_row(aid)["row_id"]
        self.db.delete(self.hub_rec(aid))
        self.db.commit()
        self.sink.calls.clear()
        self.sync()
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.item(ROLE_ADDED, key(3, P2)).payload["refused"]["code"], "airtable_record_exists")
        self.automation(row_id)  # the pair arrives: adopted as any first link
        self.sync()
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.assignment(aid).source, "airtable_sync")
        self.assertEqual(self.items(ROLE_ADDED), [])

    def test_general_failure_the_run_succeeds_and_the_next_sends(self) -> None:
        aid = self.given()
        self.sink.fail["create"] = http_error(403)
        run = self.sync()
        self.assertEqual((run.status, self.counts(run, "program_roles")), ("succeeded", {"additions_failed": 1}))
        self.assertEqual(self.items(ROLE_ADDED), [])
        del self.sink.fail["create"]
        self.sync()
        self.assertIsNotNone(self.sent_row(aid))

    def test_the_limit(self) -> None:
        self.settings.AIRTABLE_SYNC_AUTO_ADD_MAX = 1
        young = self.given()
        old = self.give_by_hand(2, self.lead_role, P2)
        self.backdate(RoleAssignmentV2, old, 30)
        run = self.sync()
        self.assertEqual(self.counts(run, "program_roles"), {"additions_sent": 1, "additions_deferred": 1})
        self.assertIsNotNone(self.sent_row(old))
        self.sync()
        self.assertIsNotNone(self.sent_row(young))

    def test_a_row_that_arrived_as_another_pair_is_asked_never_sent_again(self) -> None:
        aid = self.given()
        self.tables[T_PROGRAMS]["records"].append({"id": "recAPIp3", "fields": {"Name": "Third", "Record ID": P3}})
        self.sync()
        row_id = self.sent_row(aid)["row_id"]
        self.automation(row_id, program=P3)
        self.sink.calls.clear()
        for _ in range(2):
            self.sync()
            self.assertEqual(self.writes(), [])
            self.item(ROLE_ADDED, key(3, P2))

    def test_a_moved_one_whose_move_was_superseded_is_asked(self) -> None:
        """A synced assignment made after the switch, moved by a click: its
        created_at says "new", but it came from Airtable."""
        aid = self.given()
        self.sync()
        row_id = self.sent_row(aid)["row_id"]
        self.automation(row_id)
        self.sync()
        self.tables[T_PROGRAMS]["records"].append({"id": "recAPIp3", "fields": {"Name": "Third", "Record ID": P3}})
        self.sync()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=None, scope_id=self.scope_of(P3))
        self.db.commit()
        self.sync()
        self.answer_ok(self.item("assignment_hub_moved", key(3, P2)).id, data={"confirm_move": True})
        # Someone points the row at a third place meanwhile.
        self.row(row_id).pop(PROG_BRIDGE, None)
        self.row(row_id)["Original Program Record ID"] = P1
        self.sink.calls.clear()
        self.sync()
        self.sync()
        self.assertEqual([c for c in self.writes() if c[0] == "create"], [])


class RoleNeverTests(Line, MoveFixture):
    """Edits, deletes, moves and put-backs stay clicks, after `two_way_since`
    and with remembered answers (§9 "Runs write additions only")."""

    def on(self) -> None:
        self.ready()
        self.since()
        self.switch()

    def test_an_edit_a_delete_and_a_put_back(self) -> None:
        self.on()
        self.set_hub_role(1, self.lead_role)
        self.delete_hub_row(2)
        self.drop_row(next(r["id"] for r in self.air_rows(3)))
        self.sync()
        self.sync()
        self.no_calls()
        kinds = {i.kind for i in self.items()}
        self.assertLessEqual({"assignment_hub_changed", "assignment_hub_removed"}, kinds)

    def test_a_move(self) -> None:
        self.moved()
        self.since()
        self.switch()
        self.sync()
        self.no_calls()


class RoleD23Tests(RoleBase):
    def simulated(self) -> int:
        aid = self.given(switch=False)
        run = self.sync()
        self.assertEqual(self.counts(run, "program_roles"), {"additions_simulated": 1})
        self.switch()
        self.sink.calls.clear()
        return aid

    def test_a_simulated_create_comes_back_as_its_item_never_a_write(self) -> None:
        aid = self.simulated()
        run = self.sync()
        self.no_calls()
        item = self.item(ROLE_ADDED, key(3, P2))
        self.assertEqual(len(self.logs(run, "simulated_write_reopened", key(3, P2))), 1)
        self.sync()
        self.no_calls()
        self.assertEqual(self.item(ROLE_ADDED, key(3, P2)).id, item.id)
        self.answer_ok(item.id)
        self.assertEqual(len(self.writes()), 1)
        self.assertFalse(self.sent_row(aid)["simulated"])
        self.sync()
        self.assertEqual(self.items(ROLE_ADDED), [])

    def test_the_switch_still_off_is_nothing(self) -> None:
        self.simulated()
        self.switch(False)
        self.sync()
        self.assertEqual((self.items(ROLE_ADDED), self.writes()), ([], []))

    def test_kept_is_quiet(self) -> None:
        self.simulated()
        self.sync()
        self.answer_ok(self.item(ROLE_ADDED, key(3, P2)).id, "keep_hub")
        self.sync()
        self.assertEqual((self.items(ROLE_ADDED), self.writes()), ([], []))

    def test_a_simulated_one_edited_since_is_asked_never_written(self) -> None:
        aid = self.simulated()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.member_role, scope_id=None)
        self.db.commit()
        for _ in range(2):
            self.sync()
            self.no_calls()
            self.item(ROLE_ADDED, key(3, P2))

    def test_also_with_the_switch_still_off(self) -> None:
        aid = self.given(switch=False)
        self.sync()
        rbac_assignment_service.update_assignment(self.db, aid, role_id=self.member_role, scope_id=None)
        self.db.commit()
        run = self.sync()
        run = self.sync()
        self.assertEqual(self.counts(run, "program_roles"), {})
        self.item(ROLE_ADDED, key(3, P2))

    def test_a_simulated_designation_and_delete_come_back(self) -> None:
        self.ready()
        self.set_hub_role(1, self.lead_role)
        self.delete_hub_row(3)
        self.sync()
        self.answer_ok(self.item("assignment_hub_changed", key(1)).id)
        self.answer_ok(self.item("assignment_hub_removed", key(3)).id, data={"confirm_delete": True})
        self.sync()
        self.assertEqual(self.new_items(), [])
        self.switch()
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        self.item("assignment_hub_changed", key(1))
        self.item("assignment_hub_removed", key(3))
        self.assertEqual(len(self.logs(run, "simulated_write_reopened")), 2)
        run = self.sync()
        self.item("assignment_hub_changed", key(1))
        self.assertEqual(self.logs(run, "simulated_write_reopened"), [])

    def test_a_simulated_put_back_comes_back(self) -> None:
        self.ready()
        self.drop_row(next(r["id"] for r in self.air_rows(1, P2)))
        self.sync()
        self.answer_ok(self.item("assignment_removed", key(1, P2)).id)
        self.sync()
        self.assertEqual(self.items("assignment_removed"), [])
        self.switch()
        self.sink.calls.clear()
        self.sync()
        self.no_calls()
        self.item("assignment_removed", key(1, P2))


class MoveD23Tests(Line, MoveFixture):
    def test_a_simulated_move_comes_back(self) -> None:
        item, aid = self.moved()
        self.switch(False)
        self.answer_ok(item.id, data={"confirm_move": True})
        self.sync()
        self.assertEqual(self.items("assignment_hub_moved"), [])
        self.switch()
        self.sink.calls.clear()
        run = self.sync()
        self.no_calls()
        self.assertEqual(len(self.items("assignment_hub_moved")), 1)
        self.assertEqual(len(self.logs(run, "simulated_write_reopened")), 1)
        self.assertIsNone(self.hub_rec(aid))


class HrD23Tests(Line, TwoWayHrFixture):
    FIELD = "first_name"

    def simulated(self) -> AirtableSyncItemV2:
        """Bo's First Name sent while the Users switch is off."""
        self.set_mode()
        self.run_sync()
        item = next(i for i in self.items("field_conflict", rid=R(2)) if i.field == self.FIELD)
        for other in self.items("field_conflict", rid=R(2)):
            if other.id != item.id:
                self.resolved_ok(other.id, "keep_current")
        self.accept_hub_ok(item.id)
        self.run_sync()
        self.assertEqual(self.items("field_conflict", rid=R(2)), [])
        return item

    def entry(self) -> dict | None:
        return (self.record(R(2)).hub_sent or {}).get(self.FIELD)

    def reopened(self):
        self.simulated()
        self.switch_users(True)
        self.sink.calls.clear()
        run = self.run_sync()
        self.assertEqual(self.sink.calls, [])
        return run, self.item("field_conflict", R(2), self.FIELD)

    def test_it_comes_back_as_its_conflict_and_stays_until_answered(self) -> None:
        run, item = self.reopened()
        self.assertEqual([r.field for r in self.logs(run, "simulated_write_reopened", R(2))], [self.FIELD])
        self.assertEqual((item.payload["airtable"], item.payload["hub"]), ("Bo", "Robert"))
        run = self.run_sync()
        self.assertEqual(self.item("field_conflict", R(2), self.FIELD).id, item.id)
        self.assertEqual(self.logs(run, "simulated_write_reopened", R(2)), [])

    def test_accept_hub_sends_it_for_real(self) -> None:
        _run, item = self.reopened()
        self.accept_hub_ok(item.id)
        self.assertEqual(len(self.sink.writes()), 1)
        self.assertFalse(self.entry()["simulated"])
        self.run_sync()
        self.assertEqual(self.items("field_conflict", rid=R(2)), [])

    def test_keep_current_is_quiet(self) -> None:
        _run, item = self.reopened()
        self.resolved_ok(item.id, "keep_current")
        self.run_sync()
        self.assertEqual(self.items("field_conflict", rid=R(2)), [])
        self.assertEqual(self.by_rid(R(2)).first_name, "Robert")
        self.assertIsNone(self.entry())

    def test_accept_airtable_takes_airtables(self) -> None:
        _run, item = self.reopened()
        self.resolved_ok(item.id, "accept_airtable")
        self.assertEqual(self.by_rid(R(2)).first_name, "Bo")
        self.run_sync()
        self.assertEqual(self.items("field_conflict", rid=R(2)), [])
        self.assertIsNone(self.entry())

    def test_the_switch_still_off_is_nothing(self) -> None:
        self.simulated()
        run = self.run_sync()
        self.assertEqual(self.items("field_conflict", rid=R(2)), [])
        self.assertEqual(self.users_summary(run)["airtable_writes_pending"], 1)

    def test_a_preview_shows_it_and_changes_nothing(self) -> None:
        self.simulated()
        self.switch_users(True)
        run = self.run_sync(preview=True)
        self.assertEqual([r.field for r in self.logs(run, "would_raise_field_conflict", R(2))], [self.FIELD])
        self.assertNotIn("reopened", self.entry())
