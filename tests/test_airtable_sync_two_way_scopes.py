"""Airtable sync, 2-way phase 2W-4 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.3, §5.4, §5.6.1, §5.8, §9 rows "Hub-only items" and "Scope names"; owner
calls of 2026-11-22): scope names.

  - `scope_name_hub_changed`: raised in 2-way only, exactly where `hub_differs`
    is logged (the log row stays), for clusters and programs, a first link
    with another spelling included; holds nothing; Keep in Hub only is
    remembered by a fingerprint that holds the Hub name; closed by the next
    1-way run; a preview logs `would_raise_…`
  - Accept Hub on both scope-name kinds: fresh Hub state, the live read,
    already equal, write or simulate, `hub_sent`, the log rows, Rule 1 on a
    conflict; the mode gate; `name_in_use_in_airtable`
  - the C2 alias: both rows written, cluster first; the second write failing
    fails the click and the retry writes only the alias row; a run between
    the two still finds the alias (remembered), makes no duplicate program
    scope, and raises the alias row's own item
  - Rule 2 for names: pending, confirmed (counts), superseded; a remembered
    Accept Hub never calls Airtable (both kinds, explicit branches)
  - "Keep current is remembered" (`kept`): 2-way only, stops the next run
    re-asking, dropped when the Hub changes again

Reuses phase 6's fixture (real runner, steps and router, a fake reader). The
write side is a fake sink over the SAME tables the reader serves, so a live
write is what the next run reads. Airtable is never called.
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import ADMIN_EMAIL, T_CLUSTERS, T_PROGRAMS  # noqa: E402
from tests.airtable_sync_fake_middleware import install  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2, AirtableSyncRecordV2  # noqa: E402
from app.db_v2.models.scope import ScopeV2  # noqa: E402
import requests  # noqa: E402

from app.services.airtable_sync import notifications, two_way  # noqa: E402
from app.services.airtable_sync.settings_service import get_settings_row  # noqa: E402

STEPS = ("clusters", "programs")
HUB_CHANGED = "scope_name_hub_changed"
CONFLICT = "scope_name_conflict"

C_AI = "recCLUSTERAI00001"  # cluster "AI for Science", with a C2 alias row
C_SPACE = "recCLUSTERSPACE01"  # cluster "Space"
P_ALIAS = "recPROGALIAS00001"  # program row "AI for Science", no cluster: the alias
P_SCI = "recPROGSPACESCI01"  # program "Space Science", in Space
P_OCEAN = "recPROGOCEANLAB01"  # program "Ocean Lab", in Space

def _cluster(api: str, rid: str, name: str) -> dict:
    return {"id": api, "fields": {"Name": name, "Record Id": rid}}


def _program(api: str, rid: str, name: str, cluster: str | None) -> dict:
    fields = {"Name": name, "Record ID": rid}
    if cluster:
        fields["Cluster Record Id"] = [cluster]
    return {"id": api, "fields": fields}


class ScopeFixture(phase6.SyncFixture):
    def setUp(self) -> None:
        super().setUp()
        self.tables[T_CLUSTERS]["records"] = [
            _cluster("recAPIcai", C_AI, "AI for Science"),
            _cluster("recAPIcsp", C_SPACE, "Space"),
        ]
        self.tables[T_PROGRAMS]["records"] = [
            _program("recAPIpal", P_ALIAS, "AI for Science", None),
            _program("recAPIpsc", P_SCI, "Space Science", C_SPACE),
            _program("recAPIpoc", P_OCEAN, "Ocean Lab", C_SPACE),
        ]
        # The write side: the real sink over an in-memory middleware that
        # serves these very tables (a row's id there is its Record ID).
        self.sink = install(self, self.tables, self.settings)

    # ── setup helpers ────────────────────────────────────────────────────

    def set_mode(self, mode: str = "two_way") -> None:
        self.db.expire_all()
        get_settings_row(self.db).sync_mode = mode
        self.db.commit()

    def switch_scopes(self, on: bool = True) -> None:
        self.settings.AIRTABLE_SYNC_WRITE_SCOPES = on

    def sync(self, preview: bool = False):
        run = self.run_sync(STEPS, preview=preview)
        return run

    def synced(self) -> None:
        """A first run (1-way): every scope created and agreed; then 2-way."""
        self.sync()
        self.set_mode()
        self.sink.calls.clear()

    def scope(self, rid: str) -> ScopeV2:
        self.db.expire_all()
        return self.db.query(ScopeV2).filter(ScopeV2.airtable_record_id == rid).one()

    def rename_hub(self, rid: str, name: str) -> int:
        row = self.scope(rid)
        row.name = name
        self.db.commit()
        return row.id

    def air(self, table: str, rid: str) -> dict:
        key = "Record Id" if table == T_CLUSTERS else "Record ID"
        for r in self.tables[table]["records"]:
            if r["fields"].get(key) == rid:
                return r["fields"]
        raise KeyError(rid)

    def rec(self, entity: str, rid: str) -> AirtableSyncRecordV2:
        self.db.expire_all()
        return self.db.query(AirtableSyncRecordV2).filter_by(entity=entity, airtable_record_id=rid).one()

    def program_scopes(self) -> list[str]:
        self.db.expire_all()
        return sorted(n for (n,) in self.db.query(ScopeV2.name).filter(ScopeV2.type == "program"))

    # ── answering ────────────────────────────────────────────────────────

    def resolve_with(self, item_id: int, choice: str):
        return self.client.post(
            f"/v2/airtable-sync/items/{item_id}/resolve", json={"choice": choice}, headers=self.auth(ADMIN_EMAIL)
        )

    def answer_ok(self, item_id: int, choice: str = "accept_hub") -> dict:
        res = self.resolve_with(item_id, choice)
        self.assertEqual(res.status_code, 200, res.text)
        self.db.expire_all()
        return res.json()["data"]

    def refused(self, item_id: int, code: str, choice: str = "accept_hub") -> dict:
        res = self.resolve_with(item_id, choice)
        self.assertEqual(res.status_code, 409, res.text)
        detail = res.json()["detail"]
        self.assertEqual(detail["code"], code, detail)
        self.db.expire_all()
        return detail

    def listed_choices(self, item_id: int) -> list[str]:
        res = self.client.get("/v2/airtable-sync/items", params={"status": "all"}, headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 200, res.text)
        return next(i["choices"] for i in res.json()["data"]["items"] if i["id"] == item_id)

    def run_logs(self, run, action: str, rid: str | None = None) -> list[AirtableSyncLogV2]:
        return self.logs(run, action, rid)

    def click_logs(self, item_id: int) -> list[tuple[str, str, str | None]]:
        self.db.expire_all()
        return [
            (r.action, r.entity, r.airtable_record_id)
            for r in self.db.query(AirtableSyncLogV2)
            .filter(AirtableSyncLogV2.resolution_item_id == item_id, AirtableSyncLogV2.action.like("airtable_%"))
            .order_by(AirtableSyncLogV2.id)
        ]

    def assert_nothing_committed(self, item_id: int, *rids: tuple[str, str], kept: tuple | list = ()) -> None:
        self.db.expire_all()
        item = self.db.get(AirtableSyncItemV2, item_id)
        self.assertEqual((item.status, item.resolution), ("open", None))
        for entity, rid in rids:
            self.assertIsNone(self.rec(entity, rid).hub_sent, rid)
        # Nothing of the answer; `kept`: the log rows that stay (answer history §5).
        logs = self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item_id).all()
        self.assertEqual([row.action for row in logs], list(kept))

    def updates(self) -> list[tuple]:
        """Every PATCH that reached the middleware (a failed one included)."""
        return [c for c in self.sink.calls if c[0] == "PATCH"]


# ─────────────────────────────────────────────────────────────────────────────
# The new kind
# ─────────────────────────────────────────────────────────────────────────────


class HubChangedRaiseTests(ScopeFixture):
    def test_one_way_logs_hub_differs_and_raises_nothing(self) -> None:
        self.sync()
        self.rename_hub(C_SPACE, "Space Tech")
        run = self.sync()
        self.assertEqual(len(self.run_logs(run, "hub_differs", C_SPACE)), 1)
        self.assertEqual(self.items(HUB_CHANGED), [])

    def test_two_way_raises_it_for_a_cluster_and_a_program_and_keeps_hub_differs(self) -> None:
        self.synced()
        sid = self.rename_hub(C_SPACE, "Space Tech")
        pid = self.rename_hub(P_SCI, "Space Sciences")
        run = self.sync()
        self.assertEqual(len(self.run_logs(run, "hub_differs", C_SPACE)), 1)
        self.assertEqual(len(self.run_logs(run, "hub_differs", P_SCI)), 1)
        cluster = self.item(HUB_CHANGED, C_SPACE)
        program = self.item(HUB_CHANGED, P_SCI)
        self.assertEqual((cluster.entity, cluster.hub_id), ("cluster", sid))
        self.assertEqual((program.entity, program.hub_id), ("program", pid))
        self.assertEqual(
            cluster.payload,
            {"scope_id": sid, "base": "Space", "airtable": "Space", "hub": "Space Tech", "choices": ["accept_hub", "keep_hub"]},
        )
        self.assertEqual(self.listed_choices(cluster.id), ["accept_hub", "keep_hub"])
        # It holds nothing: the program keeps its edge, nothing else is held.
        self.assertEqual(run.summary["steps"]["programs"].get("held", 0), 0)
        self.assertEqual(self.sink.calls, [])  # a run never calls the writer

    def test_the_run_note_counts_hub_changes_apart(self) -> None:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        run = self.sync()
        self.db.expire_all()
        line = notifications.finished_line(self.db, run)
        self.assertTrue(line.endswith("0 conflicts, 0 warnings, 1 Hub changes"), line)
        # None open: today's text, unchanged.
        self.answer_ok(self.item(HUB_CHANGED, C_SPACE).id, "keep_hub")
        run = self.sync()
        self.assertTrue(notifications.finished_line(self.db, run).endswith("0 conflicts, 0 warnings"))

    def test_a_first_link_with_another_spelling_raises_it(self) -> None:
        self.set_mode()
        self.db.add(ScopeV2(key="space", name="SPACE", type="cluster", is_universal=False, is_public=False, is_system=False, created_at=phase6._now()))
        self.db.commit()
        self.sync()
        item = self.item(HUB_CHANGED, C_SPACE)
        self.assertEqual((item.payload["airtable"], item.payload["hub"]), ("Space", "SPACE"))

    def test_a_preview_logs_would_raise_and_raises_nothing(self) -> None:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        run = self.sync(preview=True)
        self.assertEqual(len(self.run_logs(run, f"would_raise_{HUB_CHANGED}", C_SPACE)), 1)
        self.assertEqual(self.items(HUB_CHANGED), [])

    def test_the_next_one_way_run_closes_it(self) -> None:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        self.sync()
        item = self.item(HUB_CHANGED, C_SPACE)
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(item.id), ["keep_hub"])  # Accept Hub goes with the mode
        self.refused(item.id, "invalid_choice")
        self.sync()
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution, "auto_closed")

    def test_keep_in_hub_only_is_remembered_until_the_hub_name_changes_again(self) -> None:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        self.sync()
        item = self.item(HUB_CHANGED, C_SPACE)
        self.answer_ok(item.id, "keep_hub")
        self.sync()
        self.assertEqual(self.items(HUB_CHANGED), [])  # remembered
        self.rename_hub(C_SPACE, "Space Technologies")
        self.sync()
        again = self.item(HUB_CHANGED, C_SPACE)
        self.assertNotEqual(again.id, item.id)
        self.assertEqual(again.payload["hub"], "Space Technologies")
        self.assertEqual(self.sink.calls, [])

    def test_a_conflict_replaces_it(self) -> None:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        self.sync()
        item = self.item(HUB_CHANGED, C_SPACE)
        self.air(T_CLUSTERS, C_SPACE)["Name"] = "Space Lab"
        self.sync()
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution, "auto_closed")
        conflict = self.item(CONFLICT, C_SPACE)
        self.assertEqual(self.listed_choices(conflict.id), ["accept_airtable", "keep_current", "accept_hub"])


# ─────────────────────────────────────────────────────────────────────────────
# One click
# ─────────────────────────────────────────────────────────────────────────────


class ClickTests(ScopeFixture):
    def hub_changed_on(self, rid: str, name: str) -> AirtableSyncItemV2:
        self.synced()
        self.rename_hub(rid, name)
        self.sync()
        self.sink.calls.clear()
        return self.item(HUB_CHANGED, rid)

    def test_switch_off_simulates_records_hub_sent_and_resolves(self) -> None:
        item = self.hub_changed_on(P_SCI, "Space Sciences")
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "simulated")
        # The writer's read, then the sink's own read before the (simulated) write.
        self.assertEqual(self.sink.calls, [("GET", "programs", ("name", "record_id"))] * 2)
        self.assertEqual(self.air(T_PROGRAMS, P_SCI)["Name"], "Space Science")
        entry = self.rec("program", P_SCI).hub_sent["name"]
        self.assertEqual((entry["value"], entry["airtable_before"], entry["simulated"]), ("Space Sciences", "Space Science", True))
        self.assertEqual(self.click_logs(item.id), [("airtable_write_simulated", "program", P_SCI)])
        self.db.expire_all()
        done = self.db.get(AirtableSyncItemV2, item.id)
        self.assertEqual((done.status, done.resolution), ("resolved", "accept_hub"))
        self.assertEqual(done.resolution_data["write"], "simulated")

    def test_pending_while_airtable_lags_then_superseded(self) -> None:
        item = self.hub_changed_on(P_SCI, "Space Sciences")
        self.answer_ok(item.id)
        run = self.sync()
        self.assertEqual(run.summary["steps"]["programs"]["airtable_writes_pending"], 1)
        self.assertEqual(len(self.run_logs(run, "airtable_write_pending", P_SCI)), 1)
        self.assertEqual(self.run_logs(run, "hub_differs", P_SCI), [])
        self.assertEqual(self.items(HUB_CHANGED), [])
        self.rename_hub(P_SCI, "Space Sciences 2")
        run = self.sync()
        self.assertEqual(len(self.run_logs(run, "airtable_write_superseded", P_SCI)), 1)
        self.assertIsNone(self.rec("program", P_SCI).hub_sent)
        self.assertEqual(self.item(HUB_CHANGED, P_SCI).payload["hub"], "Space Sciences 2")

    def test_switch_on_writes_and_the_next_run_confirms(self) -> None:
        item = self.hub_changed_on(P_SCI, "Space Sciences")
        self.switch_scopes()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(
            self.updates(), [("PATCH", "programs", P_SCI, {"name": "Space Sciences"})]
        )
        self.assertEqual(self.air(T_PROGRAMS, P_SCI)["Name"], "Space Sciences")
        # Rule 1: the base did not move.
        self.assertEqual(self.rec("program", P_SCI).base["name"], "Space Science")
        run = self.sync()
        self.assertEqual(run.summary["steps"]["programs"]["airtable_writes_confirmed"], 1)
        self.assertEqual(len(self.run_logs(run, "airtable_write_confirmed", P_SCI)), 1)
        record = self.rec("program", P_SCI)
        self.assertIsNone(record.hub_sent)
        self.assertEqual(record.base["name"], "Space Sciences")
        self.assertEqual(self.items(HUB_CHANGED), [])

    def test_stale_hub_name(self) -> None:
        item = self.hub_changed_on(C_SPACE, "Space Tech")
        self.rename_hub(C_SPACE, "Space Tech 2")
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["shown"], detail["now"], detail["field"]), ("hub", "Space Tech", "Space Tech 2", "name"))
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id, ("cluster", C_SPACE))

    def test_stale_airtable_name(self) -> None:
        item = self.hub_changed_on(C_SPACE, "Space Tech")
        self.air(T_CLUSTERS, C_SPACE)["Name"] = "Space Lab"
        self.switch_scopes()
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["shown"], detail["now"]), ("airtable", "Space", "Space Lab"))
        self.assertEqual(self.updates(), [])
        self.assert_nothing_committed(item.id, ("cluster", C_SPACE))

    def test_already_equal_writes_nothing(self) -> None:
        item = self.hub_changed_on(C_SPACE, "Space Tech")
        self.air(T_CLUSTERS, C_SPACE)["Name"] = "Space Tech"
        self.switch_scopes()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "already_equal")
        self.assertEqual(self.updates(), [])
        self.assertIsNone(self.rec("cluster", C_SPACE).hub_sent)
        self.assertEqual(self.click_logs(item.id), [("airtable_already_equal", "cluster", C_SPACE)])

    def test_a_writer_error_commits_nothing(self) -> None:
        item = self.hub_changed_on(C_SPACE, "Space Tech")
        self.switch_scopes()
        self.sink.fail_at[("PATCH", 0)] = 422
        self.refused(item.id, "invalid_value")
        self.assert_nothing_committed(item.id, ("cluster", C_SPACE))

    def test_a_row_that_changes_between_the_two_reads_is_stale_and_not_written(self) -> None:
        # The writer read "Space" (what the item showed); the sink reads the
        # row again just before the write and finds another name: its
        # `airtable_changed` is the click's `item_stale`, as before.
        item = self.hub_changed_on(C_SPACE, "Space Tech")
        self.switch_scopes()

        def change(entity: str, n: int) -> None:
            if n == 2:
                self.air(T_CLUSTERS, C_SPACE)["Name"] = "Space Lab"

        self.sink.on_get = change
        detail = self.refused(item.id, "item_stale")
        self.assertEqual((detail["side"], detail["field"], detail["shown"]), ("airtable", "name", "Space"))
        self.assertEqual(self.updates(), [])
        self.assert_nothing_committed(item.id, ("cluster", C_SPACE))

    def test_a_change_the_hub_cant_confirm_leaves_no_marker(self) -> None:
        # The PATCH may have been applied (no answer): `write_unconfirmed`.
        # The click rolls back, the item stays open, nothing is remembered.
        item = self.hub_changed_on(C_SPACE, "Space Tech")
        self.switch_scopes()
        self.sink.fail["PATCH"] = requests.exceptions.ReadTimeout("no answer")
        detail = self.refused(item.id, "write_unconfirmed")
        self.assertEqual(detail["cause"], "timeout")
        self.assertEqual(len(self.updates()), 1)  # sent once, never repeated
        self.assert_nothing_committed(item.id, ("cluster", C_SPACE), kept=["airtable_write_unconfirmed"])
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity.like("%_hub")).count(), 0)

    def test_a_name_another_airtable_row_has_is_refused(self) -> None:
        self.synced()
        # The Ocean Lab program is renamed in the Hub (Airtable still says
        # "Ocean Lab"), which frees the name in the Hub; the cluster then
        # takes it there.
        self.rename_hub(P_OCEAN, "Ocean Lab 2")
        self.rename_hub(C_SPACE, "Ocean Lab")
        self.sync()
        item = self.item(HUB_CHANGED, C_SPACE)
        self.switch_scopes()
        detail = self.refused(item.id, "name_in_use_in_airtable")
        self.assertEqual((detail["table"], detail["airtable_record_id"]), ("program", P_OCEAN))
        self.assertEqual(self.sink.calls, [])

    def test_mode_gate(self) -> None:
        self.sync()  # 1-way
        self.rename_hub(C_SPACE, "Space Tech")
        self.air(T_CLUSTERS, C_SPACE)["Name"] = "Space Lab"
        self.sync()
        conflict = self.item(CONFLICT, C_SPACE)
        self.assertEqual(self.listed_choices(conflict.id), ["accept_airtable", "keep_current"])
        self.refused(conflict.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# The conflict, Rule 1, and Keep current remembered
# ─────────────────────────────────────────────────────────────────────────────


class ConflictTests(ScopeFixture):
    def conflict(self) -> AirtableSyncItemV2:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        self.air(T_CLUSTERS, C_SPACE)["Name"] = "Space Lab"
        self.sync()
        self.sink.calls.clear()
        return self.item(CONFLICT, C_SPACE)

    def test_accept_hub_writes_and_moves_the_base_to_airtables_old_name(self) -> None:
        item = self.conflict()
        self.switch_scopes()
        out = self.answer_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(self.air(T_CLUSTERS, C_SPACE)["Name"], "Space Tech")
        self.assertEqual(self.scope(C_SPACE).name, "Space Tech")  # the Hub kept
        self.assertEqual(self.rec("cluster", C_SPACE).base["name"], "Space Lab")  # Rule 1
        run = self.sync()
        self.assertEqual(run.summary["steps"]["clusters"]["airtable_writes_confirmed"], 1)
        self.assertEqual(self.rec("cluster", C_SPACE).base["name"], "Space Tech")
        self.assertEqual(self.items(CONFLICT) + self.items(HUB_CHANGED), [])

    def test_a_simulated_accept_hub_leaves_the_hub_safe(self) -> None:
        item = self.conflict()
        self.answer_ok(item.id)
        run = self.sync()
        # Airtable still says "Space Lab" = the base: only the Hub differs,
        # and Accept Hub's entry is pending, so nothing is asked again.
        self.assertEqual(self.scope(C_SPACE).name, "Space Tech")
        self.assertEqual(run.summary["steps"]["clusters"]["airtable_writes_pending"], 1)
        self.assertEqual(self.items(CONFLICT) + self.items(HUB_CHANGED), [])

    def test_keep_current_in_two_way_is_remembered(self) -> None:
        item = self.conflict()
        self.answer_ok(item.id, "keep_current")
        entry = self.rec("cluster", C_SPACE).hub_sent["name"]
        self.assertEqual((entry["value"], entry["kept"]), ("Space Tech", True))
        run = self.sync()
        self.assertEqual(self.items(HUB_CHANGED), [])
        self.assertEqual(len(self.run_logs(run, "hub_differs", C_SPACE)), 1)
        self.assertEqual(self.rec("cluster", C_SPACE).hub_sent["name"]["kept"], True)
        # The Hub changes again: asked again, the entry goes.
        self.rename_hub(C_SPACE, "Space Technologies")
        run = self.sync()
        self.assertEqual(len(self.run_logs(run, "hub_kept_superseded", C_SPACE)), 1)
        self.assertIsNone(self.rec("cluster", C_SPACE).hub_sent)
        self.assertEqual(self.item(HUB_CHANGED, C_SPACE).payload["hub"], "Space Technologies")
        self.assertEqual(self.sink.calls, [])

    def test_keep_current_in_one_way_records_nothing(self) -> None:
        self.sync()
        self.rename_hub(C_SPACE, "Space Tech")
        self.air(T_CLUSTERS, C_SPACE)["Name"] = "Space Lab"
        self.sync()
        self.answer_ok(self.item(CONFLICT, C_SPACE).id, "keep_current")
        self.assertIsNone(self.rec("cluster", C_SPACE).hub_sent)

    def test_a_remembered_accept_hub_on_a_conflict_never_calls_airtable(self) -> None:
        item = self.conflict()
        self.answer_ok(item.id)  # simulated; base → "Space Lab"
        # The same conflict comes back (the base reset by hand, so the same
        # Airtable inputs → the remembered answer), with no entry pending.
        record = self.rec("cluster", C_SPACE)
        record.base = {"name": "Space"}
        record.hub_sent = None
        self.db.commit()
        self.sink.calls.clear()
        run = self.sync()
        self.assertEqual(self.items(CONFLICT), [])
        self.assertEqual(self.sink.calls, [])
        # Explicit branch: Keep current's Hub side (the base takes Airtable's name).
        self.assertEqual(self.rec("cluster", C_SPACE).base["name"], "Space Lab")
        self.assertEqual(len(self.run_logs(run, "hub_differs", C_SPACE)), 1)
        self.assertEqual(self.scope(C_SPACE).name, "Space Tech")

    def test_a_remembered_accept_hub_on_a_hub_change_never_calls_airtable(self) -> None:
        self.synced()
        self.rename_hub(C_SPACE, "Space Tech")
        self.sync()
        self.answer_ok(self.item(HUB_CHANGED, C_SPACE).id)  # simulated
        record = self.rec("cluster", C_SPACE)
        record.hub_sent = None  # as if the entry were gone
        self.db.commit()
        self.sink.calls.clear()
        run = self.sync()
        self.assertEqual(self.items(HUB_CHANGED), [])
        self.assertEqual(len(self.run_logs(run, "accept_hub_not_repeated", C_SPACE)), 1)
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# The C2 alias
# ─────────────────────────────────────────────────────────────────────────────


class AliasTests(ScopeFixture):
    def renamed_ai(self) -> AirtableSyncItemV2:
        self.synced()
        self.assertEqual(self.rec("program", P_ALIAS).base["is_cluster"], True)
        self.rename_hub(C_AI, "AI4Science")
        self.sync()
        self.sink.calls.clear()
        return self.item(HUB_CHANGED, C_AI)

    def test_both_rows_written_cluster_first(self) -> None:
        item = self.renamed_ai()
        self.assertEqual(self.items(HUB_CHANGED, rid=P_ALIAS), [])  # the cluster's item covers both
        self.switch_scopes()
        out = self.answer_ok(item.id)
        self.assertEqual(
            self.updates(),
            [
                ("PATCH", "clusters", C_AI, {"name": "AI4Science"}),
                ("PATCH", "programs", P_ALIAS, {"name": "AI4Science"}),
            ],
        )
        rows = out["outcome"]["airtable"]["rows"]
        self.assertEqual([(r["airtable_record_id"], r["write"], r["alias"]) for r in rows], [(C_AI, "written", False), (P_ALIAS, "written", True)])
        self.assertEqual(self.rec("program", P_ALIAS).hub_sent["name"]["alias_of"], C_AI)
        self.assertEqual(
            self.click_logs(item.id), [("airtable_written", "cluster", C_AI), ("airtable_written", "program", P_ALIAS)]
        )
        before = self.program_scopes()
        run = self.sync()
        self.assertEqual(self.program_scopes(), before)  # still the alias: no new program scope
        self.assertEqual(run.summary["steps"]["programs"]["aliases"], 1)
        self.assertEqual(run.summary["steps"]["clusters"]["airtable_writes_confirmed"], 1)
        self.assertEqual(run.summary["steps"]["programs"]["airtable_writes_confirmed"], 1)
        self.assertEqual(self.items(), [])

    def test_simulated_both_rows(self) -> None:
        item = self.renamed_ai()
        out = self.answer_ok(item.id)
        self.assertEqual([r["write"] for r in out["outcome"]["airtable"]["rows"]], ["simulated", "simulated"])
        self.assertEqual(self.updates(), [])

    def test_second_write_failing_fails_the_click_and_the_retry_writes_only_the_alias(self) -> None:
        item = self.renamed_ai()
        self.switch_scopes()
        self.sink.fail_at[("PATCH", 1)] = 500
        detail = self.refused(item.id, "alias_write_failed")
        self.assertEqual(
            (detail["cause"], detail["airtable_record_id"], detail["written"], detail["first_write"], detail["status"]),
            ("middleware_failed", P_ALIAS, [C_AI], "written", 500),
        )
        self.assertEqual(self.air(T_CLUSTERS, C_AI)["Name"], "AI4Science")  # Airtable has the first write
        self.assertEqual(self.air(T_PROGRAMS, P_ALIAS)["Name"], "AI for Science")
        # Nothing of the answer; only who renamed the cluster's row is kept (answer history §5).
        self.assertEqual(self.click_logs(item.id), [("airtable_write_partial", "cluster", C_AI)])
        self.assert_nothing_committed(item.id, ("cluster", C_AI), ("program", P_ALIAS), kept=["airtable_write_partial"])
        self.sink.calls.clear()
        out = self.answer_ok(item.id)
        self.assertEqual(self.updates(), [("PATCH", "programs", P_ALIAS, {"name": "AI4Science"})])
        self.assertEqual([r["write"] for r in out["outcome"]["airtable"]["rows"]], ["already_equal", "written"])
        self.assertIsNone(self.rec("cluster", C_AI).hub_sent)
        self.assertEqual(self.air(T_PROGRAMS, P_ALIAS)["Name"], "AI4Science")

    def test_a_run_between_keeps_the_alias_and_raises_the_alias_rows_item(self) -> None:
        item = self.renamed_ai()
        self.switch_scopes()
        self.sink.fail_at[("PATCH", 1)] = 500
        self.refused(item.id, "alias_write_failed")
        before = self.program_scopes()
        run = self.sync()  # cluster row "AI4Science", alias row still "AI for Science"
        self.assertEqual(self.program_scopes(), before)  # no duplicate program scope
        self.assertEqual(run.summary["steps"]["programs"]["aliases_remembered"], 1)
        self.assertEqual(len(self.run_logs(run, "alias_name_differs", P_ALIAS)), 1)
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).resolution, "auto_closed")  # the cluster agrees now
        alias_item = self.item(HUB_CHANGED, P_ALIAS)
        self.assertEqual((alias_item.entity, alias_item.hub_id, alias_item.payload["alias_of"]), ("program", self.scope(C_AI).id, C_AI))
        self.sink.calls.clear()
        out = self.answer_ok(alias_item.id)
        self.assertEqual(self.updates(), [("PATCH", "programs", P_ALIAS, {"name": "AI4Science"})])
        self.assertEqual([(r["airtable_record_id"], r["alias"]) for r in out["outcome"]["airtable"]["rows"]], [(P_ALIAS, True)])
        run = self.sync()
        self.assertEqual(run.summary["steps"]["programs"].get("aliases_remembered", 0), 0)  # found by name again
        self.assertEqual(run.summary["steps"]["programs"]["airtable_writes_confirmed"], 1)
        self.assertEqual(self.items(), [])
        self.assertEqual(self.program_scopes(), before)

    def test_in_one_way_a_differing_alias_is_kept_and_only_logged(self) -> None:
        self.sync()
        self.air(T_PROGRAMS, P_ALIAS)["Name"] = "AI for Science (old)"
        before = self.program_scopes()
        run = self.sync()
        self.assertEqual(self.program_scopes(), before)
        self.assertEqual(len(self.run_logs(run, "alias_name_differs", P_ALIAS)), 1)
        self.assertEqual(self.items(), [])


# ─────────────────────────────────────────────────────────────────────────────
# What is offered (pure)
# ─────────────────────────────────────────────────────────────────────────────


class OfferTests(phase6.unittest.TestCase):
    def test_scope_name_kinds_offer_accept_hub_for_clusters_and_programs(self) -> None:
        for kind in (CONFLICT, HUB_CHANGED):
            for entity in ("cluster", "program"):
                item = AirtableSyncItemV2(kind=kind, entity=entity, payload={"hub": "X", "airtable": "Y"})
                self.assertTrue(two_way.offers_accept_hub(item), (kind, entity))
            self.assertFalse(two_way.offers_accept_hub(AirtableSyncItemV2(kind=kind, entity="user", payload={"hub": "X"})))
            self.assertFalse(two_way.offers_accept_hub(AirtableSyncItemV2(kind=kind, entity="cluster", payload={"hub": " "})))

    def test_hub_change_kinds(self) -> None:
        # 2W-5 adds scope_hub_added, 2W-6 the two cluster-link kinds, 2W-7
        # two assignment kinds, 2W-8 two more (one list, notifications.HUB_CHANGE_KINDS).
        self.assertEqual(
            two_way.HUB_CHANGE_KINDS,
            frozenset({
                HUB_CHANGED, "scope_hub_added", "cluster_edge_hub_added", "cluster_edge_hub_removed",
                "assignment_hub_changed", "assignment_hub_removed", "assignment_hub_added", "assignment_hub_moved",
                "user_hub_added",  # a person made in the Hub (middleware phase C-4)
            }),
        )


if __name__ == "__main__":
    phase6.unittest.main()
