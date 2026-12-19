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
the write side is the real sink over an in-memory middleware serving the
SAME tables the reader serves). Airtable is never called.

Since the middleware (phase C-2): there is no bridge field, no clear word and
no automation. A link is ONE update of the program's "Cluster Record ID" with
the full list (an empty list empties it), so the next run reads it.
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import T_CLUSTERS, T_PROGRAMS  # noqa: E402
from tests.test_airtable_sync_two_way_new_scopes import NAME, ORIGIN, ORIGIN_HUB_VALUE, NewScopeFixture  # noqa: E402
from tests.test_airtable_sync_two_way_scopes import C_AI, C_SPACE, P_ALIAS, P_OCEAN, P_SCI, _cluster  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2  # noqa: E402
from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2  # noqa: E402
import requests  # noqa: E402

from app.services.airtable_sync import airtable_writer, middleware_sink, notifications, two_way  # noqa: E402
from app.services.airtable_sync.scopes_step import contradicted_links, full_link_list  # noqa: E402
from app.services.rbac_graph_service import create_scope_edge  # noqa: E402

ADDED = "cluster_edge_hub_added"
REMOVED_HUB = "cluster_edge_hub_removed"
REMOVED_AT = "cluster_edge_removed"
CRI = "Cluster Record Id"  # the fixture tables' (direct) name
CLUSTER_IDS = airtable_writer.field_name("programs", "cluster_record_ids")  # the middleware's
C_CLIMATE = "recCLUSTERCLIMA01"


class LinkFixture(NewScopeFixture):
    def setUp(self) -> None:
        super().setUp()
        self.tables[T_CLUSTERS]["records"].append(_cluster("recAPIccl", C_CLIMATE, "Climate"))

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

    def cri(self, program: str) -> list[str]:
        """The program row's cluster ids, as Airtable holds them now."""
        return airtable_writer.record_ids(self.air(T_PROGRAMS, program).get(CRI))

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

    def list_updates(self) -> list[tuple]:
        """Every PATCH that reached the middleware."""
        return self.updates()

    def sent_lists(self) -> list[list[str]]:
        return [c[3][CLUSTER_IDS] for c in self.list_updates()]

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
        self.assertEqual(self.list_updates(), [])

    def test_simulated_with_the_switch_off(self) -> None:
        item = self.added()
        out = self.answer_ok(item.id)
        air = out["outcome"]["airtable"]
        self.assertEqual((air["write"], air["op"], air["sent"], air["cluster"]), ("simulated", "add", [C_SPACE, C_AI], C_AI))
        self.assertEqual(self.sink.writes(), [])
        self.assertEqual(len(self.sink.gets("programs")), 2)  # read even when simulated (and once more before the "write")
        entry = self.entry(P_OCEAN, C_AI)
        self.assertEqual((entry["op"], entry["list"], entry["simulated"]), ("add", [C_SPACE, C_AI], True))
        self.assertNotIn("text", entry)  # no bridge text any more
        self.assertEqual(self.click_logs(item.id), [("airtable_write_simulated", "program", P_OCEAN)])

    def test_written_then_confirmed_by_the_next_run(self) -> None:
        # (Rewritten for C-2: was "written, then the automation, then
        # confirmed"; nothing lags now.)
        item = self.added()
        self.switch_scopes()
        self.answer_ok(item.id)
        self.assertEqual(self.sink.writes(), [("PATCH", "programs", P_OCEAN, {CLUSTER_IDS: [C_SPACE, C_AI]})])  # ONE update, the full list
        self.assertEqual(self.cri(P_OCEAN), [C_SPACE, C_AI])
        # Rule 1: nothing agreed at the click.
        self.assertEqual(self.base_clusters(P_OCEAN), [C_SPACE])
        log = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id, action="airtable_written").one()
        self.assertIn(f'"list": ["{C_SPACE}", "{C_AI}"]', log.new_value)  # F19: the full list kept
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_confirmed", P_OCEAN)], ["cluster"])
        self.assertIsNone(self.entry(P_OCEAN, C_AI))
        self.assertIsNone(self.rec("program", P_OCEAN).hub_sent)
        self.assertEqual(self.base_clusters(P_OCEAN), sorted([C_SPACE, C_AI]))
        self.assertEqual(self.edges(P_OCEAN), {C_SPACE: "airtable_sync", C_AI: "manual"})
        self.assertEqual(self.links(), [])

    def test_pending_while_airtable_does_not_show_it_yet(self) -> None:
        # Rule 2 still holds for a write the next read doesn't show (here: a
        # simulated one).
        item = self.added()
        self.answer_ok(item.id)
        run = self.sync()
        self.assertEqual(self.links(), [])
        self.assertEqual(self.step(run, "programs")["airtable_writes_pending"], 1)

    def test_only_the_programs_cluster_list_is_written(self) -> None:
        # (Was "Program Cluster is never written": still only the program
        # side, and only the one field.)
        item = self.added()
        self.switch_scopes()
        self.answer_ok(item.id)
        self.assertEqual([(c[0], c[1], set(c[3])) for c in self.sink.writes()], [("PATCH", "programs", {CLUSTER_IDS})])

    def test_the_full_list_with_pending_adds_and_removes_no_duplicates(self) -> None:
        self.ready()
        self.put_under(C_AI, P_SCI)
        self.put_under(C_CLIMATE, P_SCI)
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.link(ADDED, P_SCI, C_AI).id)
        # The row now holds what the Hub itself just sent: not stale.
        self.answer_ok(self.link(ADDED, P_SCI, C_CLIMATE).id)
        self.assertEqual(self.cri(P_SCI), [C_SPACE, C_AI, C_CLIMATE])
        self.drop_edge(C_SPACE, P_SCI)
        self.sync()
        self.answer_ok(self.link(REMOVED_HUB, P_SCI, C_SPACE).id)
        self.assertEqual(self.cri(P_SCI), [C_AI, C_CLIMATE])
        self.assertEqual(self.sent_lists(), [[C_SPACE, C_AI], [C_SPACE, C_AI, C_CLIMATE], [C_AI, C_CLIMATE]])
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)  # the two adds were confirmed by the run between
        self.assertEqual(self.base_clusters(P_SCI), sorted([C_AI, C_CLIMATE]))
        self.assertEqual(self.links(), [])

    def test_a_second_click_is_stale_when_someone_else_changed_the_list(self) -> None:
        self.ready()
        self.put_under(C_AI, P_SCI)
        self.put_under(C_CLIMATE, P_SCI)
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.link(ADDED, P_SCI, C_AI).id)
        self.set_cri(P_SCI, [C_AI])  # not the Hub's doing: Space went
        detail = self.refused(self.link(ADDED, P_SCI, C_CLIMATE).id, "item_stale")
        self.assertEqual(detail["side"], "airtable")
        self.assertEqual(len(self.list_updates()), 1)

    def two_asked(self, first: str, second: str, program: str = P_SCI) -> AirtableSyncItemV2:
        """Two hand-made links of one program raised, the first one written.
        Returns the second one's item."""
        self.ready()
        self.put_under(first, program)
        self.put_under(second, program)
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.link(ADDED, program, first).id)
        return self.link(ADDED, program, second)

    def test_a_written_link_airtable_took_away_again_is_never_sent_again(self) -> None:
        # The Hub wrote AI; before the next run someone took AI off the list
        # in Airtable (the list is again what the second item showed). The
        # click on Climate must not put AI back.
        item = self.two_asked(C_AI, C_CLIMATE)
        self.assertEqual(self.cri(P_SCI), [C_SPACE, C_AI])
        self.set_cri(P_SCI, [C_SPACE])
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["reason"], detail["clusters"]), ("airtable", "sent_link_changed", [C_AI]))
        self.assertEqual(self.sent_lists(), [[C_SPACE, C_AI]])  # nothing more was sent
        self.assertEqual(self.cri(P_SCI), [C_SPACE])
        # The refused click still dropped the entry Airtable contradicted.
        self.assertIsNone(self.entry(P_SCI, C_AI))
        log = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id, action="airtable_write_superseded").one()
        self.assertEqual((log.entity, log.airtable_record_id, log.field), ("program", P_SCI, "cluster"))
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        # The next run asks about AI again, and the click on Climate sends
        # Airtable's list plus Climate only.
        run = self.sync()
        self.assertNotIn("airtable_writes_pending", self.step(run, "programs"))
        self.assertEqual(sorted(i.payload["cluster_record_id"] for i in self.links(ADDED)), sorted([C_AI, C_CLIMATE]))
        self.answer_ok(self.link(ADDED, P_SCI, C_CLIMATE).id)
        self.assertEqual(self.sent_lists()[-1], [C_SPACE, C_CLIMATE])

    def test_a_written_removal_airtable_put_back_is_never_removed_again(self) -> None:
        self.ready()
        self.put_under(C_AI, P_OCEAN)
        self.sync()
        add = self.link(ADDED, P_OCEAN, C_AI)
        self.drop_edge(C_SPACE, P_SCI)  # another program, to keep this one's list simple
        self.drop_edge(C_SPACE, P_OCEAN)
        self.switch_scopes()
        self.sync()
        self.answer_ok(self.link(REMOVED_HUB, P_OCEAN, C_SPACE).id)
        self.assertEqual(self.cri(P_OCEAN), [])
        self.set_cri(P_OCEAN, [C_SPACE])  # put back in Airtable: again what the add showed
        detail = self.refused(add.id, "item_stale")
        self.assertEqual((detail["reason"], detail["clusters"]), ("sent_link_changed", [C_SPACE]))
        self.assertEqual(self.cri(P_OCEAN), [C_SPACE])
        self.assertIsNone(self.entry(P_OCEAN, C_SPACE))

    def test_a_written_removal_airtable_put_back_is_asked_about_by_the_next_run(self) -> None:
        self.ready()
        self.drop_edge(C_SPACE, P_SCI)
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.link(REMOVED_HUB, P_SCI, C_SPACE).id)
        self.assertEqual(self.cri(P_SCI), [])
        self.set_cri(P_SCI, [C_SPACE])  # put back in Airtable
        self.sink.calls.clear()
        for n in range(2):
            run = self.sync()
            self.assertNotIn("airtable_writes_pending", self.step(run, "programs"))
            self.assertIsNone(self.entry(P_SCI, C_SPACE))
            self.assertEqual([l.field for l in self.logs(run, "airtable_write_superseded", P_SCI)], ["cluster"] if n == 0 else [])
            self.link(REMOVED_HUB, P_SCI, C_SPACE)  # asked about again
            self.assertEqual(self.edges(P_SCI), {})  # nothing re-added, nothing sent
            self.assertEqual(self.list_updates(), [])

    def test_a_simulated_link_is_still_folded_into_a_simulated_list(self) -> None:
        # Nothing was sent, so Airtable can't contradict it: as before.
        self.ready()
        self.put_under(C_AI, P_SCI)
        self.put_under(C_CLIMATE, P_SCI)
        self.sync()
        self.answer_ok(self.link(ADDED, P_SCI, C_AI).id)
        out = self.answer_ok(self.link(ADDED, P_SCI, C_CLIMATE).id)
        self.assertEqual((out["outcome"]["airtable"]["write"], out["outcome"]["airtable"]["sent"]), ("simulated", [C_SPACE, C_AI, C_CLIMATE]))
        self.assertEqual(self.sink.writes(), [])

    def test_contradicted_links(self) -> None:
        entries = {
            C_AI: {"op": "add"}, C_SPACE: {"op": "remove"},
            C_CLIMATE: {"op": "add", "simulated": True}, "recKEPTKEPTKEPT01": {"kept": True, "op": "add"},
        }
        self.assertEqual(contradicted_links([C_AI], entries), [])  # both written ones are shown
        self.assertEqual(contradicted_links([C_SPACE], entries), sorted([C_AI, C_SPACE]))
        self.assertEqual(contradicted_links([], entries), [C_AI])

    def test_a_link_entry_of_the_old_design_is_ignored_and_left_alone(self) -> None:
        # Before the middleware an entry carried the bridge text ("text").
        # It is no pending write of this design: the link is asked about.
        self.ready()
        old = {"op": "add", "text": f"{C_SPACE}, {C_AI}", "list": [C_SPACE, C_AI], "at": "2026-11-20T10:00:00+00:00"}
        rec = self.rec("program", P_OCEAN)
        rec.hub_sent = {f"cluster:{C_AI}": dict(old)}
        self.db.commit()
        self.put_under(C_AI, P_OCEAN)
        run = self.sync()
        self.assertNotIn("airtable_writes_pending", self.step(run, "programs"))
        item = self.link(ADDED, P_OCEAN, C_AI)
        self.assertEqual(self.entry(P_OCEAN, C_AI), old)
        self.switch_scopes()
        self.answer_ok(item.id)
        self.assertEqual(self.sent_lists(), [[C_SPACE, C_AI]])
        self.assertNotIn("text", self.entry(P_OCEAN, C_AI))  # replaced by this design's entry

    def test_both_forms_of_the_record_id_field_are_read_alike(self) -> None:
        for as_lists in (True, False):
            with self.subTest(ids_as_lists=as_lists):
                self.sink.ids_as_lists = as_lists
                cluster = C_AI if as_lists else C_CLIMATE
                self.set_mode("one_way")
                self.ready()
                self.put_under(cluster, P_SCI)
                self.sync()
                self.switch_scopes()
                before = self.cri(P_SCI)
                self.answer_ok(self.link(ADDED, P_SCI, cluster).id)
                self.assertEqual(self.cri(P_SCI), [*before, cluster])
                self.sync()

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
        # (Rewritten for the C-2 fix: a written add the live list doesn't
        # show is refused as changed in Airtable, before the id check could
        # see it. Either way nothing is written.)
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["reason"], detail["clusters"]), ("sent_link_changed", ["recBAD"]))
        self.assertEqual(self.list_updates(), [])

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

    def test_a_list_that_changes_between_the_two_reads_is_stale_and_not_written(self) -> None:
        item = self.added()
        self.switch_scopes()

        def change(entity: str, n: int) -> None:
            if entity == "programs" and n == 2:  # the sink's own read, just before the write
                self.set_cri(P_OCEAN, [C_SPACE, C_CLIMATE])

        self.sink.on_get = change
        detail = self.refused(item.id, "item_stale")
        self.assertEqual(detail["side"], "airtable")
        self.assert_nothing_sent(item.id, P_OCEAN)

    def test_a_change_the_hub_cant_confirm_leaves_no_marker(self) -> None:
        item = self.added()
        self.switch_scopes()
        self.sink.fail["PATCH"] = requests.Timeout("no answer")
        self.refused(item.id, middleware_sink.WRITE_UNCONFIRMED)
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "open")
        self.assertIsNone(self.rec("program", P_OCEAN).hub_sent)
        logs = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item.id).all()
        self.assertEqual([row.action for row in logs], ["airtable_write_unconfirmed"])  # only who sent it

    def test_the_last_cluster_is_sent_as_an_empty_list(self) -> None:
        # (Rewritten for C-2: was "... writes the clear word and the stale
        # check accepts it".)
        self.ready()
        self.drop_edge(C_SPACE, P_OCEAN)
        self.sync()
        self.switch_scopes()
        out = self.answer_ok(self.link(REMOVED_HUB, P_OCEAN, C_SPACE).id)
        self.assertEqual(out["outcome"]["airtable"]["sent"], [])
        self.assertEqual(self.sent_lists(), [[]])
        self.assertEqual(self.cri(P_OCEAN), [])
        # Before the next run: a new link. The row holds what the Hub sent.
        self.put_under(C_AI, P_OCEAN)
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)
        item = self.link(ADDED, P_OCEAN, C_AI)
        self.assertEqual(item.payload["would_send"], [C_AI])
        self.answer_ok(item.id)
        self.assertEqual(self.cri(P_OCEAN), [C_AI])
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)
        self.assertEqual(self.base_clusters(P_OCEAN), [C_AI])

    def test_a_removal_down_to_none_is_confirmed_by_an_empty_cluster_record_id(self) -> None:
        self.ready()
        self.drop_edge(C_SPACE, P_OCEAN)
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.link(REMOVED_HUB, P_OCEAN, C_SPACE).id)
        self.assertEqual(self.base_clusters(P_OCEAN), [C_SPACE])  # Rule 1
        run = self.sync()
        self.assertEqual(self.step(run, "programs")["airtable_writes_confirmed"], 1)
        self.assertEqual(self.base_clusters(P_OCEAN), [])
        self.assertIsNone(self.rec("program", P_OCEAN).hub_sent)

    def test_already_equal_writes_nothing(self) -> None:
        item = self.added()
        self.set_cri(P_OCEAN, [C_SPACE, C_AI])
        # C-3: as a run would leave it, the record's last read shows the
        # same list as the item (the click checks the two agree). Set before
        # the payload: `rec` expires the session, dropping unsaved changes.
        rec = self.rec("program", P_OCEAN)
        rec.latest_airtable = {**(rec.latest_airtable or {}), "cluster_record_ids": [C_SPACE, C_AI]}
        row = self.db.get(AirtableSyncItemV2, item.id)
        row.payload = {**row.payload, "cluster_record_ids": [C_SPACE, C_AI]}
        self.db.commit()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "already_equal")
        self.assertEqual(self.list_updates(), [])
        self.assertIsNone(self.entry(P_OCEAN, C_AI))

    def test_a_writer_error_commits_nothing(self) -> None:
        item = self.added()
        self.switch_scopes()
        self.sink.fail["PATCH"] = 403
        res = self.resolve_with(item.id, "accept_hub")
        self.assertEqual(res.status_code, 409, res.text)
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
        self.assertEqual(self.cri(P_SCI), [C_SPACE])
        # Rule 1: the Hub keeps its SYNC edge; the base as Keep leaves it.
        self.assertEqual(self.edges(P_SCI), {C_SPACE: "airtable_sync"})
        self.assertEqual(self.base_clusters(P_SCI), [])
        run = self.sync()
        self.assertEqual(self.links(), [])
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
    """Creating a program is off in the source; these patch it on."""

    def made(self) -> int:
        self.ready()
        self.programs_on()
        pid = self.make_scope("Lunar Lab", "program")
        return pid

    def test_the_create_carries_its_linked_clusters_and_is_linked_at_once(self) -> None:
        # (Rewritten for C-2: was "... then pending, then confirmed": the
        # program is linked at the click and its row already lists them.)
        pid = self.made()
        self.put_under(C_AI, pid)
        moon = self.make_scope("Moon Base", "cluster")
        self.put_under(moon, pid)  # not linked: not carried, counted
        self.sync()
        self.switch_scopes()
        out = self.answer_ok(self.hub_item(pid).id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(self.creates(), [("POST", "programs", [{NAME: "Lunar Lab", ORIGIN: ORIGIN_HUB_VALUE, CLUSTER_IDS: [C_AI]}])])
        rid = out["outcome"]["airtable"]["row_id"]
        self.assertEqual(self.get_scope(pid).airtable_record_id, rid)
        self.assertIsNone(self.hub_rec(pid))
        self.assertEqual(self.rec("program", rid).latest_airtable["cluster_record_ids"], [C_AI])
        run = self.sync()
        self.assertEqual(self.links(), [])  # never cluster_edge_hub_added
        self.assertIsNone(self.entry(rid, C_AI))
        self.assertEqual(self.base_clusters(rid), [C_AI])
        self.assertEqual(self.step(run, "programs")["cluster_edges_not_listed"], 1)  # Moon Base
        self.assertEqual(self.sink.writes(), self.creates())  # the run sent nothing

    def test_a_create_without_linked_clusters_sends_no_list(self) -> None:
        pid = self.made()
        self.sync()
        self.switch_scopes()
        self.answer_ok(self.hub_item(pid).id)
        self.assertEqual(self.creates(), [("POST", "programs", [{NAME: "Lunar Lab", ORIGIN: ORIGIN_HUB_VALUE}])])

    def test_its_first_link_once_both_are_linked(self) -> None:
        pid = self.made()
        self.sync()
        self.switch_scopes()
        rid = self.answer_ok(self.hub_item(pid).id)["outcome"]["airtable"]["row_id"]
        self.sync()
        self.put_under(C_AI, pid)
        self.sync()
        item = self.link(ADDED, rid, C_AI)
        self.assertEqual(item.payload["would_send"], [C_AI])
        self.answer_ok(item.id)
        self.assertEqual(self.cri(rid), [C_AI])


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
