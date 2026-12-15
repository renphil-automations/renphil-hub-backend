"""Airtable sync, 2-way phase 2W-5 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.3, §5.4, §5.6.3, §5.8, §5.19, §9 rows "New clusters and programs", "Copy
rows", "`hub:` records", "Scope type"; owner call of 2026-11-22: Keep in Hub
only is remembered by scope id + name): a cluster or program made in the Hub.

  - `scope_hub_added`: raised in 2-way only, by the Clusters step for Cluster
    scopes and the Programs step for Program scopes, after their matching,
    on `hub:<scope id>`; never for a plain Scope, the universal, public or a
    system scope, or a linked scope; not when a row of the table has the name;
    programs only counted while the sink does not create programs; holds
    nothing;
    Keep in Hub only remembered (a rename asks again); closed by a 1-way run;
    a preview logs `would_raise_…`; the run note counts it as a Hub change
  - Accept Hub: fresh Hub state, `name_in_use_in_airtable`, the absent-name
    check (`airtable_record_exists`), cluster → Name (+ Origin when set),
    program → Name + Origin, `invalid_option`, write or simulate; a create
    the middleware answers links the scope at the click by the Record ID it
    returns (a program's record is flagged as made by the Hub); nothing
    committed on any refusal, the mode gate
  - what waits: a simulated create leaves a marker on the `scope_hub` record
    (`hub_sent["row"]`, outcome "simulated", never a row id), counted as
    pending, not skipped silently, not asked again, never "deleted"; a
    create with no answer leaves an "unknown" marker a later run settles by
    the name that was sent (tests.test_airtable_sync_two_way_settle); Origin
    kept "Hub"; a row the Hub created is never taken for a C2 alias; a
    preview changes nothing
  - a spent Accept Hub (linked, then kept Hub-only after "Deleted from
    Airtable") asks again, and a run never calls Airtable
  - C2 untouched by a new cluster (it has no alias row)

Reuses 2W-4's fixture (real runner, steps and router, a fake reader; the
write side is the real sink over an in-memory middleware serving the SAME
tables the reader serves, so a created row is what the next run reads).
Airtable is never called.

Since the middleware (phase C-2): a create the middleware answers is linked
AT THE CLICK by the id it returns (no copy row id, no later adoption), Origin
is always sent, and creating a program is off behind the sink's constant
(the tests that need it patch it on).
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import T_CLUSTERS, T_PROGRAMS  # noqa: E402
from tests.test_airtable_sync_two_way_scopes import (  # noqa: E402
    C_AI,
    C_SPACE,
    P_ALIAS,
    P_OCEAN,
    ScopeFixture,
    _cluster,
    _program,
)

import re  # noqa: E402
from unittest import mock  # noqa: E402

import requests  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2, AirtableSyncRecordV2  # noqa: E402
from app.db_v2.models.scope import ORIGIN_HUB, ScopeV2  # noqa: E402
from app.services.airtable_sync import airtable_writer, middleware_sink, notifications, scopes_step, sent_markers, two_way  # noqa: E402

HUB_ADDED = "scope_hub_added"
NAME = airtable_writer.field_name("clusters", "name")  # the middleware's field names
ORIGIN = airtable_writer.ORIGIN_FIELD
ORIGIN_HUB_VALUE = airtable_writer.ORIGIN_HUB_VALUE
REMOVED_ORIGIN_SETTING = "C-2 removed: the Origin field and value settings (Origin is always sent, as the constant `Hub`)"
REMOVED_COPY_ROW = "C-2 removed: linking a created row on a later run by its copy row id (it is linked at the click, by the id the create returns)"


class NewScopeFixture(ScopeFixture):
    # ── setup helpers ────────────────────────────────────────────────────

    def programs_on(self, on: bool = True) -> None:
        """Creating programs is off in the source (the sink's constant): a
        test that needs it patches it, for this test only."""
        patcher = mock.patch.object(middleware_sink, "PROGRAM_CREATE_ENABLED", on)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_scope(self, name: str, type_: str | None, **kw) -> int:
        row = ScopeV2(
            key=re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_"),
            name=name,
            type=type_,
            origin=kw.pop("origin", ORIGIN_HUB),
            is_universal=kw.pop("universal", False),
            is_public=kw.pop("public", False),
            is_system=kw.pop("system", False),
            created_at=phase6._now(),
        )
        self.db.add(row)
        self.db.commit()
        return row.id

    def ready(self, *, programs: bool = True) -> tuple[int, int]:
        """Synced in 1-way, then 2-way with a Hub-made cluster and program
        (program creates patched on unless `programs=False`)."""
        self.synced()
        if programs:
            self.programs_on()
        return self.make_scope("Moon Base", "cluster"), self.make_scope("Lunar Lab", "program")

    def hub_item(self, scope_id: int) -> AirtableSyncItemV2:
        return self.item(HUB_ADDED, f"hub:{scope_id}")

    def hub_rec(self, scope_id: int) -> AirtableSyncRecordV2 | None:
        self.db.expire_all()
        return self.db.query(AirtableSyncRecordV2).filter_by(entity="scope_hub", airtable_record_id=f"hub:{scope_id}").one_or_none()

    def get_scope(self, scope_id: int) -> ScopeV2:
        self.db.expire_all()
        return self.db.get(ScopeV2, scope_id)

    def row(self, table: str, api: str) -> dict:
        return next(r for r in self.tables[table]["records"] if r["id"] == api)

    def creates(self) -> list[tuple]:
        """Every POST that reached the middleware."""
        return [c for c in self.sink.calls if c[0] == "POST"]

    def marker(self, scope_id: int) -> dict | None:
        rec = self.hub_rec(scope_id)
        return sent_markers.marker_of(rec.hub_sent) if rec is not None else None

    def scope_count(self, type_: str) -> int:
        self.db.expire_all()
        return self.db.query(ScopeV2).filter(ScopeV2.type == type_).count()

    def step(self, run, name: str) -> dict:
        return run.summary["steps"][name]


# ─────────────────────────────────────────────────────────────────────────────
# Raising
# ─────────────────────────────────────────────────────────────────────────────


class RaiseTests(NewScopeFixture):
    def test_one_way_raises_nothing(self) -> None:
        self.sync()
        self.programs_on()
        self.make_scope("Moon Base", "cluster")
        self.make_scope("Lunar Lab", "program")
        run = self.sync()
        self.assertEqual(self.items(HUB_ADDED), [])
        self.assertEqual(self.logs(run, f"would_raise_{HUB_ADDED}"), [])

    def test_two_way_raises_it_for_a_cluster_and_a_program(self) -> None:
        cid, pid = self.ready()
        run = self.sync()
        cluster, program = self.hub_item(cid), self.hub_item(pid)
        self.assertEqual((cluster.entity, cluster.hub_id, cluster.subject), ("cluster", cid, "Moon Base"))
        self.assertEqual((program.entity, program.hub_id, program.subject), ("program", pid, "Lunar Lab"))
        self.assertEqual(
            cluster.payload,
            {"scope_id": cid, "hub": "Moon Base", "type": "cluster", "airtable_table": "Cluster", "origin": "Hub",
             "choices": ["accept_hub", "keep_hub"]},
        )
        self.assertEqual(program.payload["origin"], "Hub")
        self.assertEqual(program.payload["airtable_table"], "Public incl. Finance Dashboard")
        self.assertEqual(self.listed_choices(cluster.id), ["accept_hub", "keep_hub"])
        self.assertEqual((self.step(run, "clusters")["hub_added"], self.step(run, "programs")["hub_added"]), (1, 1))
        # It holds nothing, and a run never calls the writer.
        self.assertEqual(self.step(run, "programs").get("held", 0), 0)
        self.assertEqual(self.sink.calls, [])

    def test_never_for_a_plain_scope_a_reserved_scope_or_a_linked_one(self) -> None:
        self.ready()
        self.make_scope("Studio", None)  # a plain Scope: Hub-only
        self.make_scope("Ops", "cluster", system=True)
        # Typed reserved scopes (the seeded "All Scopes" / "Hub" hold the one
        # universal / public slot each): given a type here to prove the
        # reserved test, not the type test, keeps them out.
        for key in ("all_scopes", "hub"):
            row = self.db.query(ScopeV2).filter_by(key=key).one()
            row.type = "program"
        self.db.commit()
        self.sync()
        subjects = sorted(i.subject for i in self.items(HUB_ADDED))
        self.assertEqual(subjects, ["Lunar Lab", "Moon Base"])  # never Space / Space Science (linked)

    def test_programs_wait_while_creating_programs_is_off_and_clusters_still_go(self) -> None:
        # (Rewritten for C-2: the Origin FIELD setting is gone; what keeps a
        # program out is the sink's constant.)
        self.assertFalse(middleware_sink.PROGRAM_CREATE_ENABLED)  # off in the source
        cid, pid = self.ready(programs=False)
        run = self.sync()
        self.assertEqual([i.hub_id for i in self.items(HUB_ADDED)], [cid])
        self.assertEqual(self.step(run, "programs")["hub_programs_create_off"], 1)
        self.assertNotIn("hub_added", self.step(run, "programs"))
        # On: the next run lists it.
        with mock.patch.object(middleware_sink, "PROGRAM_CREATE_ENABLED", True):
            self.sync()
            self.assertEqual(self.hub_item(pid).payload["origin"], "Hub")
        # Off again: its open item closes (not listed, only counted).
        self.sync()
        self.assertEqual([i.hub_id for i in self.items(HUB_ADDED)], [cid])

    def test_not_raised_while_a_row_of_either_table_has_its_name(self) -> None:
        self.ready()
        # A Hub cluster named like a programs row: that row's
        # scope_type_mismatch is about it, and Accept Hub could only be refused.
        self.tables[T_PROGRAMS]["records"].append(_program("recAPItwn", "recPROGTWIN00001", "Twin", C_SPACE))
        sid = self.make_scope("Twin", "cluster")
        self.sync()
        self.assertEqual(self.item("scope_type_mismatch", "recPROGTWIN00001").hub_id, sid)
        self.assertEqual(self.items(HUB_ADDED, rid=f"hub:{sid}"), [])

    def test_a_preview_logs_would_raise_and_raises_nothing(self) -> None:
        cid, _pid = self.ready()
        run = self.sync(preview=True)
        self.assertEqual(self.items(HUB_ADDED), [])
        rows = self.logs(run, f"would_raise_{HUB_ADDED}")
        self.assertEqual(sorted(r.airtable_record_id for r in rows), sorted([f"hub:{cid}", f"hub:{_pid}"]))

    def test_the_next_one_way_run_closes_it(self) -> None:
        cid, _pid = self.ready()
        self.sync()
        item_id = self.hub_item(cid).id
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(item_id), ["keep_hub"])  # Accept Hub only in 2-way
        self.sync()
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item_id).resolution, "auto_closed")
        self.assertEqual(self.items(HUB_ADDED), [])

    def test_keep_in_hub_only_is_remembered_and_a_rename_asks_again(self) -> None:
        cid, _pid = self.ready()
        self.sync()
        out = self.answer_ok(self.hub_item(cid).id, "keep_hub")
        self.assertEqual(out["outcome"], {"applied": True, "scope_id": cid})
        self.assertIsNone(self.hub_rec(cid))  # nothing sent, nothing recorded
        run = self.sync()
        self.assertEqual(self.items(HUB_ADDED, rid=f"hub:{cid}"), [])
        self.assertEqual(self.step(run, "clusters")["items_remembered"], 1)
        scope = self.get_scope(cid)
        scope.name = "Moon Base Two"
        self.db.commit()
        self.sync()
        self.assertEqual(self.hub_item(cid).payload["hub"], "Moon Base Two")
        self.assertEqual(self.sink.calls, [])

    def test_the_run_note_counts_them_as_hub_changes(self) -> None:
        self.ready()
        run = self.sync()
        self.db.expire_all()
        line = notifications.finished_line(self.db, run)
        self.assertTrue(line.endswith("0 conflicts, 0 warnings, 2 Hub changes"), line)


# ─────────────────────────────────────────────────────────────────────────────
# Accept Hub (the click)
# ─────────────────────────────────────────────────────────────────────────────


class ClickTests(NewScopeFixture):
    def raised(self, *, programs: bool = True) -> tuple[int, int]:
        cid, pid = self.ready(programs=programs)
        self.sync()
        self.sink.calls.clear()
        return cid, pid

    def assert_nothing_sent(self, item_id: int, scope_id: int) -> None:
        self.db.expire_all()
        item = self.db.get(AirtableSyncItemV2, item_id)
        self.assertEqual((item.status, item.resolution), ("open", None))
        self.assertIsNone(self.hub_rec(scope_id))
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item_id).count(), 0)
        self.assertEqual(self.creates(), [])

    def test_simulated_with_the_switch_off(self) -> None:
        cid, _pid = self.raised()
        item = self.hub_item(cid)
        out = self.answer_ok(item.id)
        self.assertEqual(
            out["outcome"]["airtable"],
            {"write": "simulated", "row_id": None, "created": True, "table": airtable_writer.LABELS["clusters"], "origin": "Hub"},
        )
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(len(self.sink.gets("clusters")), 1)  # the name is looked for even when simulated
        entry = self.marker(cid)
        self.assertEqual(
            (entry["outcome"], entry["value"], entry["type"], entry["table"], entry["scope_id"]),
            ("simulated", "Moon Base", "cluster", "clusters", cid),
        )
        self.assertEqual(entry["sent"], {NAME: "Moon Base", ORIGIN: ORIGIN_HUB_VALUE})
        self.assertNotIn("row_id", entry)
        self.assertNotIn("cause", entry)
        self.assertEqual(self.click_logs(item.id), [("airtable_write_simulated", "cluster", f"hub:{cid}")])
        self.assertIsNone(self.get_scope(cid).airtable_record_id)

    def test_a_cluster_is_created_with_name_and_origin_and_linked_by_the_returned_id(self) -> None:
        # (Rewritten for C-2: was "created with its name only", not linked.)
        cid, _pid = self.raised()
        self.switch_scopes()
        item = self.hub_item(cid)
        out = self.answer_ok(item.id)
        self.assertEqual(self.creates(), [("POST", "clusters", [{NAME: "Moon Base", ORIGIN: ORIGIN_HUB_VALUE}])])
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        row_id = out["outcome"]["airtable"]["row_id"]
        self.assertEqual(row_id, self.tables[T_CLUSTERS]["records"][-1]["id"])
        # Linked in the click's own commit, by the id the create returned:
        # no marker, no `hub:` record.
        self.assertIsNone(self.hub_rec(cid))
        scope = self.get_scope(cid)
        self.assertEqual((scope.airtable_record_id, scope.origin, scope.name), (row_id, ORIGIN_HUB, "Moon Base"))
        rec = self.rec("cluster", row_id)
        self.assertEqual((rec.hub_id, rec.base, rec.hub_sent), (cid, {"name": "Moon Base"}, None))
        self.assertEqual(rec.latest_airtable, {"record_id": row_id, "name": "Moon Base"})
        self.assertEqual(self.click_logs(item.id), [("airtable_written", "cluster", f"hub:{cid}")])
        self.db.expire_all()
        linked = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id, action="linked").one()
        self.assertEqual((linked.airtable_record_id, linked.hub_id, linked.new_value), (row_id, cid, row_id))
        self.assertEqual(item.resolution_data["linked"], True)

    @phase6.unittest.skip(REMOVED_ORIGIN_SETTING)
    def test_a_cluster_gets_origin_once_its_field_is_set(self) -> None:
        pass  # survives as test_a_cluster_is_created_with_name_and_origin_and_linked_by_the_returned_id

    def test_a_program_is_created_with_name_and_origin(self) -> None:
        _cid, pid = self.raised()
        self.switch_scopes()
        out = self.answer_ok(self.hub_item(pid).id)
        self.assertEqual(self.creates(), [("POST", "programs", [{NAME: "Lunar Lab", ORIGIN: ORIGIN_HUB_VALUE}])])
        self.assertEqual(out["outcome"]["airtable"]["origin"], "Hub")
        row_id = out["outcome"]["airtable"]["row_id"]
        self.assertIsNone(self.hub_rec(pid))
        self.assertEqual(self.get_scope(pid).airtable_record_id, row_id)
        rec = self.rec("program", row_id)
        # The durable sign that the Hub created this program row (never a C2 alias).
        self.assertEqual((rec.hub_id, rec.base), (pid, {"name": "Lunar Lab", scopes_step.HUB_CREATED: True}))
        self.assertEqual(rec.latest_airtable, {"record_id": row_id, "name": "Lunar Lab", "cluster_record_ids": []})

    @phase6.unittest.skip(REMOVED_ORIGIN_SETTING + "; the option check against the schema went with the direct writer")
    def test_an_origin_value_that_is_not_a_choice_is_invalid_option(self) -> None:
        pass  # gone

    def test_a_program_item_left_from_before_creating_programs_was_switched_off(self) -> None:
        # (Rewritten for C-2: was "... before the origin field was unset",
        # `writeback_not_configured`.)
        _cid, pid = self.raised()
        self.switch_scopes()
        item = self.hub_item(pid)
        with mock.patch.object(middleware_sink, "PROGRAM_CREATE_ENABLED", False):
            detail = self.refused(item.id, middleware_sink.PROGRAM_CREATE_OFF)
        self.assertEqual(detail["target"], "programs")
        self.assert_nothing_sent(item.id, pid)
        self.assertEqual(self.sink.calls, [])  # refused before any read

    def test_a_row_with_the_name_made_since_the_run_refuses_the_create(self) -> None:
        cid, _pid = self.raised()
        self.switch_scopes()
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPImoon", "recCLUSTERMOON001", " moon BASE "))
        item = self.hub_item(cid)
        detail = self.refused(item.id, "airtable_record_exists")
        self.assertEqual(detail["row_ids"], ["recCLUSTERMOON001"])  # the middleware's id of the row
        self.assert_nothing_sent(item.id, cid)

    def test_a_name_another_airtable_row_has_is_refused(self) -> None:
        cid, _pid = self.raised()
        # The run doesn't raise it for a name in either table, so this is the
        # guard for a name the last run's records hold (2W-4's check).
        rec = self.rec("program", P_OCEAN)
        rec.latest_airtable = {**rec.latest_airtable, "name": "moon base"}
        self.db.commit()
        item = self.hub_item(cid)
        detail = self.refused(item.id, "name_in_use_in_airtable")
        self.assertEqual((detail["table"], detail["airtable_record_id"]), ("program", P_OCEAN))
        self.assert_nothing_sent(item.id, cid)

    def test_a_hub_rename_since_the_run_is_stale(self) -> None:
        cid, _pid = self.raised()
        scope = self.get_scope(cid)
        scope.name = "Moon Base 2"
        self.db.commit()
        item = self.hub_item(cid)
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["now"]), ("hub", "Moon Base 2"))
        self.assert_nothing_sent(item.id, cid)

    def test_a_scope_linked_or_deleted_since_the_run_is_stale(self) -> None:
        cid, pid = self.raised()
        scope = self.get_scope(cid)
        scope.airtable_record_id = "recCLUSTERLINKED1"
        self.db.commit()
        self.assertEqual(self.refused(self.hub_item(cid).id, "item_stale")["side"], "hub")
        program_item = self.hub_item(pid)
        self.db.delete(self.get_scope(pid))
        self.db.commit()
        self.refused(program_item.id, "item_stale")
        self.assertEqual(self.creates(), [])

    def test_accept_hub_is_refused_in_one_way(self) -> None:
        cid, _pid = self.raised()
        self.set_mode("one_way")
        item = self.hub_item(cid)
        self.refused(item.id, "invalid_choice")
        self.assert_nothing_sent(item.id, cid)

    def test_a_failed_create_commits_nothing(self) -> None:
        cid, _pid = self.raised()
        self.switch_scopes()
        self.sink.fail["POST"] = 422
        item = self.hub_item(cid)
        detail = self.refused(item.id, "invalid_value")
        self.assertEqual(detail["status"], 422)
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertIsNone(self.hub_rec(cid))  # the middleware answered: no marker
        self.assertIsNone(self.get_scope(cid).airtable_record_id)

    def test_the_scope_is_linked_after_the_create(self) -> None:
        # (Rewritten for C-2: was "the hub record is written after the
        # create". The test database shares one connection, so "committed"
        # can't be told apart here; the order inside the click can.)
        cid, _pid = self.raised()
        self.switch_scopes()
        seen: list = []

        def before_the_write() -> None:
            db = self.Session()
            try:
                seen.append(
                    (db.get(ScopeV2, cid).airtable_record_id, db.query(AirtableSyncRecordV2).filter_by(entity="scope_hub").count())
                )
            finally:
                db.close()

        self.sink.on_write = before_the_write
        self.answer_ok(self.hub_item(cid).id)
        self.assertEqual(seen, [(None, 0)])
        self.assertIsNotNone(self.get_scope(cid).airtable_record_id)


# ─────────────────────────────────────────────────────────────────────────────
# The Record ID safety rule, and a create whose answer never came (C-2)
# ─────────────────────────────────────────────────────────────────────────────


class NotLinkedTests(NewScopeFixture):
    def raised(self) -> tuple[int, AirtableSyncItemV2]:
        cid, _pid = self.ready()
        self.sync()
        self.switch_scopes()
        self.sink.calls.clear()
        return cid, self.hub_item(cid)

    def assert_not_linked(self, cid: int, item: AirtableSyncItemV2, out: dict) -> None:
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(len(self.creates()), 1)
        self.assertIsNone(self.get_scope(cid).airtable_record_id)
        self.db.expire_all()
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter_by(entity="cluster", hub_id=cid).count(), 0)
        entry = self.marker(cid)
        self.assertEqual((entry["outcome"], entry["cause"], entry["value"]), ("unknown", sent_markers.CAUSE_NOT_LINKED, "Moon Base"))
        self.assertNotIn("row_id", entry)
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution_data["linked"], False)
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id, action="linked").count(), 0)

    def test_a_record_id_that_differs_from_the_row_id_is_not_linked(self) -> None:
        cid, item = self.raised()
        self.sink.created_record_id = "recSOMEOTHERID001"
        self.assert_not_linked(cid, item, self.answer_ok(item.id))

    def test_a_created_row_the_read_does_not_show_is_not_linked(self) -> None:
        cid, item = self.raised()
        self.sink.hide_created = True
        self.assert_not_linked(cid, item, self.answer_ok(item.id))

    def test_a_read_back_that_fails_is_not_linked(self) -> None:
        cid, item = self.raised()
        self.sink.fail_at[("GET", 1)] = 500  # GET 0: the name check; GET 1: the read back
        self.assert_not_linked(cid, item, self.answer_ok(item.id))

    def test_a_record_id_answered_as_text_or_as_a_list_links_alike(self) -> None:
        for as_lists in (True, False):
            with self.subTest(ids_as_lists=as_lists):
                self.sink.ids_as_lists = as_lists
                name = f"Moon Base {int(as_lists)}"
                self.set_mode("one_way")
                self.synced()
                sid = self.make_scope(name, "cluster")
                self.sync()
                self.switch_scopes()
                row_id = self.answer_ok(self.hub_item(sid).id)["outcome"]["airtable"]["row_id"]
                self.assertEqual(self.get_scope(sid).airtable_record_id, row_id)

    def test_a_not_linked_row_is_never_sent_again_and_the_next_run_links_it_by_name(self) -> None:
        cid, item = self.raised()
        other = "recSOMEOTHERID001"
        self.sink.created_record_id = other
        self.answer_ok(item.id)
        run = self.sync()
        self.assertEqual(len(self.creates()), 1)  # a run never sends it again
        self.assertEqual(self.get_scope(cid).airtable_record_id, other)  # by name, to the row's own Record ID
        self.assertIsNone(self.hub_rec(cid))
        self.assertEqual(len(self.logs(run, "hub_record_dropped", other)), 1)
        self.assertEqual(self.items(HUB_ADDED, rid=f"hub:{cid}"), [])


class OutcomeUnknownTests(NewScopeFixture):
    """The POST's answer never arrived: the row may exist. The click fails
    and is rolled back; the marker and its log row are written afterwards,
    in their own commit, and the scope is never sent again by itself."""

    def unknown(self, failure=None) -> tuple[int, AirtableSyncItemV2, dict]:
        cid, _pid = self.ready()
        self.sync()
        self.switch_scopes()
        self.sink.calls.clear()
        self.sink.fail["POST"] = failure if failure is not None else requests.Timeout("no answer")
        item = self.hub_item(cid)
        detail = self.refused(item.id, middleware_sink.OUTCOME_UNKNOWN)
        self.sink.fail.clear()
        return cid, item, detail

    def test_the_marker_is_written_after_the_rollback(self) -> None:
        cid, item, _detail = self.unknown()
        self.assertEqual(len(self.creates()), 1)  # a POST is never retried
        # The click itself left nothing: the item is open, nothing linked.
        self.db.expire_all()
        fresh = self.db.get(AirtableSyncItemV2, item.id)
        self.assertEqual((fresh.status, fresh.resolution), ("open", None))
        self.assertIsNone(self.get_scope(cid).airtable_record_id)
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter_by(entity="cluster", hub_id=cid).count(), 0)
        # ... but the marker and its log row are there.
        entry = self.marker(cid)
        self.assertEqual(
            (entry["outcome"], entry["cause"], entry["value"], entry["type"], entry["table"], entry["scope_id"], entry["item_id"]),
            ("unknown", "timeout", "Moon Base", "cluster", "clusters", cid, item.id),
        )
        self.assertEqual(entry["sent"], {NAME: "Moon Base", ORIGIN: ORIGIN_HUB_VALUE})
        self.assertNotIn("row_id", entry)
        self.assertEqual(self.click_logs(item.id), [(sent_markers.ACTION_OUTCOME_UNKNOWN, "cluster", f"hub:{cid}")])
        self.assertEqual(sent_markers.ACTION_OUTCOME_UNKNOWN, "airtable_write_outcome_unknown")

    def test_the_marker_holds_the_name_sent_not_the_hubs_name_now(self) -> None:
        cid, _item, _detail = self.unknown()
        scope = self.get_scope(cid)
        scope.name = "Moon Base Renamed"
        self.db.commit()
        self.assertEqual(self.marker(cid)["value"], "Moon Base")

    def test_a_second_click_never_sends_it_again(self) -> None:
        cid, item, _detail = self.unknown()
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("hub", "already_sent"))
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.marker(cid)["outcome"], "unknown")

    def test_a_run_never_sends_it_again(self) -> None:
        """(Rewritten by C-2's second half: the entry no longer stays
        `unknown` for ever. The first run after the send that does not see
        the row ends it, and the cluster is asked about again.)"""
        cid, _item, _detail = self.unknown()
        self.sink.hide_created = True
        for _ in range(2):
            self.sync()
        self.assertEqual(len(self.creates()), 1)
        self.assertIsNone(self.marker(cid))
        self.assertIsNone(self.get_scope(cid).airtable_record_id)
        self.hub_item(cid)  # open: an admin decides, a run never sends it

    def test_a_broken_connection_is_unknown_too(self) -> None:
        cid, _item, _detail = self.unknown(requests.ConnectionError("reset"))
        self.assertEqual((self.marker(cid)["outcome"], self.marker(cid)["cause"]), ("unknown", "connection"))

    def test_an_odd_status_is_unknown_too(self) -> None:
        cid, _item, detail = self.unknown(500)  # a POST is never retried: the row may exist
        self.assertEqual((detail["cause"], detail["status"]), ("status", 500))
        self.assertEqual((self.marker(cid)["outcome"], self.marker(cid)["cause"]), ("unknown", "status"))

    def test_an_answered_refusal_leaves_no_marker(self) -> None:
        cid, _pid = self.ready()
        self.sync()
        self.switch_scopes()
        self.sink.fail["POST"] = 403
        item = self.hub_item(cid)
        res = self.resolve_with(item.id, "accept_hub")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertNotEqual(res.json()["detail"]["code"], middleware_sink.OUTCOME_UNKNOWN)
        self.assertIsNone(self.hub_rec(cid))
        self.assertEqual(self.click_logs(item.id), [])

    def test_an_old_entry_without_an_outcome_is_ignored(self) -> None:
        # Data of the old design (a copy row id, a `simulated` flag): new
        # code does not read it, so the click goes ahead and replaces it.
        cid, _pid = self.ready()
        self.sync()
        self.switch_scopes()
        item = self.hub_item(cid)
        rec = two_way.hub_record(self.db, "scope_hub", cid, create=True)
        rec.hub_sent = {"row": {"value": "Moon Base", "type": "cluster", "simulated": False, "row_id": "recOLDCOPYROW0001"}}
        self.db.commit()
        self.assertIsNone(sent_markers.marker_of(rec.hub_sent))
        out = self.answer_ok(item.id)
        self.assertEqual(self.get_scope(cid).airtable_record_id, out["outcome"]["airtable"]["row_id"])
        self.assertIsNone(self.hub_rec(cid))


# ─────────────────────────────────────────────────────────────────────────────
# After the create: the runs that follow
# ─────────────────────────────────────────────────────────────────────────────


class LinkTests(NewScopeFixture):
    NEW_C = "recCLUSTERMOON001"
    NEW_P = "recPROGLUNARLAB01"

    def created(self) -> tuple[int, int, str, str]:
        """Both answered with Accept Hub, switch on: two new rows, each
        linked at the click by its id (which is its Record ID)."""
        cid, pid = self.ready()
        self.sync()
        self.switch_scopes()
        c_api = self.answer_ok(self.hub_item(cid).id)["outcome"]["airtable"]["row_id"]
        p_api = self.answer_ok(self.hub_item(pid).id)["outcome"]["airtable"]["row_id"]
        self.sink.calls.clear()
        return cid, pid, c_api, p_api

    @phase6.unittest.skip(REMOVED_COPY_ROW)
    def test_pending_while_record_id_is_empty_then_linked_once_filled(self) -> None:
        pass  # survives as test_linked_at_the_click_and_the_next_runs_are_quiet

    def test_linked_at_the_click_and_the_next_runs_are_quiet(self) -> None:
        cid, pid, c_api, p_api = self.created()
        clusters, programs = self.scope_count("cluster"), self.scope_count("program")
        for _ in range(2):
            run = self.sync()
            for step, sid, rid, type_ in (("clusters", cid, c_api, "cluster"), ("programs", pid, p_api, "program")):
                scope = self.get_scope(sid)
                self.assertEqual((scope.airtable_record_id, scope.type, scope.origin), (rid, type_, ORIGIN_HUB), step)
                self.assertIsNone(self.hub_rec(sid))
                self.assertNotIn("airtable_writes_pending", self.step(run, step))
                self.assertEqual(self.rec(type_, rid).hub_id, sid)
            self.assertEqual(self.logs(run, "skipped_no_record_id"), [])
            self.assertEqual(self.items(), [])  # not asked again, never "deleted"
            self.assertEqual((self.scope_count("cluster"), self.scope_count("program")), (clusters, programs))
        self.assertEqual(self.sink.writes(), [])  # runs never call the writer here

    @phase6.unittest.skip(REMOVED_COPY_ROW)
    def test_linked_by_copy_row_id_even_after_renames_on_both_sides(self) -> None:
        pass  # survives as test_renames_on_both_sides_after_the_create_make_no_duplicate

    def test_renames_on_both_sides_after_the_create_make_no_duplicate(self) -> None:
        cid, _pid, c_api, _p_api = self.created()
        clusters = self.scope_count("cluster")
        scope = self.get_scope(cid)
        scope.name = "Moon Base Hub"  # the Hub renamed it
        self.db.commit()
        self.row(T_CLUSTERS, c_api)["fields"]["Name"] = "Moon Base Air"  # and Airtable too
        self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, c_api)
        self.assertEqual(self.scope_count("cluster"), clusters)  # no duplicate
        self.assertEqual(self.items("scope_ambiguous_match"), [])
        # Linked with the name sent as its base: both sides changed since.
        item = self.item("scope_name_conflict", c_api)
        self.assertEqual((item.payload["airtable"], item.payload["hub"]), ("Moon Base Air", "Moon Base Hub"))

    @phase6.unittest.skip(REMOVED_COPY_ROW + "; a scope no longer waits for its row")
    def test_a_waiting_scope_is_never_taken_by_another_row_with_its_name(self) -> None:
        pass  # gone

    def test_a_program_row_the_hub_created_is_never_taken_for_a_c2_alias(self) -> None:
        _cid, pid, _c_api, p_api = self.created()
        # A cluster row named like the program appears meanwhile.
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPIlun", "recCLUSTERLUNAR01", "Lunar Lab"))
        run = self.sync()
        self.assertEqual(self.get_scope(pid).airtable_record_id, p_api)
        self.assertEqual(self.logs(run, "program_is_cluster", p_api), [])
        self.assertEqual(self.items("scope_deleted"), [])
        # Whatever the run mode, and on every later run (the sign is on its record).
        self.set_mode("one_way")
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.logs(run, "program_is_cluster", p_api), [])
        self.assertEqual(self.get_scope(pid).airtable_record_id, p_api)

    def hand_made_linked_by_name(self) -> tuple[int, str]:
        """A program scope made by hand in the Hub (Origin "Hub"), linked by
        name to a row someone made in Airtable. The Hub created no row."""
        rid = "recPROGHANDMADE01"
        sid = self.make_scope("Hand Made", "program")
        self.tables[T_PROGRAMS]["records"].append(_program("recAPIphm", rid, "Hand Made", C_SPACE))
        self.sync()
        scope = self.get_scope(sid)
        self.assertEqual((scope.airtable_record_id, scope.origin), (rid, ORIGIN_HUB))
        self.assertNotIn(scopes_step.HUB_CREATED, self.rec("program", rid).base)
        return sid, rid

    def assert_became_the_cluster_alias(self, sid: int, rid: str) -> None:
        # The row loses its cluster and is named like the cluster "Space":
        # it IS that cluster now (C2), as before the middleware.
        fields = self.air(T_PROGRAMS, rid)
        fields.pop("Cluster Record Id", None)
        fields["Name"] = "Space"
        run = self.sync()
        self.assertEqual(run.status, "succeeded")
        self.assertEqual([r.new_value for r in self.logs(run, "program_is_cluster", rid)], [C_SPACE])
        base = self.rec("program", rid).base
        self.assertEqual((base["is_cluster"], base["cluster_record_id"]), (True, C_SPACE))
        # The hand-made scope no longer has a row: asked about, as for any row gone.
        self.assertEqual(self.item("scope_deleted", rid).hub_id, sid)
        self.assertEqual(self.items("scope_name_taken"), [])
        self.assertEqual(self.items("cluster_edge_removed"), [])
        self.assertEqual(self.sink.calls, [])

    def test_one_way_a_hand_made_program_linked_by_name_is_a_c2_alias_like_any_row(self) -> None:
        # 1-way all along: Origin "Hub" alone never makes a row "Hub-created".
        self.assert_became_the_cluster_alias(*self.hand_made_linked_by_name())

    def test_two_way_a_hand_made_program_linked_by_name_is_a_c2_alias_too(self) -> None:
        sid, rid = self.hand_made_linked_by_name()
        self.set_mode("two_way")
        self.assert_became_the_cluster_alias(sid, rid)

    def test_a_simulated_create_stays_pending(self) -> None:
        cid, _pid = self.ready()
        self.sync()
        self.answer_ok(self.hub_item(cid).id)  # switch off: simulated
        for _ in range(2):
            run = self.sync()
            self.assertEqual(self.step(run, "clusters")["airtable_writes_pending"], 1)
            self.assertEqual(self.items(HUB_ADDED, rid=f"hub:{cid}"), [])
        self.assertIsNotNone(self.hub_rec(cid))
        self.assertIsNone(self.get_scope(cid).airtable_record_id)

    def test_a_simulated_create_is_done_once_a_hand_made_row_links_by_name(self) -> None:
        cid, _pid = self.ready()
        self.sync()
        self.answer_ok(self.hub_item(cid).id)  # simulated
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPIhand", self.NEW_C, "Moon Base"))
        run = self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, self.NEW_C)
        self.assertIsNone(self.hub_rec(cid))
        self.assertEqual(len(self.logs(run, "hub_record_dropped", self.NEW_C)), 1)

    @phase6.unittest.skip(REMOVED_COPY_ROW)
    def test_a_preview_changes_nothing(self) -> None:
        pass  # gone

    def test_a_spent_accept_hub_asks_again_after_a_keep_hub_only(self) -> None:
        cid, _pid, c_api, _p_api = self.created()
        first = self.items(HUB_ADDED, status="resolved", rid=f"hub:{cid}")[0]
        self.sync()
        # Airtable deletes the row; the admin keeps the cluster Hub-only.
        self.tables[T_CLUSTERS]["records"] = [r for r in self.tables[T_CLUSTERS]["records"] if r["id"] != c_api]
        self.sync()
        self.answer_ok(self.item("scope_deleted", c_api).id, "keep_hub_only")
        run = self.sync()
        again = self.hub_item(cid)  # asked again, not remembered
        self.assertNotEqual(again.id, first.id)
        self.assertEqual([r.old_value for r in self.logs(run, "accept_hub_spent", f"hub:{cid}")], [str(first.id)])
        self.assertEqual(self.creates(), [])  # never re-created by a run

    def test_a_new_cluster_leaves_the_c2_alias_alone(self) -> None:
        _cid, _pid, c_api, _p_api = self.created()
        before = self.program_scopes()
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["aliases"], 1)  # "AI for Science" only
        self.assertEqual([r.airtable_record_id for r in self.logs(run, "program_is_cluster")], [P_ALIAS])
        self.assertEqual(self.rec("program", P_ALIAS).base["cluster_record_id"], C_AI)
        self.assertEqual(self.program_scopes(), before)
        self.assertEqual(two_way.alias_records(self.db, c_api), [])
        self.assertEqual(self.scope(C_SPACE).type, "cluster")


# ─────────────────────────────────────────────────────────────────────────────
# What is offered (pure)
# ─────────────────────────────────────────────────────────────────────────────


class OfferTests(phase6.unittest.TestCase):
    def test_offered_for_clusters_and_programs_with_a_name(self) -> None:
        for entity in ("cluster", "program"):
            self.assertTrue(two_way.offers_accept_hub(AirtableSyncItemV2(kind=HUB_ADDED, entity=entity, payload={"hub": "X"})))
        self.assertFalse(two_way.offers_accept_hub(AirtableSyncItemV2(kind=HUB_ADDED, entity="user", payload={"hub": "X"})))
        self.assertFalse(two_way.offers_accept_hub(AirtableSyncItemV2(kind=HUB_ADDED, entity="cluster", payload={"hub": " "})))

    def test_it_is_a_hub_change_kind(self) -> None:
        self.assertIn(HUB_ADDED, notifications.HUB_CHANGE_KINDS)


if __name__ == "__main__":
    phase6.unittest.main()
