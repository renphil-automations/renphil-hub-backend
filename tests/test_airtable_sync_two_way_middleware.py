"""Airtable sync, 2-way through the middleware (AI Docs/plan_airtable_middleware_2026-12-10.md
§5, phase C-3).

Every test here runs with `AIRTABLE_SYNC_SOURCE=middleware`: the run READS
the fixture's tables through the middleware source, and every writer is
built from the app's own sink config (`middleware_sink.build_sink_config`),
so the environment's switch `AIRTABLE_MIDDLEWARE_WRITES` and each table's
switch really decide whether a write is sent. Both go to the in-memory
middleware (tests/airtable_sync_fake_middleware.py): nothing leaves the
process.

Per kind of change (plan §5.5): the click end to end (fresh Hub state, the
read and the stale check against what the item showed and against the last
run's read, the write, the commit, the log row), a stale refusal on each
side, Rule 1's base after the click and after the next run. Then the
switches (nothing but reads while either is off; simulated markers once
they are on), Designation PATCH bodies and refusals, the move's order and
failures, creating programs, the guard, and the two new click checks (the
last run's read, Q6; the pair's row ids, Q7).
"""
from __future__ import annotations

import unittest
from unittest import mock

from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests import airtable_sync_fake_middleware as fm  # noqa: E402

from app.services.airtable_sync import airtable_reader  # noqa: E402
from app.services.airtable_sync.middleware_source import MiddlewareSource  # noqa: E402
from app.services.airtable_sync.runner import SyncRunner  # noqa: E402


class MiddlewareMode:
    """Mixed in BEFORE a fixture that installs the fake as `self.sink`: the
    middleware source, the app's own sink config, the environment's switch
    off unless a test turns it on (`env`)."""

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        s = self.settings  # type: ignore[attr-defined]
        s.AIRTABLE_SYNC_SOURCE = "middleware"
        s.AIRTABLE_MIDDLEWARE_URL = fm.URL
        s.AIRTABLE_MIDDLEWARE_API_KEY = fm.API_KEY
        s.AIRTABLE_MIDDLEWARE_WRITES = "off"
        fm.use_real_config(self, self.sink)  # type: ignore[attr-defined]

    def env(self, on: bool = True) -> None:
        self.settings.AIRTABLE_MIDDLEWARE_WRITES = "on" if on else "off"  # type: ignore[attr-defined]

    def make_runner(self) -> SyncRunner:
        fake = self.sink  # type: ignore[attr-defined]

        def source(config):
            assert config.source == airtable_reader.SOURCE_MIDDLEWARE, "these tests read through the middleware"
            return MiddlewareSource(config, session=fake, sleep=lambda _s: None)

        return SyncRunner(
            session_factory=self.Session,  # type: ignore[attr-defined]
            executor=lambda fn: fn(),
            source_factory=source,
            settings_provider=lambda: self.settings,  # type: ignore[attr-defined]
            heartbeat_interval=None,
        )

    def writes_sent(self) -> list[tuple]:
        return self.sink.writes()  # type: ignore[attr-defined]


from tests.test_airtable_sync_phase6 import T_CLUSTERS, T_PROGRAMS  # noqa: E402
from tests.test_airtable_sync_two_way_hr import R  # noqa: E402
from tests.test_airtable_sync_two_way_scopes import C_AI, C_SPACE, P_OCEAN, P_SCI, ScopeFixture, _cluster  # noqa: E402
from tests.test_airtable_sync_two_way_new_scopes import HUB_ADDED, NewScopeFixture  # noqa: E402
from tests.test_airtable_sync_two_way_cluster_links import C_CLIMATE, LinkFixture  # noqa: E402
from tests.test_airtable_sync_two_way_assignments import CHANGED, P1, P2, REMOVED, ROLES, key, rowid  # noqa: E402
from tests.test_airtable_sync_two_way_assignment_rows import (  # noqa: E402
    ADDED,
    CONFIRM,
    GONE,
    MOVED,
    P3,
    MoveFixture,
    PutBackFixture,
    RowsFixture,
    cells,
)

import requests  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2  # noqa: E402
from app.services.airtable_sync import middleware_sink, sent_markers, two_way  # noqa: E402
from app.services.rbac_graph_service import create_scope_edge  # noqa: E402

HUB_CHANGED = "scope_name_hub_changed"
LINK_ADDED = "cluster_edge_hub_added"
FORBIDDEN_FIELDS = (403, {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": ["designation"]}})


def methods(calls: list[tuple]) -> list[str]:
    return [c[0] for c in calls]


# ─────────────────────────────────────────────────────────────────────────────
# The read side and the writer
# ─────────────────────────────────────────────────────────────────────────────


class SmokeTests(MiddlewareMode, ScopeFixture):
    def test_a_run_reads_through_the_middleware(self) -> None:
        run = self.sync()
        self.assertEqual(run.summary.get("source"), "middleware")
        self.assertTrue(self.sink.gets("clusters"))
        self.assertEqual(self.writes_sent(), [])

    def test_the_writer_is_the_apps_own_sink_config(self) -> None:
        writer = two_way.make_writer(self.settings)
        self.assertFalse(writer.sink.config.writes_on)  # AIRTABLE_MIDDLEWARE_WRITES is off
        self.env()
        self.switch_scopes()
        writer = two_way.make_writer(self.settings)
        self.assertTrue(writer.sink.config.writes_on)
        self.assertTrue(writer.is_live("programs"))
        self.assertFalse(writer.is_live("program_roles"))  # its own switch is off


# ─────────────────────────────────────────────────────────────────────────────
# Scope name
# ─────────────────────────────────────────────────────────────────────────────


class ScopeNameTests(MiddlewareMode, ScopeFixture):
    def hub_changed(self, name: str = "Space Sciences") -> AirtableSyncItemV2:
        self.synced()
        self.rename_hub(P_SCI, name)
        self.sync()
        self.sink.calls.clear()
        return self.item(HUB_CHANGED, P_SCI)

    def live(self) -> None:
        self.env()
        self.switch_scopes()

    def test_written_then_rule_1_then_the_next_run(self) -> None:
        item = self.hub_changed()
        self.live()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(self.writes_sent(), [("PATCH", "programs", P_SCI, {"name": "Space Sciences"})])
        self.assertEqual(self.air(T_PROGRAMS, P_SCI)["Name"], "Space Sciences")
        self.assertEqual(self.click_logs(item.id), [("airtable_written", "program", P_SCI)])
        # Rule 1: the base keeps Airtable's OLD name until a run reads the new one.
        self.assertEqual(self.rec("program", P_SCI).base["name"], "Space Science")
        self.sync()
        rec = self.rec("program", P_SCI)
        self.assertEqual(rec.base["name"], "Space Sciences")
        self.assertNotIn("name", rec.hub_sent or {})
        self.assertEqual(self.items(HUB_CHANGED), [])

    def test_stale_on_the_airtable_side_writes_nothing(self) -> None:
        item = self.hub_changed()
        self.live()
        self.air(T_PROGRAMS, P_SCI)["Name"] = "Space Science Lab"
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "airtable")
        self.assertEqual(self.writes_sent(), [])
        self.assert_nothing_committed(item.id, ("program", P_SCI))

    def test_stale_on_the_hub_side_calls_nothing(self) -> None:
        item = self.hub_changed()
        self.live()
        self.rename_hub(P_SCI, "Space Sciences 2")
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_the_last_read_is_compared_as_the_steps_compare_names(self) -> None:
        item = self.hub_changed()
        self.live()
        rec = self.rec("program", P_SCI)
        rec.latest_airtable = {**rec.latest_airtable, "name": "  Space Science "}
        self.db.commit()
        self.answer_ok(item.id)
        self.assertEqual(methods(self.writes_sent()), ["PATCH"])

    def test_the_item_must_show_the_last_runs_read(self) -> None:
        item = self.hub_changed()
        self.live()
        rec = self.rec("program", P_SCI)
        rec.latest_airtable = {**rec.latest_airtable, "name": "Something Else"}
        self.db.commit()
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "not_latest_read"))
        self.assertEqual(self.sink.calls, [])  # before any call
        # The next run raises it again from its own read: then it goes.
        self.sync()
        self.sink.calls.clear()
        self.answer_ok(self.item(HUB_CHANGED, P_SCI).id)
        self.assertEqual(methods(self.writes_sent()), ["PATCH"])


# ─────────────────────────────────────────────────────────────────────────────
# A cluster or a program made in the Hub
# ─────────────────────────────────────────────────────────────────────────────


class NewScopeTests(MiddlewareMode, NewScopeFixture):
    def live(self) -> None:
        self.env()
        self.switch_scopes()

    def raised(self, *, programs: bool = True) -> tuple[int, int]:
        cid, pid = self.ready(programs=programs)
        self.sync()
        self.sink.calls.clear()
        return cid, pid

    def put_under_space(self, program_id: int) -> None:
        create_scope_edge(self.db, self.scope(C_SPACE).id, program_id)
        self.db.commit()

    def test_a_new_cluster_is_created_and_linked_at_the_click(self) -> None:
        cid, _pid = self.raised()
        self.live()
        self.answer_ok(self.hub_item(cid).id)
        (post,) = self.creates()
        self.assertEqual(post[1:], ("clusters", [{"name": "Moon Base", "origin": "Hub"}]))
        linked = self.get_scope(cid).airtable_record_id
        self.assertIsNotNone(linked)
        self.assertIsNone(self.marker(cid))
        self.assertEqual(self.rec("cluster", linked).base["name"], "Moon Base")  # a create links agreed (C-2)
        self.sink.calls.clear()
        self.sync()
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.items(HUB_ADDED, rid=f"hub:{cid}"), [])

    def test_a_new_program_is_created_read_back_and_renamed_next(self) -> None:
        self.assertTrue(middleware_sink.PROGRAM_CREATE_ENABLED)  # on in the source (MW40)
        _cid, pid = self.raised(programs=False)
        self.put_under_space(pid)
        self.live()
        self.answer_ok(self.hub_item(pid).id)
        (post,) = self.creates()
        self.assertEqual(post[1:], ("programs", [{"name": "Lunar Lab", "origin": "Hub", "cluster_record_id": [C_SPACE]}]))
        rid = self.get_scope(pid).airtable_record_id
        self.assertTrue(self.rec("program", rid).base.get("hub_created"))
        # The next run reads it back (origin Hub: in the middleware's scope).
        self.sync()
        self.assertEqual(self.items("scope_deleted"), [])
        self.assertEqual(self.get_scope(pid).airtable_record_id, rid)
        # A later Hub rename is PATCHed onto that very row.
        self.rename_hub(rid, "Lunar Laboratory")
        self.sync()
        self.sink.calls.clear()
        self.answer_ok(self.item(HUB_CHANGED, rid).id)
        self.assertEqual(self.writes_sent(), [("PATCH", "programs", rid, {"name": "Lunar Laboratory"})])

    def test_a_new_program_with_no_cluster(self) -> None:
        _cid, pid = self.raised(programs=False)
        self.live()
        self.answer_ok(self.hub_item(pid).id)
        (post,) = self.creates()
        self.assertEqual(post[1:], ("programs", [{"name": "Lunar Lab", "origin": "Hub"}]))  # no cluster key at all
        rid = self.get_scope(pid).airtable_record_id
        self.assertIsNotNone(rid)
        self.sink.calls.clear()
        self.sync()
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.get_scope(pid).airtable_record_id, rid)  # still linked
        self.assertEqual(self.items(rid=rid), [])  # nothing to ask about it

    def test_creating_programs_switched_off_refuses_before_any_call(self) -> None:
        _cid, pid = self.raised(programs=False)
        self.live()
        with mock.patch.object(middleware_sink, "PROGRAM_CREATE_ENABLED", False):
            self.refused(self.hub_item(pid).id, middleware_sink.PROGRAM_CREATE_OFF)
            self.assertEqual(self.sink.calls, [])
            run = self.sync()
        self.assertEqual(self.step(run, "programs")["hub_programs_create_off"], 1)
        self.assertEqual(self.items(HUB_ADDED, rid=f"hub:{pid}"), [])
        self.assertNotIn("programs", [c[1] for c in self.creates()])

    def test_stale_on_the_hub_side(self) -> None:
        cid, _pid = self.raised()
        self.live()
        item = self.hub_item(cid)
        scope = self.get_scope(cid)
        scope.name = "Moon Base 2"
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_a_row_airtable_got_with_the_name_is_not_created_again(self) -> None:
        cid, _pid = self.raised()
        self.live()
        item = self.hub_item(cid)
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPImoon", "recCLUSTERMOON001", "Moon Base"))
        res = self.resolve_with(item.id, "accept_hub")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(self.creates(), [])


# ─────────────────────────────────────────────────────────────────────────────
# Cluster links
# ─────────────────────────────────────────────────────────────────────────────


class ClusterLinkTests(MiddlewareMode, LinkFixture):
    def added_link(self) -> AirtableSyncItemV2:
        self.ready()
        self.put_under(C_CLIMATE, P_OCEAN)
        self.sync()
        self.sink.calls.clear()
        self.env()
        self.switch_scopes()
        return self.link(LINK_ADDED, P_OCEAN, C_CLIMATE)

    def test_one_full_list_patch_then_rule_1_then_the_next_run(self) -> None:
        item = self.added_link()
        self.answer_ok(item.id)
        self.assertEqual(self.writes_sent(), [("PATCH", "programs", P_OCEAN, {"cluster_record_id": [C_SPACE, C_CLIMATE]})])
        self.assertEqual(self.base_clusters(P_OCEAN), [C_SPACE])  # Rule 1
        self.sync()
        self.assertEqual(sorted(self.base_clusters(P_OCEAN)), sorted([C_SPACE, C_CLIMATE]))
        self.assertIsNone(self.entry(P_OCEAN, C_CLIMATE))
        self.assertEqual(self.links(), [])

    def test_stale_on_the_airtable_side(self) -> None:
        item = self.added_link()
        self.set_cri(P_OCEAN, [])
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "airtable")
        self.assertEqual(self.writes_sent(), [])

    def test_stale_on_the_hub_side(self) -> None:
        item = self.added_link()
        self.drop_edge(C_CLIMATE, P_OCEAN)
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_the_item_must_show_the_last_runs_read(self) -> None:
        item = self.added_link()
        rec = self.rec("program", P_OCEAN)
        rec.latest_airtable = {**rec.latest_airtable, "cluster_record_ids": [C_SPACE, C_CLIMATE]}
        self.db.commit()
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "not_latest_read"))
        self.assertEqual(self.sink.calls, [])

    def test_the_last_read_is_compared_as_a_set(self) -> None:
        item = self.added_link()
        self.set_cri(P_OCEAN, [C_SPACE, C_AI])
        rec = self.rec("program", P_OCEAN)
        rec.latest_airtable = {**rec.latest_airtable, "cluster_record_ids": [C_AI, C_SPACE]}  # Airtable's order
        row = self.db.get(AirtableSyncItemV2, item.id)
        row.payload = {**row.payload, "cluster_record_ids": [C_SPACE, C_AI]}
        self.db.commit()
        self.answer_ok(item.id)
        self.assertEqual(methods(self.writes_sent()), ["PATCH"])

    def test_a_cluster_list_missing_on_the_record_fails_closed(self) -> None:
        item = self.added_link()
        rec = self.rec("program", P_OCEAN)
        rec.latest_airtable = {k: v for k, v in rec.latest_airtable.items() if k != "cluster_record_ids"}
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale")["reason"], "not_latest_read")
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# Designation changed
# ─────────────────────────────────────────────────────────────────────────────


class DesignationTests(MiddlewareMode, RowsFixture):
    def live_item(self, **kw) -> AirtableSyncItemV2:
        item = self.changed_item(**kw)
        self.env()
        self.switch()
        return item

    def test_one_patch_with_the_name_on_one_record_by_id_then_rule_1(self) -> None:
        item = self.live_item()
        row = self.row_id(1)
        base_before = dict(self.rec(1).base)
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(self.writes_sent(), [("PATCH", ROLES, row, {"designation": "Program Lead"})])
        self.assertEqual(self.air(1)["Designation"], "Program Lead")
        self.assertEqual(self.rec(1).base, base_before)  # Rule 1
        self.sync()
        self.assertEqual((self.rec(1).base["designation"], self.rec(1).base["role_id"]), ("Program Lead", self.lead_role))
        self.assertEqual(self.items(CHANGED), [])

    def test_stale_on_the_airtable_side(self) -> None:
        item = self.live_item()
        self.set_air(1, "Advisor")
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "airtable")
        self.assertEqual(self.writes_sent(), [])
        self.assert_nothing_committed(item.id)

    def test_stale_on_the_hub_side(self) -> None:
        item = self.live_item()
        self.set_hub_role(1, self.advisor_role)
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_a_405_is_operation_not_allowed_and_commits_nothing(self) -> None:
        item = self.live_item()
        self.sink.fail["PATCH"] = 405
        self.refused(item.id, middleware_sink.OPERATION_NOT_ALLOWED)
        self.assertEqual(self.air(1)["Designation"], "Member")
        self.assert_nothing_committed(item.id)

    def test_a_403_fields_not_allowed_is_field_not_writable_and_commits_nothing(self) -> None:
        item = self.live_item()
        self.sink.fail["PATCH"] = FORBIDDEN_FIELDS
        detail = self.refused(item.id, middleware_sink.FIELD_NOT_WRITABLE)
        self.assertEqual(detail.get("fields"), ["designation"])
        self.assertIn("'Designation'", detail["message"])  # the label, never the key
        self.assertEqual(self.air(1)["Designation"], "Member")
        self.assert_nothing_committed(item.id)

    def test_a_name_airtable_refuses_is_invalid_value_and_nothing_is_written(self) -> None:
        item = self.live_item()
        self.sink.fail["PATCH"] = 422
        self.refused(item.id, "invalid_value")
        self.assertEqual(self.air(1)["Designation"], "Member")
        self.assert_nothing_committed(item.id)

    def test_a_role_with_no_designation_is_refused_before_any_call(self) -> None:
        item = self.live_item(role_id=self.observer_role)
        self.refused(item.id, "invalid_choice")  # no Accept Hub: nothing is mapped to Observer
        self.assertEqual(self.sink.calls, [])

    def test_a_designation_another_role_maps_is_refused_before_any_call(self) -> None:
        item = self.live_item()
        self.refused(item.id, "invalid_data", data={"designation": "Advisor"})
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# Removed, added, put back
# ─────────────────────────────────────────────────────────────────────────────


class RemovedTests(MiddlewareMode, RowsFixture):
    def live_item(self) -> AirtableSyncItemV2:
        item = self.removed_item()
        self.env()
        self.switch()
        return item

    def test_the_delete_then_the_next_run_confirms(self) -> None:
        item = self.live_item()
        row = self.row_id(1)
        self.answer_ok(item.id, data={"confirm_delete": True})
        self.assertEqual(self.writes_sent(), [("DELETE", ROLES, row)])
        self.assertEqual(self.air_rows(1), [])
        run = self.sync()
        self.assertEqual(self.pr(run).get("airtable_writes_confirmed"), 1)
        self.assertEqual(self.items(REMOVED), [])

    def test_stale_on_the_airtable_side(self) -> None:
        item = self.live_item()
        self.set_air(1, "Advisor")
        self.assertEqual(self.refused(item.id, "item_stale", data={"confirm_delete": True})["side"], "airtable")
        self.assertEqual(self.writes_sent(), [])

    def test_stale_on_the_hub_side(self) -> None:
        item = self.live_item()
        self.give_by_hand(1, self.member_role, P1)
        self.assertEqual(self.refused(item.id, "item_stale", data={"confirm_delete": True})["side"], "hub")
        self.assertEqual(self.sink.calls, [])


    def test_the_item_must_show_the_last_runs_read(self) -> None:
        item = self.live_item()
        rec = self.rec(1)
        rec.latest_airtable = {**rec.latest_airtable, "designation": "Advisor"}
        self.db.commit()
        detail = self.refused(item.id, "item_stale", data={"confirm_delete": True})
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "not_latest_read"))
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_a_row_the_last_run_did_not_read_is_row_replaced(self) -> None:
        item = self.live_item()
        rec = self.rec(1)
        rec.latest_airtable = {**rec.latest_airtable, sent_markers.ROW_IDS: [rowid("recAPIzzz")]}
        self.db.commit()
        detail = self.refused(item.id, "item_stale", data={"confirm_delete": True})
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "row_replaced"))
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(len(self.air_rows(1)), 1)


class AddedTests(MiddlewareMode, RowsFixture):
    def live_item(self) -> tuple[AirtableSyncItemV2, int]:
        item, aid = self.added()
        self.env()
        self.switch()
        return item, aid

    def test_the_row_is_created_and_linked_by_the_returned_id(self) -> None:
        item, aid = self.live_item()
        out = self.answer_ok(item.id)
        (post,) = self.creates()
        self.assertEqual(post[1:], (ROLES, [cells(3, P2, "Program Lead")]))
        self.assertEqual(self.pair_rec(3, P2).managed_assignment_id, aid)
        self.assertEqual(out["outcome"]["airtable"]["row_id"], self.air_rows(3, P2)[0]["id"])
        self.assertIsNone(self.marker(aid))
        self.sink.calls.clear()
        self.sync()
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.items(ADDED), [])

    def test_stale_on_the_hub_side(self) -> None:
        item, aid = self.live_item()
        self.db.delete(self.assignment(aid))
        self.db.commit()
        self.assertEqual(self.refused(item.id, "item_stale")["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_a_row_airtable_got_meanwhile_is_not_created_again(self) -> None:
        item, _aid = self.live_item()
        self.add_row(9, R(3), P2, "Program Lead")
        res = self.resolve_with(item.id, "accept_hub")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(self.creates(), [])


class PutBackTests(MiddlewareMode, PutBackFixture):
    def test_put_back_creates_the_row_and_the_next_run_agrees(self) -> None:
        item = self.gone()
        self.env()
        self.switch()
        self.answer_ok(item.id)
        (post,) = self.creates()
        self.assertEqual(post[1:], (ROLES, [cells(1, P2, "Advisor")]))
        self.sink.calls.clear()
        self.sync()
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.items(GONE), [])

    def test_a_row_airtable_got_back_meanwhile_is_not_created_again(self) -> None:
        item = self.gone()
        self.env()
        self.switch()
        self.add_row(9, R(1), P2, "Advisor")
        res = self.resolve_with(item.id, "accept_hub")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(self.creates(), [])


# ─────────────────────────────────────────────────────────────────────────────
# Moved: create, then delete
# ─────────────────────────────────────────────────────────────────────────────


class MoveTests(MiddlewareMode, MoveFixture):
    def live_moved(self) -> tuple[AirtableSyncItemV2, int]:
        item, aid = self.moved()
        self.env()
        self.switch()
        return item, aid

    def test_create_first_then_delete_and_the_next_run(self) -> None:
        item, _aid = self.live_moved()
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual(self.writes_sent(), [("POST", ROLES, [cells(1, P3, "Member")]), ("DELETE", ROLES, self.old_row())])
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])
        self.sink.calls.clear()
        self.sync()
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.items(MOVED) + self.items(GONE), [])

    def test_a_failed_create_deletes_nothing_and_the_next_run(self) -> None:
        item, aid = self.live_moved()
        self.sink.fail["POST"] = 422
        self.refused(item.id, "invalid_value", CONFIRM)
        self.assertEqual(methods(self.writes_sent()), ["POST"])
        self.assertEqual(len(self.air_rows(1, P1)), 1)
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])  # nobody loses access
        self.sink.fail.clear()
        self.sink.calls.clear()
        self.sync()  # nothing is written by itself; the move is asked about again
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])
        self.assertEqual(len(self.items(MOVED)), 1)

    def test_a_failed_delete_rolls_back_and_the_next_run(self) -> None:
        item, aid = self.live_moved()
        self.sink.fail["DELETE"] = 401
        self.refused(item.id, "move_delete_failed", CONFIRM)
        del self.sink.fail["DELETE"]
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])  # nobody loses access
        self.assertIsNone(self.hub_rec(aid))  # §8.10: no marker
        self.sink.calls.clear()
        self.sync()  # both rows in Airtable: the new pair is taken ...
        self.sync()  # ... and the old one is asked about (as MoveByCreateTests)
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.rec(1, P3).managed_assignment_id, aid)
        self.assertEqual(self.roles_of(1, P3), [(self.member_role, "airtable_sync")])
        self.assertEqual(self.open_kinds(1, P1), [REMOVED])  # "Removed in the Hub": its Accept Hub finishes the move
        self.sink.calls.clear()
        self.answer_ok(self.item(REMOVED, key(1)).id, data={"confirm_delete": True})
        self.assertEqual(self.writes_sent(), [("DELETE", ROLES, self.old_row())])

    def test_stale_on_the_airtable_side(self) -> None:
        item, _aid = self.live_moved()
        self.set_air(1, "Advisor")
        self.assertEqual(self.refused(item.id, "item_stale", CONFIRM)["side"], "airtable")
        self.assertEqual(self.writes_sent(), [])

    def test_stale_on_the_hub_side(self) -> None:
        item, aid = self.live_moved()
        self.move_hub_row(1, P2)
        self.assertEqual(self.refused(item.id, "item_stale", CONFIRM)["side"], "hub")
        self.assertEqual(self.sink.calls, [])

    def test_the_item_must_show_the_last_runs_read(self) -> None:
        item, _aid = self.live_moved()
        rec = self.rec(1)
        rec.latest_airtable = {**rec.latest_airtable, "designation": "Advisor"}
        self.db.commit()
        detail = self.refused(item.id, "item_stale", CONFIRM)
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "not_latest_read"))
        self.assertEqual(self.sink.calls, [])

    def test_the_old_row_must_be_one_the_last_run_read(self) -> None:
        item, _aid = self.live_moved()
        rec = self.rec(1)
        rec.latest_airtable = {**rec.latest_airtable, sent_markers.ROW_IDS: [rowid("recAPIzzz")]}
        self.db.commit()
        detail = self.refused(item.id, "item_stale", CONFIRM)
        self.assertEqual(detail["reason"], "row_replaced")
        self.assertEqual(self.writes_sent(), [])


# ─────────────────────────────────────────────────────────────────────────────
# The switches: nothing but reads while either is off (and D23 after)
# ─────────────────────────────────────────────────────────────────────────────


class WritesOffTests(MiddlewareMode, RowsFixture):
    def since(self) -> None:
        from datetime import datetime, timedelta, timezone

        from app.services.airtable_sync.settings_service import get_settings_row

        self.db.expire_all()
        get_settings_row(self.db).two_way_since = datetime.now(timezone.utc) - timedelta(hours=1)
        self.db.commit()

    def test_a_click_with_the_environment_off_only_reads(self) -> None:
        item = self.changed_item()
        self.switch()  # the table's switch on, the environment's off
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "simulated")
        self.assertTrue(self.sink.calls)  # it did read
        self.assertEqual(set(methods(self.sink.calls)), {"GET"})

    def test_a_delete_click_with_the_environment_off_only_reads(self) -> None:
        item = self.removed_item()
        self.switch()
        out = self.answer_ok(item.id, data={"confirm_delete": True})
        self.assertEqual(out["outcome"]["airtable"]["write"], "simulated")
        self.assertEqual(set(methods(self.sink.calls)), {"GET"})
        self.assertEqual(len(self.air_rows(1)), 1)

    def test_an_added_click_with_the_environment_off_only_reads(self) -> None:
        item, aid = self.added()
        self.switch()
        self.answer_ok(item.id)
        self.assertEqual(set(methods(self.sink.calls)), {"GET"})
        self.assertEqual(self.marker(aid)["outcome"], sent_markers.SIMULATED)

    def test_a_click_with_the_table_off_only_reads(self) -> None:
        item = self.changed_item()
        self.env()  # the environment's on, the table's off
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "simulated")
        self.assertEqual(self.writes_sent(), [])

    def test_a_run_with_the_environment_off_only_reads(self) -> None:
        self.ready()
        self.since()
        aid = self.give_by_hand(3, self.lead_role, P2)
        self.switch()
        self.sink.calls.clear()
        run = self.sync()
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.pr(run).get("additions_simulated"), 1)
        self.assertEqual(self.marker(aid)["outcome"], sent_markers.SIMULATED)


class SimulatedMarkerTests(MiddlewareMode, RowsFixture):
    """Q1: a simulated marker never counts as sent once both switches are on."""

    def simulated(self) -> tuple[AirtableSyncItemV2, int]:
        item, aid = self.added()
        self.switch()  # the table on, the environment off: simulated
        self.answer_ok(item.id)
        self.assertEqual(self.marker(aid)["outcome"], sent_markers.SIMULATED)
        self.assertEqual(self.writes_sent(), [])
        return item, aid

    def test_environment_off_and_table_on_it_stays_pending(self) -> None:
        self.simulated()
        run = self.sync()
        self.assertEqual(self.pr(run).get("airtable_writes_pending"), 1)
        self.assertEqual(self.items(ADDED), [])
        self.assertEqual(self.writes_sent(), [])

    def test_environment_on_and_table_off_it_stays_pending(self) -> None:
        self.simulated()
        self.env()
        self.switch(False)
        run = self.sync()
        self.assertEqual(self.pr(run).get("airtable_writes_pending"), 1)
        self.assertEqual(self.items(ADDED), [])
        self.assertEqual(self.writes_sent(), [])

    def test_both_on_the_run_reopens_it_and_the_click_sends_one_post(self) -> None:
        _item, aid = self.simulated()
        self.env()
        run = self.sync()
        self.assertEqual(self.pr(run).get("simulated_writes_reopened"), 1)
        self.assertEqual(self.writes_sent(), [])  # never sent by the run itself
        self.sink.calls.clear()
        self.answer_ok(self.item(ADDED, key(3, P2)).id)
        self.assertEqual(methods(self.writes_sent()), ["POST"])  # exactly one request, a create
        self.assertIsNone(self.marker(aid))  # the simulated marker is gone: linked by the returned id
        self.assertEqual(self.pair_rec(3, P2).managed_assignment_id, aid)

    def test_both_on_a_click_that_is_not_linked_leaves_a_real_marker(self) -> None:
        _item, aid = self.simulated()
        self.env()
        self.sync()
        self.sink.calls.clear()
        self.sink.created_record_id = "recSOMEOTHERID001"  # the Record ID safety rule: not linkable
        self.answer_ok(self.item(ADDED, key(3, P2)).id)
        self.assertEqual(methods(self.writes_sent()), ["POST"])
        entry = self.marker(aid)
        self.assertEqual((entry["outcome"], entry["cause"]), (sent_markers.UNKNOWN, sent_markers.CAUSE_NOT_LINKED))

    def test_both_on_an_unknown_marker_still_refuses_the_click(self) -> None:
        item, aid = self.added()
        self.env()
        self.switch()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        self.assertEqual(self.marker(aid)["outcome"], sent_markers.UNKNOWN)
        self.sink.calls.clear()
        self.assertEqual(self.refused(item.id, "item_stale")["reason"], "already_sent")
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# Q6: the item must show the last run's read. Q7: the pair's row ids.
# ─────────────────────────────────────────────────────────────────────────────


class LatestReadTests(MiddlewareMode, RowsFixture):
    def live_item(self) -> AirtableSyncItemV2:
        item = self.changed_item()
        self.env()
        self.switch()
        return item

    def set_latest(self, value) -> None:
        rec = self.rec(1)
        rec.latest_airtable = value
        self.db.commit()

    def assert_not_latest(self, item: AirtableSyncItemV2) -> None:
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "not_latest_read"))
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_a_record_stored_before_row_ids_and_the_key_switch_is_fine(self) -> None:
        # The shape a run wrote before R19 (no row ids, no target) and
        # before the key switch: the Hub's logical names, the Designation by
        # name, spelled differently (normalised as the steps compare it).
        item = self.live_item()
        latest = dict(self.rec(1).latest_airtable)
        old = {k: latest[k] for k in ("employee_record_id", "program_record_id")}
        old["designation"] = "  member "
        self.set_latest(old)
        self.answer_ok(item.id)
        self.assertEqual(methods(self.writes_sent()), ["PATCH"])

    def test_a_different_designation_in_the_last_read(self) -> None:
        item = self.live_item()
        self.set_latest({**self.rec(1).latest_airtable, "designation": "Advisor"})
        self.assert_not_latest(item)

    def test_a_field_missing_on_the_record(self) -> None:
        item = self.live_item()
        self.set_latest({k: v for k, v in self.rec(1).latest_airtable.items() if k != "designation"})
        self.assert_not_latest(item)

    def test_a_field_missing_on_the_item(self) -> None:
        item = self.live_item()
        row = self.db.get(AirtableSyncItemV2, item.id)
        row.payload = {**row.payload, "airtable": {k: v for k, v in row.payload["airtable"].items() if k != "designation"}}
        self.db.commit()
        self.assert_not_latest(item)

    def test_shapes_that_cant_be_compared_fail_closed(self) -> None:
        item = self.live_item()
        good = dict(self.rec(1).latest_airtable)
        for bad in (None, ["not", "a", "dict"], "text", {**good, "employee_record_id": None}, {**good, "designation": 7}):
            with self.subTest(bad=bad):
                self.set_latest(bad)
                self.assert_not_latest(item)
        # An item whose own Airtable side is not a mapping does not even
        # offer Accept Hub (`two_way.assignment_op`): refused before the
        # backstop, still with no call and nothing committed.
        self.set_latest(good)
        row = self.db.get(AirtableSyncItemV2, item.id)
        row.payload = {**row.payload, "airtable": "Member"}
        self.db.commit()
        self.refused(item.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id)

    def test_the_next_run_raises_it_again(self) -> None:
        item = self.live_item()
        self.set_latest({**self.rec(1).latest_airtable, "designation": "Advisor"})
        self.assert_not_latest(item)
        self.sync()
        self.sink.calls.clear()
        self.answer_ok(self.item(CHANGED, key(1)).id)
        self.assertEqual(methods(self.writes_sent()), ["PATCH"])

    def test_a_row_the_last_run_did_not_read_is_row_replaced(self) -> None:
        item = self.live_item()
        self.set_latest({**self.rec(1).latest_airtable, sent_markers.ROW_IDS: [rowid("recAPIzzz")]})
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "row_replaced"))
        self.assertEqual(self.writes_sent(), [])
        self.assert_nothing_committed(item.id)

    def skipped_with(self, row_ids) -> None:
        item = self.live_item()
        latest = {k: v for k, v in self.rec(1).latest_airtable.items() if k != sent_markers.ROW_IDS}
        if row_ids is not None:
            latest[sent_markers.ROW_IDS] = row_ids
        self.set_latest(latest)
        self.answer_ok(item.id)
        self.assertEqual(methods(self.writes_sent()), ["PATCH"])

    def test_no_row_ids_skips_the_check(self) -> None:
        self.skipped_with(None)

    def test_an_empty_row_id_list_skips_the_check(self) -> None:
        self.skipped_with([])

    def test_row_ids_that_are_not_ids_skip_the_check(self) -> None:
        self.skipped_with([1, 2])


if __name__ == "__main__":
    unittest.main()
