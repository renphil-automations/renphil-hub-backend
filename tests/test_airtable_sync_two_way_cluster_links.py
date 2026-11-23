"""Airtable sync, 2-way phase 2W-6 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.3, §5.4, §5.6.3, §5.6.4, §5.8 "The bridge", §5.19, §9 row "Cluster links";
D18, D27, D29; owner calls of 2026-11-23: Keep in Hub only remembers the pair,
Keep on `cluster_edge_removed` in 2-way is remembered): cluster links.

  - `cluster_edge_hub_added` (a hand-made cluster → program edge between two
    linked scopes that "Cluster Record Id" doesn't list) and
    `cluster_edge_hub_removed` (where `hub_differs` is logged): 2-way only,
    on the program, field = the cluster; hold nothing; Accept Hub first +
    Keep in Hub only; anything else counted, never listed; C2 alias rows
    never; closed by a 1-way run; a preview logs `would_raise_…`
  - Accept Hub on all three link kinds: ONE bridge update holding the FULL
    list (live + pending adds − pending removes ± this change), no
    duplicates, ids checked, "Program Cluster" never written, the last
    cluster written as the clear word; the stale checks (Hub, "Cluster
    Record Id", the bridge: empty, the last list, or the last clear word);
    already equal; nothing committed on a refusal; the mode gate
  - Rule 1 (the base unchanged at the click; `cluster_edge_removed`'s base
    as Keep's) and Rule 2 (pending, not re-asked; confirmed once "Cluster
    Record Id" shows it; superseded); a remembered Accept Hub never repeated
  - D29: a Hub-made program's create carries its linked clusters; once the
    program is linked they are pending, then confirmed, never re-asked

Reuses 2W-4/2W-5's fixture (real runner, steps and router, a fake reader;
the write side is a fake sink over the SAME tables the reader serves). The
test plays the colleague's automation (`automation`): it sets "Cluster
Record Id" from the bridge and clears the bridge. Airtable is never called.
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import T_CLUSTERS, T_PROGRAMS  # noqa: E402
from tests.test_airtable_sync_two_way_hr import http_error  # noqa: E402
from tests.test_airtable_sync_two_way_new_scopes import (  # noqa: E402
    NEW_SCHEMA,
    ORIGIN_FIELD,
    CreatingSink,
    NewScopeFixture,
)
from tests.test_airtable_sync_two_way_scopes import C_AI, C_SPACE, P_ALIAS, P_OCEAN, P_SCI, _cluster  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2  # noqa: E402
from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2  # noqa: E402
from app.services.airtable_sync import notifications, two_way  # noqa: E402
from app.services.airtable_sync.airtable_writer import FieldInfo  # noqa: E402
from app.services.airtable_sync.scopes_step import full_link_list  # noqa: E402
from app.services.rbac_graph_service import create_scope_edge  # noqa: E402

ADDED = "cluster_edge_hub_added"
REMOVED_HUB = "cluster_edge_hub_removed"
REMOVED_AT = "cluster_edge_removed"
BRIDGE = "Bridge Field to Cluster Record Id"
CRI = "Cluster Record Id"
C_CLIMATE = "recCLUSTERCLIMA01"
API = {P_SCI: "recAPIpsc", P_OCEAN: "recAPIpoc"}

LINK_SCHEMA = {
    T_CLUSTERS: NEW_SCHEMA[T_CLUSTERS],
    T_PROGRAMS: {**NEW_SCHEMA[T_PROGRAMS], BRIDGE: FieldInfo(BRIDGE, "singleLineText")},
}


class LinkSink(CreatingSink):
    def field_schema(self, table):
        self.calls.append(("schema", table.table_id))
        return dict(LINK_SCHEMA[table.table_id])


class LinkFixture(NewScopeFixture):
    def setUp(self) -> None:
        super().setUp()
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPIccl", C_CLIMATE, "Climate"))
        self.sink = LinkSink(self.tables)

    # ── the Hub's edges ──────────────────────────────────────────────────

    def sid(self, rid: str) -> int:
        return self.scope(rid).id

    def put_under(self, cluster: int | str, program: int | str) -> None:
        parent = cluster if isinstance(cluster, int) else self.sid(cluster)
        child = program if isinstance(program, int) else self.sid(program)
        create_scope_edge(self.db, parent, child)
        self.db.commit()

    def raw_edge(self, parent: int, child: int) -> None:
        """An edge the admin paths might refuse today (Hub scope, pre-rule)."""
        self.db.add(ScopeEdgeV2(parent_scope_id=parent, child_scope_id=child, source="manual", created_at=phase6._now()))
        self.db.commit()

    def drop_edge(self, cluster: str, program: str) -> None:
        self.db.query(ScopeEdgeV2).filter_by(parent_scope_id=self.sid(cluster), child_scope_id=self.sid(program)).delete()
        self.db.commit()

    def edges(self, program: str) -> dict[str, str]:
        self.db.expire_all()
        out = {}
        for pid, source in self.db.query(ScopeEdgeV2.parent_scope_id, ScopeEdgeV2.source).filter_by(child_scope_id=self.sid(program)):
            out[self.db.get(ScopeV2, pid).airtable_record_id] = source
        return out

    # ── Airtable ─────────────────────────────────────────────────────────

    def set_cri(self, program: str, ids: list[str] | None) -> None:
        f = self.air(T_PROGRAMS, program)
        if ids:
            f[CRI] = list(ids)
        else:
            f.pop(CRI, None)

    def bridge(self, program: str) -> str | None:
        return self.air(T_PROGRAMS, program).get(BRIDGE)

    def automation(self, program: str) -> None:
        """The colleague's automation (D27): replaces the link with the
        bridge's ids (a clear word unlinks all), then clears the bridge."""
        f = self.air(T_PROGRAMS, program)
        text = f.pop(BRIDGE, None)
        if text is None:
            return
        if text.strip().lower() in ("none", "null", "empty"):
            f.pop(CRI, None)
        else:
            f[CRI] = [t.strip() for t in text.split(",") if t.strip()]

    # ── items ────────────────────────────────────────────────────────────

    def link(self, kind: str, program: str, cluster: str) -> AirtableSyncItemV2:
        return self.item(kind, program, cluster)

    def links(self, kind: str | None = None) -> list[AirtableSyncItemV2]:
        kinds = (kind,) if kind else (ADDED, REMOVED_HUB, REMOVED_AT)
        return [i for k in kinds for i in self.items(k)]

    def entry(self, program: str, cluster: str) -> dict | None:
        return (self.rec("program", program).hub_sent or {}).get(f"cluster:{cluster}")

    def base_clusters(self, program: str) -> list[str]:
        return self.rec("program", program).base["clusters"]

    def bridge_updates(self) -> list[tuple]:
        return [c for c in self.updates() if c[0] == "update"]

    def ready(self) -> None:  # type: ignore[override]
        """Synced in 1-way (Space Science and Ocean Lab under Space), then 2-way."""
        self.synced()


# ─────────────────────────────────────────────────────────────────────────────
# Raising
# ─────────────────────────────────────────────────────────────────────────────


class RaiseTests(LinkFixture):
    def test_one_way_raises_none_of_the_new_kinds(self) -> None:
        self.sync()
        self.put_under(C_AI, P_OCEAN)
        self.drop_edge(C_SPACE, P_SCI)
        run = self.sync()
        self.assertEqual(self.links(), [])
        self.assertEqual([l.airtable_record_id for l in self.logs(run, "hub_differs") if l.field == "cluster"], [P_SCI])
        self.assertEqual(self.logs(run, f"would_raise_{ADDED}"), [])
        self.assertEqual(self.sink.calls, [])

    def test_a_hand_made_link_between_linked_scopes_is_raised_and_holds_nothing(self) -> None:
        self.ready()
        self.put_under(C_AI, P_OCEAN)
        run = self.sync()
        item = self.link(ADDED, P_OCEAN, C_AI)
        self.assertEqual((item.entity, item.hub_id, item.subject), ("program", self.sid(P_OCEAN), "Ocean Lab"))
        p = item.payload
        self.assertEqual((p["cluster_record_id"], p["cluster_scope_id"], p["cluster_name"]), (C_AI, self.sid(C_AI), "AI for Science"))
        self.assertEqual(p["cluster_record_ids"], [C_SPACE])
        self.assertEqual(p["would_send"], [C_SPACE, C_AI])
        self.assertEqual(p["cluster_names"], {C_SPACE: "Space", C_AI: "AI for Science"})
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assertEqual(self.step(run, "programs")["hub_edges_added"], 1)
        self.assertEqual(self.edges(P_OCEAN), {C_SPACE: "airtable_sync", C_AI: "manual"})
        self.assertEqual(self.base_clusters(P_OCEAN), [C_SPACE])  # nothing agreed
        self.assertEqual(self.sink.calls, [])

    def test_a_removed_synced_link_is_raised_and_hub_differs_stays(self) -> None:
        self.ready()
        self.drop_edge(C_SPACE, P_SCI)
        run = self.sync()
        item = self.link(REMOVED_HUB, P_SCI, C_SPACE)
        self.assertEqual(item.payload["would_send"], [])
        self.assertEqual(self.listed_choices(item.id), ["accept_hub", "keep_hub"])
        self.assertEqual([l.field for l in self.logs(run, "hub_differs", P_SCI)], ["cluster"])
        self.assertEqual(self.base_clusters(P_SCI), [C_SPACE])  # still agreed
        self.assertEqual(self.step(run, "programs")["hub_edges_removed"], 1)

    def test_anything_else_is_counted_never_listed(self) -> None:
        self.ready()
        ocean = self.sid(P_OCEAN)
        studio = self.make_scope("Studio", None)  # a plain Scope
        moon = self.make_scope("Moon Base", "cluster")  # not linked yet
        lunar = self.make_scope("Lunar Lab", "program")  # not linked yet
        hub = self.db.query(ScopeV2).filter_by(key="hub").one().id
        self.put_under(studio, ocean)
        self.put_under(moon, ocean)
        self.raw_edge(hub, ocean)
        self.raw_edge(self.sid(P_SCI), ocean)  # a pre-rule program → program edge (R11)
        self.put_under(C_AI, lunar)
        # A plain Scope with a Record ID set by hand that is no cluster's.
        odd = self.make_scope("Odd", None)
        row = self.db.get(ScopeV2, odd)
        row.airtable_record_id = "recNOTACLUSTER001"
        self.db.commit()
        self.put_under(odd, ocean)
        run = self.sync()
        self.assertEqual(self.links(), [])
        self.assertEqual(self.step(run, "programs")["cluster_edges_not_listed"], 6)

    def test_a_c2_alias_row_never_gets_them(self) -> None:
        self.ready()
        self.put_under(C_AI, P_OCEAN)
        self.drop_edge(C_SPACE, P_SCI)
        self.sync()
        self.assertEqual([i for i in self.links() if i.airtable_record_id == P_ALIAS], [])
        self.assertEqual(sorted(i.kind for i in self.links()), [ADDED, REMOVED_HUB])

    def test_a_preview_logs_would_raise_and_raises_nothing(self) -> None:
        self.ready()
        self.put_under(C_AI, P_OCEAN)
        run = self.sync(preview=True)
        self.assertEqual(self.links(), [])
        self.assertEqual([l.field for l in self.logs(run, f"would_raise_{ADDED}")], [C_AI])

    def test_the_next_one_way_run_closes_them(self) -> None:
        self.ready()
        self.put_under(C_AI, P_OCEAN)
        self.drop_edge(C_SPACE, P_SCI)
        self.sync()
        ids = [i.id for i in self.links()]
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(ids[0]), ["keep_hub"])  # Accept Hub only in 2-way
        self.sync()
        self.db.expire_all()
        self.assertEqual({self.db.get(AirtableSyncItemV2, i).resolution for i in ids}, {"auto_closed"})

    def test_keep_in_hub_only_is_remembered_and_a_new_edge_asks_again(self) -> None:
        self.ready()
        self.put_under(C_AI, P_OCEAN)
        self.sync()
        out = self.answer_ok(self.link(ADDED, P_OCEAN, C_AI).id, "keep_hub")
        self.assertTrue(out["outcome"]["applied"])
        self.assertIsNone(self.entry(P_OCEAN, C_AI))
        run = self.sync()
        self.assertEqual(self.links(), [])
        self.assertEqual(self.step(run, "programs")["items_remembered"], 1)
        # Another Airtable change to the program doesn't ask again (the pair).
        self.set_cri(P_OCEAN, [C_SPACE, C_CLIMATE])
        self.sync()
        self.assertEqual(self.links(ADDED), [])
        # The link removed and made again: asked again.
        self.drop_edge(C_AI, P_OCEAN)
        self.sync()
        self.put_under(C_AI, P_OCEAN)
        self.sync()
        self.assertEqual(len(self.links(ADDED)), 1)
        self.assertEqual(self.sink.calls, [])

    def test_keep_in_hub_only_on_a_removal_is_remembered(self) -> None:
        self.ready()
        self.drop_edge(C_SPACE, P_SCI)
        self.sync()
        self.answer_ok(self.link(REMOVED_HUB, P_SCI, C_SPACE).id, "keep_hub")
        run = self.sync()
        self.assertEqual(self.links(), [])
        self.assertEqual(self.step(run, "programs")["items_remembered"], 1)
        self.assertEqual(self.base_clusters(P_SCI), [C_SPACE])

    def test_the_run_note_counts_them_as_hub_changes(self) -> None:
        self.ready()
        self.put_under(C_AI, P_OCEAN)
        self.drop_edge(C_SPACE, P_SCI)
        run = self.sync()
        self.db.expire_all()
        line = notifications.finished_line(self.db, run)
        self.assertTrue(line.endswith("0 conflicts, 0 warnings, 2 Hub changes"), line)


# ─────────────────────────────────────────────────────────────────────────────
# Accept Hub (the click)
# ─────────────────────────────────────────────────────────────────────────────


class ClickTests(LinkFixture):
    def added(self, cluster: str = C_AI, program: str = P_OCEAN) -> AirtableSyncItemV2:
        self.ready()
        self.put_under(cluster, program)
        self.sync()
        self.sink.calls.clear()
        return self.link(ADDED, program, cluster)

    def assert_nothing_sent(self, item_id: int, program: str) -> None:
        self.db.expire_all()
        item = self.db.get(AirtableSyncItemV2, item_id)
        self.assertEqual((item.status, item.resolution), ("open", None))
        self.assertIsNone(self.rec("program", program).hub_sent)
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item_id).count(), 0)
        self.assertEqual(self.bridge_updates(), [])

    def test_simulated_with_the_switch_off(self) -> None:
        item = self.added()
        out = self.answer_ok(item.id)
        air = out["outcome"]["airtable"]
        self.assertEqual((air["write"], air["op"], air["sent"], air["cluster"]), ("simulated", "add", [C_SPACE, C_AI], C_AI))
        self.assertEqual(self.bridge_updates(), [])
        self.assertIn(("find", T_PROGRAMS, f"{{Record ID}} = '{P_OCEAN}'"), self.sink.calls)  # read even when simulated
        entry = self.entry(P_OCEAN, C_AI)
        self.assertEqual((entry["op"], entry["list"], entry["simulated"], entry["text"]), ("add", [C_SPACE, C_AI], True, f"{C_SPACE},{C_AI}"))
        self.assertEqual(self.click_logs(item.id), [("airtable_write_simulated", "program", P_OCEAN)])

    def test_written_then_the_automation_then_confirmed(self) -> None:
        item = self.added()
        self.switch_scopes()
        self.answer_ok(item.id)
        self.assertEqual(self.bridge_updates(), [("update", T_PROGRAMS, API[P_OCEAN], {BRIDGE: f"{C_SPACE},{C_AI}"})])
        # Rule 1: nothing agreed at the click.
        self.assertEqual(self.base_clusters(P_OCEAN), [C_SPACE])
        log = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id, action="airtable_written").one()
        self.assertIn(f'"list": ["{C_SPACE}", "{C_AI}"]', log.new_value)  # F19: the full list kept
        # Pending: counted, not asked again, while the automation lags.
        run = self.sync()
        self.assertEqual(self.links(), [])
        self.assertEqual(self.step(run, "programs")["airtable_writes_pending"], 1)
        self.automation(P_OCEAN)
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_confirmed", P_OCEAN)], ["cluster"])
        self.assertIsNone(self.entry(P_OCEAN, C_AI))
        self.assertIsNone(self.rec("program", P_OCEAN).hub_sent)  # the bridge text goes too
        self.assertEqual(self.base_clusters(P_OCEAN), sorted([C_SPACE, C_AI]))
        self.assertEqual(self.edges(P_OCEAN), {C_SPACE: "airtable_sync", C_AI: "manual"})
        self.assertEqual(self.links(), [])

    def test_program_cluster_is_never_written(self) -> None:
        item = self.added()
        self.switch_scopes()
        self.answer_ok(item.id)
        for call in self.bridge_updates():
            self.assertEqual(set(call[3]), {BRIDGE})
        self.assertNotIn(T_CLUSTERS, {c[1] for c in self.bridge_updates()})  # only the program side (F18)

    def test_the_full_list_with_pending_adds_and_removes_no_duplicates(self) -> None:
        self.ready()
        self.put_under(C_AI, P_SCI)
        self.put_under(C_CLIMATE, P_SCI)
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.link(ADDED, P_SCI, C_AI).id)
        self.answer_ok(self.link(ADDED, P_SCI, C_CLIMATE).id)  # the bridge holds the Hub's last list: allowed
        self.assertEqual(self.bridge(P_SCI), f"{C_SPACE},{C_AI},{C_CLIMATE}")
        self.drop_edge(C_SPACE, P_SCI)
        self.sync()
        self.answer_ok(self.link(REMOVED_HUB, P_SCI, C_SPACE).id)
        self.assertEqual(self.bridge(P_SCI), f"{C_AI},{C_CLIMATE}")
        self.assertEqual([c[3][BRIDGE] for c in self.bridge_updates()], [
            f"{C_SPACE},{C_AI}", f"{C_SPACE},{C_AI},{C_CLIMATE}", f"{C_AI},{C_CLIMATE}",
        ])
        self.automation(P_SCI)
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 3)
        self.assertEqual(self.base_clusters(P_SCI), sorted([C_AI, C_CLIMATE]))
        self.assertEqual(self.links(), [])

    def test_full_link_list(self) -> None:
        entries = {
            C_AI: {"op": "add", "at": "2"}, C_CLIMATE: {"op": "add", "at": "1"},
            C_SPACE: {"op": "remove", "at": "3"}, "recKEPTKEPTKEPT01": {"kept": True, "op": "add"},
        }
        self.assertEqual(full_link_list([C_SPACE, C_AI], entries), [C_AI, C_CLIMATE])
        self.assertEqual(full_link_list([C_SPACE], {}, add=C_SPACE), [C_SPACE])  # no duplicate
        self.assertEqual(full_link_list([C_SPACE, C_SPACE], {}, remove=C_SPACE), [])

    def test_ids_are_checked_before_any_write(self) -> None:
        item = self.added()
        self.switch_scopes()
        rec = self.rec("program", P_OCEAN)
        rec.hub_sent = {"cluster:recBAD": {"op": "add", "at": "1"}}
        self.db.commit()
        self.refused(item.id, "invalid_value")
        self.assertEqual(self.bridge_updates(), [])

    def test_stale_hub_edge(self) -> None:
        item = self.added()
        self.drop_edge(C_AI, P_OCEAN)
        detail = self.refused(item.id, "item_stale")
        self.assertEqual(detail["side"], "hub")
        self.assert_nothing_sent(item.id, P_OCEAN)

    def test_stale_cluster_record_id(self) -> None:
        item = self.added()
        self.set_cri(P_OCEAN, [C_SPACE, C_CLIMATE])
        detail = self.refused(item.id, "item_stale")
        self.assertEqual(detail["side"], "airtable")
        self.assert_nothing_sent(item.id, P_OCEAN)

    def test_stale_bridge(self) -> None:
        item = self.added()
        self.air(T_PROGRAMS, P_OCEAN)[BRIDGE] = C_CLIMATE  # someone else's write
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"]), ("airtable", "bridge_in_use"))
        self.assert_nothing_sent(item.id, P_OCEAN)

    def test_the_last_cluster_writes_the_clear_word_and_the_stale_check_accepts_it(self) -> None:
        self.ready()
        self.drop_edge(C_SPACE, P_OCEAN)
        self.sync()
        self.switch_scopes()
        out = self.answer_ok(self.link(REMOVED_HUB, P_OCEAN, C_SPACE).id)
        self.assertEqual(out["outcome"]["airtable"]["sent"], [])
        self.assertEqual(self.bridge(P_OCEAN), "none")  # never an empty cell (D27)
        # Before the automation: a new link; the bridge holds the Hub's last clear word.
        self.put_under(C_AI, P_OCEAN)
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_pending"], 1)
        item = self.link(ADDED, P_OCEAN, C_AI)
        self.assertEqual(item.payload["would_send"], [C_AI])
        self.answer_ok(item.id)
        self.assertEqual(self.bridge(P_OCEAN), C_AI)
        self.automation(P_OCEAN)
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 2)
        self.assertEqual(self.base_clusters(P_OCEAN), [C_AI])

    def test_a_removal_down_to_none_is_confirmed_by_an_empty_cluster_record_id(self) -> None:
        self.ready()
        self.drop_edge(C_SPACE, P_OCEAN)
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.link(REMOVED_HUB, P_OCEAN, C_SPACE).id)
        self.assertEqual(self.base_clusters(P_OCEAN), [C_SPACE])  # Rule 1
        self.automation(P_OCEAN)
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)
        self.assertEqual(self.base_clusters(P_OCEAN), [])
        self.assertIsNone(self.rec("program", P_OCEAN).hub_sent)

    def test_the_clear_word_setting(self) -> None:
        self.ready()
        self.drop_edge(C_SPACE, P_OCEAN)
        self.sync()
        self.switch_scopes()
        self.settings.AIRTABLE_SYNC_WRITE_BRIDGE_CLEAR_VALUE = "null"
        self.answer_ok(self.link(REMOVED_HUB, P_OCEAN, C_SPACE).id)
        self.assertEqual(self.bridge(P_OCEAN), "null")

    def test_already_equal_writes_nothing(self) -> None:
        item = self.added()
        self.set_cri(P_OCEAN, [C_SPACE, C_AI])
        row = self.db.get(AirtableSyncItemV2, item.id)
        row.payload = {**row.payload, "cluster_record_ids": [C_SPACE, C_AI]}
        self.db.commit()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "already_equal")
        self.assertEqual(self.bridge_updates(), [])
        self.assertIsNone(self.entry(P_OCEAN, C_AI))

    def test_a_writer_error_commits_nothing(self) -> None:
        item = self.added()
        self.switch_scopes()
        self.sink.fail["update"] = http_error(500)
        self.refused(item.id, "airtable_write_failed")
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertIsNone(self.rec("program", P_OCEAN).hub_sent)

    def test_mode_gate(self) -> None:
        item = self.added()
        self.set_mode("one_way")
        self.refused(item.id, "invalid_choice")
        self.assert_nothing_sent(item.id, P_OCEAN)

    def test_superseded_when_the_hub_changes_again(self) -> None:
        item = self.added()
        self.answer_ok(item.id)
        self.drop_edge(C_AI, P_OCEAN)
        run = self.sync()
        self.assertEqual(len(self.logs(run, "airtable_write_superseded", P_OCEAN)), 1)
        self.assertIsNone(self.entry(P_OCEAN, C_AI))
        self.assertEqual(self.links(), [])

    def test_a_remembered_accept_hub_is_never_repeated(self) -> None:
        self.ready()
        self.drop_edge(C_SPACE, P_SCI)
        self.sync()
        self.answer_ok(self.link(REMOVED_HUB, P_SCI, C_SPACE).id)
        self.put_under(C_SPACE, P_SCI)  # the Hub changed again: the entry goes
        self.sync()
        self.drop_edge(C_SPACE, P_SCI)  # and back: the same fingerprint
        self.sink.calls.clear()
        run = self.sync()
        self.assertEqual(len(self.logs(run, "accept_hub_spent", P_SCI)), 1)
        self.assertEqual(len(self.links(REMOVED_HUB)), 1)  # asked again, nothing sent by the run
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# cluster_edge_removed ("put it back") and Keep
# ─────────────────────────────────────────────────────────────────────────────


class DroppedByAirtableTests(LinkFixture):
    def dropped(self) -> AirtableSyncItemV2:
        self.ready()
        self.set_cri(P_SCI, None)
        self.sync()
        self.sink.calls.clear()
        return self.link(REMOVED_AT, P_SCI, C_SPACE)

    def test_accept_hub_is_offered_last_in_two_way_only(self) -> None:
        item = self.dropped()
        self.assertEqual(self.listed_choices(item.id), ["remove_edge", "keep", "accept_hub"])
        self.assertEqual(item.payload["would_send"], [C_SPACE])
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(item.id), ["remove_edge", "keep"])

    def test_put_it_back(self) -> None:
        item = self.dropped()
        self.switch_scopes()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["sent"], [C_SPACE])
        self.assertEqual(self.bridge(P_SCI), C_SPACE)
        # Rule 1: the Hub keeps its SYNC edge; the base as Keep leaves it.
        self.assertEqual(self.edges(P_SCI), {C_SPACE: "airtable_sync"})
        self.assertEqual(self.base_clusters(P_SCI), [])
        run = self.sync()
        self.assertEqual(self.links(), [])  # pending: not asked again
        self.assertEqual(self.step(run, "programs")["airtable_writes_pending"], 1)
        self.automation(P_SCI)
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)
        self.assertEqual(self.base_clusters(P_SCI), [C_SPACE])
        self.assertEqual(self.edges(P_SCI), {C_SPACE: "airtable_sync"})

    def test_keep_in_two_way_is_remembered(self) -> None:
        item = self.dropped()
        self.answer_ok(item.id, "keep")
        self.assertEqual(self.edges(P_SCI), {C_SPACE: "manual"})
        self.assertTrue(self.entry(P_SCI, C_SPACE)["kept"])
        run = self.sync()
        self.assertEqual(self.links(), [])  # no cluster_edge_hub_added for the same decision
        self.assertEqual(self.step(run, "programs")["links_kept"], 1)
        # Airtable lists it again: agreed, the kept entry goes.
        self.set_cri(P_SCI, [C_SPACE])
        self.sync()
        self.assertIsNone(self.entry(P_SCI, C_SPACE))
        self.assertEqual(self.sink.calls, [])

    def test_keep_in_one_way_records_nothing(self) -> None:
        item = self.dropped()
        self.set_mode("one_way")
        self.answer_ok(item.id, "keep")
        self.assertIsNone(self.rec("program", P_SCI).hub_sent)


# ─────────────────────────────────────────────────────────────────────────────
# A Hub-made program (2W-5 + D29)
# ─────────────────────────────────────────────────────────────────────────────


class HubMadeProgramTests(LinkFixture):
    def made(self) -> int:
        self.ready()
        self.origin_on()
        pid = self.make_scope("Lunar Lab", "program")
        return pid

    def adopt(self, pid: int) -> str:
        """The created row gets its Record ID (the test base fills it)."""
        api = self.hub_rec(pid).hub_sent["row"]["row_id"]
        self.fill_record_id(T_PROGRAMS, api, "recPROGLUNAR00001")
        return "recPROGLUNAR00001"

    def test_the_create_carries_its_linked_clusters_then_pending_then_confirmed(self) -> None:
        pid = self.made()
        self.put_under(C_AI, pid)
        moon = self.make_scope("Moon Base", "cluster")
        self.put_under(moon, pid)  # not linked: not carried, counted
        self.sync()
        self.switch_scopes()
        out = self.answer_ok(self.hub_item(pid).id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(self.creates(), [("create", T_PROGRAMS, {"Name": "Lunar Lab", ORIGIN_FIELD: "Hub", BRIDGE: C_AI})])
        self.assertEqual(self.hub_rec(pid).hub_sent["row"]["clusters"], [C_AI])
        rid = self.adopt(pid)
        run = self.sync()
        self.assertEqual(self.get_scope(pid).airtable_record_id, rid)
        self.assertEqual(self.links(), [])  # pending, never cluster_edge_hub_added
        self.assertEqual(self.entry(rid, C_AI)["op"], "add")
        self.assertGreaterEqual(self.step(run, "programs")["airtable_writes_pending"], 1)
        self.assertEqual(self.step(run, "programs")["cluster_edges_not_listed"], 1)  # Moon Base
        self.automation(rid)
        run = self.sync()
        self.assertIsNone(self.entry(rid, C_AI))
        self.assertEqual(self.base_clusters(rid), [C_AI])
        self.assertEqual(self.links(), [])

    def test_a_create_without_linked_clusters_writes_no_bridge(self) -> None:
        pid = self.made()
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.hub_item(pid).id)
        self.assertEqual(self.creates(), [("create", T_PROGRAMS, {"Name": "Lunar Lab", ORIGIN_FIELD: "Hub"})])

    def test_its_first_link_once_both_are_linked(self) -> None:
        pid = self.made()
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.hub_item(pid).id)
        rid = self.adopt(pid)
        self.sync()
        self.put_under(C_AI, pid)
        self.sync()
        item = self.link(ADDED, rid, C_AI)
        self.assertEqual(item.payload["would_send"], [C_AI])
        self.answer_ok(item.id)
        self.assertEqual(self.bridge(rid), C_AI)


# ─────────────────────────────────────────────────────────────────────────────
# What is offered
# ─────────────────────────────────────────────────────────────────────────────


class OfferTests(phase6.unittest.TestCase):
    def test_link_kinds_offer_accept_hub_on_programs_only(self) -> None:
        for kind in (ADDED, REMOVED_HUB, REMOVED_AT):
            item = AirtableSyncItemV2(kind=kind, entity="program", field=C_AI, payload={"program_scope_id": 3})
            self.assertTrue(two_way.offers_accept_hub(item), kind)
            self.assertFalse(two_way.offers_accept_hub(AirtableSyncItemV2(kind=kind, entity="cluster", field=C_AI, payload={"program_scope_id": 3})))
            self.assertFalse(two_way.offers_accept_hub(AirtableSyncItemV2(kind=kind, entity="program", field="", payload={"program_scope_id": 3})))

    def test_hub_change_kinds(self) -> None:
        self.assertIn(ADDED, notifications.HUB_CHANGE_KINDS)
        self.assertIn(REMOVED_HUB, notifications.HUB_CHANGE_KINDS)
        self.assertNotIn(REMOVED_AT, notifications.HUB_CHANGE_KINDS)


if __name__ == "__main__":
    phase6.unittest.main()
