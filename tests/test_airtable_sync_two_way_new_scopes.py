"""Airtable sync, 2-way phase 2W-5 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.3, §5.4, §5.6.3, §5.8, §5.19, §9 rows "New clusters and programs", "Copy
rows", "`hub:` records", "Scope type"; owner call of 2026-11-22: Keep in Hub
only is remembered by scope id + name): a cluster or program made in the Hub.

  - `scope_hub_added`: raised in 2-way only, by the Clusters step for Cluster
    scopes and the Programs step for Program scopes, after their matching,
    on `hub:<scope id>`; never for a plain Scope, the universal, public or a
    system scope, or a linked scope; not when a row of the table has the name;
    programs only counted while the Origin field is unset; holds nothing;
    Keep in Hub only remembered (a rename asks again); closed by a 1-way run;
    a preview logs `would_raise_…`; the run note counts it as a Hub change
  - Accept Hub: fresh Hub state, `name_in_use_in_airtable`, the absent-name
    check (`airtable_record_exists`), cluster → Name (+ Origin when set),
    program → Name + Origin, `invalid_option`, write or simulate, `hub_sent`
    on the `scope_hub` record with the copy row id, the scope NOT linked,
    nothing committed on any refusal, the mode gate
  - linking by copy row id: pending while "Record ID" is empty (counted, not
    skipped silently, not asked again, never "deleted"), linked once filled
    ahead of name matching (renamed either side: no duplicate), Origin kept
    "Hub", the `hub:` record deleted, `airtable_write_confirmed`; a waiting
    scope is never taken by another same-named row; a simulated entry stays
    pending; a preview changes nothing
  - a spent Accept Hub (linked, then kept Hub-only after "Deleted from
    Airtable") asks again, and a run never calls Airtable
  - C2 untouched by a new cluster (it has no alias row)

Reuses 2W-4's fixture (real runner, steps and router, a fake reader; the
write side is a fake sink over the SAME tables the reader serves, so a
created row is what the next run reads). Airtable is never called.
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import T_CLUSTERS, T_PROGRAMS  # noqa: E402
from tests.test_airtable_sync_two_way_hr import http_error  # noqa: E402
from tests.test_airtable_sync_two_way_scopes import (  # noqa: E402
    C_AI,
    C_SPACE,
    P_ALIAS,
    P_OCEAN,
    SCHEMA,
    ScopeFixture,
    ScopeSink,
    _cluster,
    _program,
)

import re  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2, AirtableSyncRecordV2  # noqa: E402
from app.db_v2.models.scope import ORIGIN_HUB, ScopeV2  # noqa: E402
from app.services.airtable_sync import notifications, two_way  # noqa: E402
from app.services.airtable_sync.airtable_writer import FieldInfo  # noqa: E402

HUB_ADDED = "scope_hub_added"
ORIGIN_FIELD = "Origin"
CLUSTER_ORIGIN_FIELD = "Cluster Origin"
ORIGIN_CHOICES = ("Airtable", "Hub")

NEW_SCHEMA = {
    T_CLUSTERS: {**SCHEMA[T_CLUSTERS], CLUSTER_ORIGIN_FIELD: FieldInfo(CLUSTER_ORIGIN_FIELD, "singleSelect", ORIGIN_CHOICES)},
    T_PROGRAMS: {**SCHEMA[T_PROGRAMS], ORIGIN_FIELD: FieldInfo(ORIGIN_FIELD, "singleSelect", ORIGIN_CHOICES)},
}
_NAME = re.compile(r"^LOWER\(TRIM\(\{(?P<field>[^}]+)\} & ''\)\) = '(?P<value>.*)'$")


class CreatingSink(ScopeSink):
    """ScopeSink plus the name formula (`Locator.name`) and `create`: a
    created row joins the table the reader serves, with Airtable's new row
    id and NO "Record ID" (filled later by the test, as Airtable would)."""

    def __init__(self, tables: dict):
        super().__init__(tables)
        self.created = 0

    def find(self, table, formula):
        m = _NAME.match(formula)
        if m is None:
            return super().find(table, formula)
        self.calls.append(("find", table.table_id, formula))
        if "find" in self.fail:
            raise self.fail["find"]
        return [
            {"id": r["id"], "fields": dict(r["fields"])}
            for r in self._rows(table)
            if str(r["fields"].get(m["field"]) or "").strip().lower() == m["value"]
        ]

    def create(self, table, fields):
        self.calls.append(("create", table.table_id, dict(fields)))
        if "create" in self.fail:
            raise self.fail["create"]
        self.created += 1
        row = {"id": f"recNEWROW{self.created:08d}", "fields": dict(fields)}
        self._rows(table).append(row)
        return {"id": row["id"], "fields": dict(fields)}

    def field_schema(self, table):
        self.calls.append(("schema", table.table_id))
        return dict(NEW_SCHEMA[table.table_id])


class NewScopeFixture(ScopeFixture):
    def setUp(self) -> None:
        super().setUp()
        self.sink = CreatingSink(self.tables)  # SINK_FACTORY reads self.sink

    # ── setup helpers ────────────────────────────────────────────────────

    def origin_on(self, field: str = ORIGIN_FIELD) -> None:
        self.settings.AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_FIELD = field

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

    def ready(self, *, origin: bool = True) -> tuple[int, int]:
        """Synced in 1-way, then 2-way with a Hub-made cluster and program."""
        self.synced()
        if origin:
            self.origin_on()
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

    def fill_record_id(self, table: str, api: str, rid: str) -> None:
        key = "Record Id" if table == T_CLUSTERS else "Record ID"
        self.row(table, api)["fields"][key] = rid

    def creates(self) -> list[tuple]:
        return [c for c in self.sink.calls if c[0] == "create"]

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
        self.origin_on()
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
            {"scope_id": cid, "hub": "Moon Base", "type": "cluster", "airtable_table": "Cluster", "origin": None,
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

    def test_programs_wait_for_their_origin_field_and_clusters_still_go(self) -> None:
        cid, pid = self.ready(origin=False)
        run = self.sync()
        self.assertEqual([i.hub_id for i in self.items(HUB_ADDED)], [cid])
        self.assertEqual(self.step(run, "programs")["hub_programs_origin_unset"], 1)
        self.assertNotIn("hub_added", self.step(run, "programs"))
        # Set: the next run lists it.
        self.origin_on()
        self.sync()
        self.assertEqual(self.hub_item(pid).payload["origin"], "Hub")
        # Unset again: its open item closes (not listed, only counted).
        self.settings.AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_FIELD = None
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
    def raised(self, *, origin: bool = True) -> tuple[int, int]:
        cid, pid = self.ready(origin=origin)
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
            {"write": "simulated", "row_id": None, "created": True, "table": "Cluster (RenPhil Hub copy)", "origin": None},
        )
        self.assertEqual(self.creates(), [])
        self.assertIn(("find", T_CLUSTERS, "LOWER(TRIM({Name} & '')) = 'moon base'"), self.sink.calls)  # read even when simulated
        entry = self.hub_rec(cid).hub_sent["row"]
        self.assertEqual((entry["value"], entry["type"], entry["simulated"], entry["row_id"]), ("Moon Base", "cluster", True, None))
        self.assertEqual(self.click_logs(item.id), [("airtable_write_simulated", "cluster", f"hub:{cid}")])
        self.assertIsNone(self.get_scope(cid).airtable_record_id)

    def test_a_cluster_is_created_with_its_name_only(self) -> None:
        cid, _pid = self.raised()
        self.switch_scopes()
        item = self.hub_item(cid)
        out = self.answer_ok(item.id)
        self.assertEqual(self.creates(), [("create", T_CLUSTERS, {"Name": "Moon Base"})])
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(out["outcome"]["airtable"]["row_id"], "recNEWROW00000001")
        rec = self.hub_rec(cid)
        self.assertEqual((rec.entity, rec.hub_id), ("scope_hub", cid))
        self.assertEqual(rec.hub_sent["row"]["row_id"], "recNEWROW00000001")
        self.assertFalse(rec.hub_sent["row"]["simulated"])
        self.assertEqual(self.click_logs(item.id), [("airtable_written", "cluster", f"hub:{cid}")])
        # Rule 1: not linked at the click; nothing else in the Hub changed.
        scope = self.get_scope(cid)
        self.assertEqual((scope.airtable_record_id, scope.origin, scope.name), (None, ORIGIN_HUB, "Moon Base"))

    def test_a_cluster_gets_origin_once_its_field_is_set(self) -> None:
        cid, _pid = self.raised()
        self.switch_scopes()
        self.settings.AIRTABLE_SYNC_WRITE_CLUSTERS_ORIGIN_FIELD = CLUSTER_ORIGIN_FIELD
        self.answer_ok(self.hub_item(cid).id)
        self.assertEqual(self.creates(), [("create", T_CLUSTERS, {"Name": "Moon Base", CLUSTER_ORIGIN_FIELD: "Hub"})])

    def test_a_program_is_created_with_name_and_origin(self) -> None:
        _cid, pid = self.raised()
        self.switch_scopes()
        out = self.answer_ok(self.hub_item(pid).id)
        self.assertEqual(self.creates(), [("create", T_PROGRAMS, {"Name": "Lunar Lab", ORIGIN_FIELD: "Hub"})])
        self.assertEqual(out["outcome"]["airtable"]["origin"], "Hub")
        self.assertEqual(self.hub_rec(pid).hub_sent["row"]["type"], "program")

    def test_an_origin_value_that_is_not_a_choice_is_invalid_option(self) -> None:
        _cid, pid = self.raised()
        self.switch_scopes()
        self.settings.AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_HUB_VALUE = "Made in Hub"
        item = self.hub_item(pid)
        detail = self.refused(item.id, "invalid_option")
        self.assertEqual(detail["value"], "Made in Hub")
        self.assert_nothing_sent(item.id, pid)

    def test_a_program_item_left_from_before_the_origin_field_was_unset(self) -> None:
        _cid, pid = self.raised()
        self.settings.AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_FIELD = None
        item = self.hub_item(pid)
        detail = self.refused(item.id, "writeback_not_configured")
        self.assertIn("AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_FIELD", detail["missing"])
        self.assert_nothing_sent(item.id, pid)
        self.assertEqual(self.sink.calls, [])

    def test_a_row_with_the_name_made_since_the_run_refuses_the_create(self) -> None:
        cid, _pid = self.raised()
        self.switch_scopes()
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPImoon", "recCLUSTERMOON001", " moon BASE "))
        item = self.hub_item(cid)
        detail = self.refused(item.id, "airtable_record_exists")
        self.assertEqual(detail["row_ids"], ["recAPImoon"])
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
        self.sink.fail["create"] = http_error(422, "INVALID_VALUE_FOR_COLUMN")
        item = self.hub_item(cid)
        detail = self.refused(item.id, "airtable_write_failed")
        self.assertEqual(detail["status"], 422)
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertIsNone(self.hub_rec(cid))

    def test_the_hub_record_is_written_after_the_create(self) -> None:
        # (The test database shares one connection, so "committed" can't be
        # told apart here; the order inside the click can.)
        cid, _pid = self.raised()
        self.switch_scopes()
        seen: list = []
        original = self.sink.create

        def create(table, fields):
            db = self.Session()
            try:
                seen.append(db.query(AirtableSyncRecordV2).filter_by(entity="scope_hub").count())
            finally:
                db.close()
            return original(table, fields)

        self.sink.create = create
        self.answer_ok(self.hub_item(cid).id)
        self.assertEqual(seen, [0])
        self.assertIsNotNone(self.hub_rec(cid))


# ─────────────────────────────────────────────────────────────────────────────
# Linking by copy row id (§5.19)
# ─────────────────────────────────────────────────────────────────────────────


class LinkTests(NewScopeFixture):
    NEW_C = "recCLUSTERMOON001"
    NEW_P = "recPROGLUNARLAB01"

    def created(self) -> tuple[int, int, str, str]:
        """Both answered with Accept Hub, switch on: two new rows, no Record ID."""
        cid, pid = self.ready()
        self.sync()
        self.switch_scopes()
        c_api = self.answer_ok(self.hub_item(cid).id)["outcome"]["airtable"]["row_id"]
        p_api = self.answer_ok(self.hub_item(pid).id)["outcome"]["airtable"]["row_id"]
        self.sink.calls.clear()
        return cid, pid, c_api, p_api

    def test_pending_while_record_id_is_empty_then_linked_once_filled(self) -> None:
        cid, pid, c_api, p_api = self.created()
        clusters, programs = self.scope_count("cluster"), self.scope_count("program")

        run = self.sync()
        for step, sid, api in (("clusters", cid, c_api), ("programs", pid, p_api)):
            self.assertEqual(self.step(run, step)["airtable_writes_pending"], 1, step)
            self.assertNotIn("skipped", self.step(run, step))  # not a silent skipped_no_record_id
            pending = self.logs(run, "airtable_write_pending", f"hub:{sid}")
            self.assertEqual([r.new_value for r in pending], [api])
            self.assertIsNone(self.get_scope(sid).airtable_record_id)
            self.assertIsNotNone(self.hub_rec(sid))
        self.assertEqual(self.logs(run, "skipped_no_record_id"), [])
        self.assertEqual(self.items(), [])  # not asked again, never "deleted"
        self.assertEqual((self.scope_count("cluster"), self.scope_count("program")), (clusters, programs))

        self.fill_record_id(T_CLUSTERS, c_api, self.NEW_C)
        self.fill_record_id(T_PROGRAMS, p_api, self.NEW_P)
        run = self.sync()
        for step, sid, rid, api, type_ in (("clusters", cid, self.NEW_C, c_api, "cluster"), ("programs", pid, self.NEW_P, p_api, "program")):
            scope = self.get_scope(sid)
            self.assertEqual((scope.airtable_record_id, scope.type, scope.origin), (rid, type_, ORIGIN_HUB), step)
            self.assertIsNone(self.hub_rec(sid))
            confirmed = self.logs(run, "airtable_write_confirmed", rid)
            self.assertEqual([(r.field, r.old_value, r.hub_id) for r in confirmed], [("row", api, sid)])
            self.assertEqual(self.step(run, step)["airtable_writes_confirmed"], 1)
            self.assertEqual(self.rec(type_, rid).base, {"name": scope.name} if type_ == "cluster" else {"name": scope.name, "clusters": []})
        self.assertEqual(self.items(), [])
        self.assertEqual((self.scope_count("cluster"), self.scope_count("program")), (clusters, programs))
        self.assertEqual(self.creates(), [])  # runs never call the writer
        # And it stays linked: the next run is quiet.
        run = self.sync()
        self.assertEqual(self.items(), [])
        self.assertNotIn("airtable_writes_pending", self.step(run, "clusters"))

    def test_linked_by_copy_row_id_even_after_renames_on_both_sides(self) -> None:
        cid, _pid, c_api, _p_api = self.created()
        clusters = self.scope_count("cluster")
        scope = self.get_scope(cid)
        scope.name = "Moon Base Hub"  # the Hub renamed it
        self.db.commit()
        self.fill_record_id(T_CLUSTERS, c_api, self.NEW_C)
        self.row(T_CLUSTERS, c_api)["fields"]["Name"] = "Moon Base Air"  # and Airtable too
        self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, self.NEW_C)
        self.assertEqual(self.scope_count("cluster"), clusters)  # no duplicate
        self.assertEqual(self.items("scope_ambiguous_match"), [])
        # A first link by Record ID with another name: a Hub change, as usual.
        item = self.item("scope_name_hub_changed", self.NEW_C)
        self.assertEqual((item.payload["airtable"], item.payload["hub"]), ("Moon Base Air", "Moon Base Hub"))

    def test_a_waiting_scope_is_never_taken_by_another_row_with_its_name(self) -> None:
        cid, _pid, c_api, _p_api = self.created()
        other = "recCLUSTEROTHER01"
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPIoth", other, "Moon Base"))
        self.sync()
        self.assertIsNone(self.get_scope(cid).airtable_record_id)
        self.assertEqual(self.item("scope_name_taken", other).payload["taken_by"]["scope_id"], cid)
        self.fill_record_id(T_CLUSTERS, c_api, self.NEW_C)
        self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, self.NEW_C)

    def test_a_program_row_the_hub_created_is_never_taken_for_a_c2_alias(self) -> None:
        _cid, pid, _c_api, p_api = self.created()
        # A cluster row named like the program appears meanwhile.
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPIlun", "recCLUSTERLUNAR01", "Lunar Lab"))
        self.fill_record_id(T_PROGRAMS, p_api, self.NEW_P)
        run = self.sync()
        self.assertEqual(self.get_scope(pid).airtable_record_id, self.NEW_P)
        self.assertEqual(self.logs(run, "program_is_cluster", self.NEW_P), [])
        self.assertEqual(self.items("scope_deleted"), [])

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

    def test_a_preview_changes_nothing(self) -> None:
        cid, _pid, c_api, _p_api = self.created()
        self.fill_record_id(T_CLUSTERS, c_api, self.NEW_C)
        run = self.sync(preview=True)
        self.assertEqual(len(self.logs(run, "airtable_write_confirmed", self.NEW_C)), 1)
        self.assertIsNone(self.get_scope(cid).airtable_record_id)
        self.assertIsNotNone(self.hub_rec(cid))
        self.sync()
        self.assertEqual(self.get_scope(cid).airtable_record_id, self.NEW_C)

    def test_a_spent_accept_hub_asks_again_after_a_keep_hub_only(self) -> None:
        cid, _pid, c_api, _p_api = self.created()
        first = self.items(HUB_ADDED, status="resolved", rid=f"hub:{cid}")[0]
        self.fill_record_id(T_CLUSTERS, c_api, self.NEW_C)
        self.sync()
        # Airtable deletes the row; the admin keeps the cluster Hub-only.
        self.tables[T_CLUSTERS]["records"] = [r for r in self.tables[T_CLUSTERS]["records"] if r["id"] != c_api]
        self.sync()
        self.answer_ok(self.item("scope_deleted", self.NEW_C).id, "keep_hub_only")
        run = self.sync()
        again = self.hub_item(cid)  # asked again, not remembered
        self.assertNotEqual(again.id, first.id)
        self.assertEqual([r.old_value for r in self.logs(run, "accept_hub_spent", f"hub:{cid}")], [str(first.id)])
        self.assertEqual(self.creates(), [])  # never re-created by a run

    def test_a_new_cluster_leaves_the_c2_alias_alone(self) -> None:
        cid, _pid, c_api, _p_api = self.created()
        self.fill_record_id(T_CLUSTERS, c_api, self.NEW_C)
        before = self.program_scopes()
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["aliases"], 1)  # "AI for Science" only
        self.assertEqual([r.airtable_record_id for r in self.logs(run, "program_is_cluster")], [P_ALIAS])
        self.assertEqual(self.rec("program", P_ALIAS).base["cluster_record_id"], C_AI)
        self.assertEqual(self.program_scopes(), before)
        self.assertEqual(two_way.alias_records(self.db, self.NEW_C), [])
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
