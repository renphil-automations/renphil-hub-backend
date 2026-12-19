"""The Airtable sync's answer history (AI Docs/plan_airtable_answer_history_2026-12-19.md,
phase H-1): `GET /v2/airtable-sync/answers` (§4) and the log row of a click
that changed Airtable but did not finish (§5).

Everything runs on an in-memory database and the in-memory middleware
(tests/airtable_sync_fake_middleware.py): nothing leaves the process.
"""
from __future__ import annotations

import unittest
from datetime import date
from unittest import mock

from tests import test_airtable_sync_phase6 as phase6  # isort: skip

import requests  # noqa: E402

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2  # noqa: E402
from app.services.airtable_sync import resolutions, runs_service, sent_markers  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError  # noqa: E402
from tests.test_airtable_sync_phase10 import JobFixture  # noqa: E402
from tests.test_airtable_sync_phase6 import ADMIN_EMAIL, MEMBER_EMAIL, T_PROGRAMS, U, SyncFixture  # noqa: E402
from tests.test_airtable_sync_two_way_assignment_rows import CONFIRM, P3, MoveFixture, RowsFixture  # noqa: E402
from tests.test_airtable_sync_two_way_assignments import P1, key  # noqa: E402
from tests.test_airtable_sync_two_way_scopes import C_AI, P_ALIAS, P_SCI, ScopeFixture  # noqa: E402

URL = "/v2/airtable-sync/answers"
OTHER = "other.admin@renphil.org"


class Answers:
    """Reading the endpoint, for any fixture with a client."""

    def page(self, **params) -> dict:
        res = self.client.get(URL, params=params, headers=self.auth(ADMIN_EMAIL))  # type: ignore[attr-defined]
        self.assertEqual(res.status_code, 200, res.text)  # type: ignore[attr-defined]
        return res.json()["data"]

    def entries(self, **params) -> list[dict]:
        return self.page(**params)["entries"]

    def of(self, item: AirtableSyncItemV2, **params) -> list[dict]:
        """One item's entries (a fixture may answer others on the way)."""
        return [e for e in self.entries(**params) if e["item_id"] == item.id]

    def partial_rows(self, item_id: int) -> list[AirtableSyncLogV2]:
        self.db.expire_all()  # type: ignore[attr-defined]
        return (
            self.db.query(AirtableSyncLogV2)  # type: ignore[attr-defined]
            .filter_by(resolution_item_id=item_id, action=sent_markers.ACTION_PARTIAL)
            .all()
        )


# ---------------------------------------------------------
# Plain answers (1-way): what is listed, filters, pages
# ---------------------------------------------------------


class ListTests(Answers, SyncFixture):
    def setUp(self) -> None:
        super().setUp()
        self.run_sync()
        self.conflicts = self.items("field_conflict", rid=U(2))
        self.assertGreaterEqual(len(self.conflicts), 2)

    def row(self, subject: str = "Someone", **kw) -> AirtableSyncLogV2:
        """A hand-made history row."""
        values = {
            "run_id": None, "entity": "user", "action": "item_resolved", "subject": subject,
            "actor_email": ADMIN_EMAIL, "new_value": '{"applied": true, "choice": "skip", "data": null}', **kw,
        }
        row = AirtableSyncLogV2(**values)
        self.db.add(row)
        self.db.commit()
        return row

    def test_nothing_answered_yet(self) -> None:
        self.assertTrue(self.db.query(AirtableSyncLogV2).count())  # the run logged, nobody answered
        self.assertEqual(self.page(), {"entries": [], "next_cursor": None, "users": []})

    def test_one_entry_with_what_the_admin_saw_and_did(self) -> None:
        first = self.conflicts[0]
        out = self.resolved_ok(first.id, "accept_airtable")
        (entry,) = self.entries()
        self.assertEqual(
            (entry["user_email"], entry["result"], entry["choice"], entry["item_id"], entry["kind"], entry["field"]),
            (ADMIN_EMAIL, "answered", "accept_airtable", first.id, "field_conflict", first.field),
        )
        self.assertEqual((entry["subject"], entry["entity"], entry["airtable_record_id"]), (first.subject, "user", U(2)))
        self.assertEqual((entry["payload"]["hub"], entry["payload"]["airtable"]), (first.payload["hub"], first.payload["airtable"]))
        # The outcome, as the click answered it: it waits for the other conflict.
        self.assertEqual(entry["outcome"], out["outcome"])
        self.assertFalse(entry["outcome"]["applied"])
        self.assertTrue(entry["created_at"])

    def test_a_bulk_answer_is_one_entry_per_item_newest_first(self) -> None:
        self.answer_fields(U(2), "accept_airtable")
        entries = self.entries()
        self.assertEqual([e["item_id"] for e in entries], [i.id for i in reversed(self.conflicts)])
        self.assertEqual([e["id"] for e in entries], sorted((e["id"] for e in entries), reverse=True))
        self.assertTrue(entries[0]["outcome"]["applied"])  # the last answer applies them all
        # The changes it made are not entries of their own.
        self.assertTrue([r for r in self.logs() if r.action == "field_updated"])

    def test_items_a_run_closed_are_not_answers(self) -> None:
        for item in self.conflicts:  # the Hub gets Airtable's values by hand: nothing left to ask
            value = item.payload["airtable"]
            self.edit_user(self.bo, **{item.field: date.fromisoformat(value) if item.field == "start_date" else value})
        self.run_sync()
        closed = [i for i in self.items(status="resolved") if i.resolution == "auto_closed"]
        self.assertEqual([i.id for i in closed], [i.id for i in self.conflicts])
        self.assertEqual(self.entries(), [])

    def test_a_runs_own_rows_are_never_listed(self) -> None:
        run = self.run_sync()
        for action in ("item_resolved", *runs_service.UNFINISHED):
            self.row(action=action, run_id=run.id)
        self.assertEqual(self.entries(), [])

    def test_the_user_filter_and_the_list_of_users(self) -> None:
        self.row("A")
        self.row("B", actor_email=OTHER)
        self.row("C", actor_email=None)
        self.assertEqual([e["subject"] for e in self.entries(user=f" {OTHER.upper()} ")], ["B"])
        self.assertEqual(self.entries(user="other.admin"), [])  # the whole address, never a part
        self.assertEqual(self.page()["users"], sorted([ADMIN_EMAIL, OTHER]))
        self.assertEqual(self.page(user=OTHER)["users"], sorted([ADMIN_EMAIL, OTHER]))  # whatever the filters

    def test_the_answer_filter(self) -> None:
        self.resolved_ok(self.conflicts[0].id, "accept_airtable")
        self.resolved_ok(self.conflicts[1].id, "keep_current")
        self.assertEqual([e["item_id"] for e in self.entries(choice="accept_airtable")], [self.conflicts[0].id])
        self.assertEqual([e["item_id"] for e in self.entries(choice="keep_current")], [self.conflicts[1].id])
        self.assertEqual(self.entries(choice="accept_hub"), [])
        self.assertEqual(self.entries(choice="keep_current", user=OTHER), [])  # filters add up

    def test_the_text_search(self) -> None:
        self.row("Ada Lovelace", airtable_record_id="recADA00000000001")
        self.row("100% Remote", actor_email=OTHER)
        self.row("1000 Remote")
        self.assertEqual([e["subject"] for e in self.entries(q=" lovelace ")], ["Ada Lovelace"])
        self.assertEqual([e["subject"] for e in self.entries(q="recada")], ["Ada Lovelace"])
        self.assertEqual([e["subject"] for e in self.entries(q="other.admin")], ["100% Remote"])
        self.assertEqual([e["subject"] for e in self.entries(q="100%")], ["100% Remote"])  # % is text here

    def test_pages_lose_and_repeat_nothing(self) -> None:
        made = [self.row(f"Row {n}").id for n in range(5)]
        seen, cursor, pages = [], None, []
        while True:
            page = self.page(limit=2, **({"cursor": cursor} if cursor is not None else {}))
            pages.append(page)
            seen += [e["id"] for e in page["entries"]]
            if cursor is None:
                self.row("Arrived meanwhile")  # newer: never on an older page
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(seen, list(reversed(made)))
        self.assertEqual([p["users"] for p in pages], [[ADMIN_EMAIL], None, None])  # the first page only

    def test_a_full_last_page_has_no_next(self) -> None:
        for n in range(2):
            self.row(f"Row {n}")
        self.assertIsNone(self.page(limit=2)["next_cursor"])

    def test_a_value_that_cant_be_read_hides_nothing(self) -> None:
        for value in ("{not json", "[1]", '"text"', None):
            self.row(new_value=value)
        entries = self.entries()
        self.assertEqual([(e["outcome"], e["choice"]) for e in entries], [(None, None)] * 4)

    def test_an_answer_whose_item_is_gone(self) -> None:
        self.resolved_ok(self.conflicts[0].id, "accept_airtable")
        self.db.query(AirtableSyncItemV2).filter_by(id=self.conflicts[0].id).delete()
        self.db.commit()
        (entry,) = self.entries()
        self.assertEqual(
            (entry["item_id"], entry["kind"], entry["choice"], entry["payload"], entry["resolution_data"]),
            (None, "field_conflict", "accept_airtable", None, None),
        )

    def test_hub_admins_only(self) -> None:
        self.assertEqual(self.client.get(URL, headers=self.auth(MEMBER_EMAIL)).status_code, 403)
        self.assertIn(self.client.get(URL).status_code, (401, 403))

    def test_limits(self) -> None:
        for params in ({"limit": 0}, {"limit": 201}, {"cursor": -1}):
            self.assertEqual(self.client.get(URL, params=params, headers=self.auth(ADMIN_EMAIL)).status_code, 422, params)


# ---------------------------------------------------------
# Accept Hub: what was sent, and what was only simulated
# ---------------------------------------------------------


class SentTests(Answers, ScopeFixture):
    def renamed(self) -> AirtableSyncItemV2:
        self.synced()
        self.rename_hub(P_SCI, "Space Sciences")
        self.sync()
        return self.item("scope_name_hub_changed", P_SCI)

    def test_a_write_is_listed_with_its_result(self) -> None:
        item = self.renamed()
        self.switch_scopes()
        self.answer_ok(item.id)
        (entry,) = self.entries(sent_only=True)
        self.assertEqual((entry["item_id"], entry["choice"], entry["result"]), (item.id, "accept_hub", "answered"))
        self.assertEqual(entry["outcome"]["airtable"]["write"], "written")
        self.assertEqual((entry["resolution_data"]["airtable_before"], entry["resolution_data"]["sent"]), ("Space Science", "Space Sciences"))
        self.sync()  # the run that confirms it adds nothing
        self.assertEqual(len(self.entries()), 1)

    def test_a_simulated_write_and_a_kept_value_are_not_sent(self) -> None:
        item = self.renamed()
        self.answer_ok(item.id)  # the switch is off
        self.assertEqual(self.entries()[0]["outcome"]["airtable"]["write"], "simulated")
        self.assertEqual(self.entries(sent_only=True), [])
        self.rename_hub(P_SCI, "Space Sciences 2")
        self.sync()
        self.answer_ok(self.item("scope_name_hub_changed", P_SCI).id, "keep_hub")
        self.assertEqual([e["choice"] for e in self.entries()], ["keep_hub", "accept_hub"])
        self.assertEqual(self.entries(sent_only=True), [])

    def test_a_refused_click_is_not_listed(self) -> None:
        item = self.renamed()
        self.switch_scopes()
        self.sink.fail["PATCH"] = 422
        self.assertEqual(self.resolve_with(item.id, "accept_hub").status_code, 409)
        self.assertEqual(self.entries(), [])


# ---------------------------------------------------------
# Clicks that changed Airtable but did not finish (§5)
# ---------------------------------------------------------


class PartialRenameTests(Answers, ScopeFixture):
    def renamed_cluster(self) -> AirtableSyncItemV2:
        self.synced()
        self.rename_hub(C_AI, "AI4Science")
        self.sync()
        self.sink.calls.clear()
        return self.item("scope_name_hub_changed", C_AI)

    def test_the_cluster_renamed_and_its_programs_row_not(self) -> None:
        item = self.renamed_cluster()
        self.switch_scopes()
        self.sink.fail_at[("PATCH", 1)] = 500
        detail = self.refused(item.id, "alias_write_failed")
        self.assertEqual((detail["written"], detail["first_write"]), ([C_AI], "written"))  # the refusal is as before
        (entry,) = self.entries()
        self.assertEqual(
            (entry["result"], entry["choice"], entry["user_email"], entry["item_id"], entry["kind"]),
            ("partial", "accept_hub", ADMIN_EMAIL, item.id, "scope_name_hub_changed"),
        )
        self.assertEqual((entry["entity"], entry["airtable_record_id"]), ("cluster", C_AI))
        self.assertEqual(
            {k: entry["outcome"][k] for k in ("name", "written", "failed", "cause", "unclear")},
            {"name": "AI4Science", "written": [C_AI], "failed": P_ALIAS, "cause": "middleware_failed", "unclear": True},
        )
        self.assertEqual(len(self.entries(sent_only=True)), 1)
        self.assertEqual(len(self.entries(choice="accept_hub")), 1)
        self.assertEqual(self.entries(choice="keep_hub"), [])
        # Answering again finishes it: both are history, the newest first.
        self.answer_ok(item.id)
        self.assertEqual([e["result"] for e in self.entries()], ["answered", "partial"])
        self.assertIsNone(self.entries()[1]["resolution_data"])  # the later answer's, not this click's

    def test_the_programs_row_clearly_refused(self) -> None:
        item = self.renamed_cluster()
        self.switch_scopes()
        self.sink.fail_at[("PATCH", 1)] = 422
        self.refused(item.id, "alias_write_failed")
        (entry,) = self.entries()
        self.assertEqual((entry["outcome"]["cause"], entry["outcome"]["unclear"]), ("invalid_value", False))

    def test_the_first_write_refused_changed_nothing(self) -> None:
        item = self.renamed_cluster()
        self.switch_scopes()
        self.sink.fail["PATCH"] = 422
        self.refused(item.id, "invalid_value")
        self.assertEqual((self.partial_rows(item.id), self.entries()), ([], []))

    def test_the_first_write_lost_is_one_unconfirmed_row(self) -> None:
        item = self.renamed_cluster()
        self.switch_scopes()
        self.sink.fail["PATCH"] = 502
        self.refused(item.id, "middleware_failed")
        self.assertEqual([(e["result"], e["outcome"]["target"]) for e in self.entries()], [("unconfirmed", "clusters")])

    def test_a_simulated_first_write_changed_nothing(self) -> None:
        item = self.renamed_cluster()  # the switch is off
        reads = []

        def on_get(entity, *_rest) -> None:
            reads.append(entity)
            if reads.count("programs") == 2:  # 1: the click's read of both rows; 2: the one just before the write
                self.air(T_PROGRAMS, P_ALIAS)["Name"] = "Changed meanwhile"

        self.sink.on_get = on_get
        detail = self.refused(item.id, "alias_write_failed")
        self.assertEqual(detail["first_write"], "simulated")
        self.assertEqual((self.partial_rows(item.id), self.entries()), ([], []))


class PartialMoveTests(Answers, MoveFixture):
    def test_the_new_row_made_and_the_old_one_not_deleted(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.sink.fail["DELETE"] = 401
        self.refused(item.id, "move_delete_failed", CONFIRM)
        new_row = self.air_rows(1, P3)[0]["id"]
        (entry,) = self.of(item, sent_only=True)
        self.assertEqual((entry["result"], entry["user_email"], entry["kind"]), ("partial", ADMIN_EMAIL, "assignment_hub_moved"))
        self.assertEqual(entry["airtable_record_id"], key(1))
        self.assertEqual(
            (entry["outcome"]["created"], entry["outcome"]["row_id"], entry["outcome"]["to"], entry["outcome"]["cause"]),
            (True, new_row, key(1, P3), "middleware_key_refused"),
        )
        self.assertEqual(entry["outcome"]["to_program"], item.payload["move"]["program_name"])
        self.assertIs(entry["outcome"]["unclear"], False)  # refused: the old row is still there
        # A retry that fails the same way made nothing new: no second row.
        self.refused(item.id, "move_delete_failed", CONFIRM)
        self.assertEqual(len(self.partial_rows(item.id)), 1)
        # Finished at last.
        self.sink.fail.clear()
        self.answer_ok(item.id, data=CONFIRM)
        self.assertEqual([e["result"] for e in self.of(item)], ["answered", "partial"])
        self.assertEqual((len(self.air_rows(1, P1)), len(self.air_rows(1, P3))), (0, 1))

    def test_a_failed_create_changed_nothing(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.sink.fail["POST"] = 422
        self.refused(item.id, "invalid_value", CONFIRM)
        self.assertEqual((self.partial_rows(item.id), self.of(item)), ([], []))

    def test_a_simulated_move_is_one_plain_answer(self) -> None:
        item, _aid = self.moved()
        self.answer_ok(item.id, data=CONFIRM)
        (entry,) = self.of(item)
        self.assertEqual((entry["result"], entry["outcome"]["airtable"]["write"]), ("answered", "simulated"))
        self.assertEqual((self.partial_rows(item.id), self.of(item, sent_only=True)), ([], []))


class UnclearTests(Answers, RowsFixture):
    def test_a_create_with_no_clear_reply(self) -> None:
        item, _aid = self.added()
        self.switch()
        self.sink.fail["POST"] = requests.Timeout("no answer")
        self.refused(item.id, "outcome_unknown")
        (entry,) = self.entries(sent_only=True)
        self.assertEqual(
            (entry["result"], entry["choice"], entry["user_email"], entry["item_id"], entry["kind"]),
            ("unclear", "accept_hub", ADMIN_EMAIL, item.id, "assignment_hub_added"),
        )
        self.assertEqual(entry["subject"], item.subject)


class UnconfirmedTests(Answers, ScopeFixture):
    """A change with no clear reply. Each kind's own click test checks that
    it saves the row (two_way_scopes, _assignments, _cluster_links)."""

    def test_a_change_with_no_clear_reply_then_a_later_answer(self) -> None:
        self.synced()
        self.rename_hub(P_SCI, "Space Sciences")
        self.sync()
        item = self.item("scope_name_hub_changed", P_SCI)
        self.switch_scopes()
        self.sink.fail["PATCH"] = requests.exceptions.ReadTimeout("no answer")
        detail = self.refused(item.id, "write_unconfirmed")
        self.assertEqual(detail["cause"], "timeout")  # the refusal is as before
        (entry,) = self.entries(sent_only=True, choice="accept_hub", user=ADMIN_EMAIL)
        self.assertEqual(
            (entry["result"], entry["choice"], entry["item_id"], entry["kind"], entry["entity"], entry["airtable_record_id"]),
            ("unconfirmed", "accept_hub", item.id, "scope_name_hub_changed", "program", P_SCI),
        )
        self.assertEqual((entry["subject"], entry["resolution_data"]), (item.subject, None))
        self.assertEqual((entry["outcome"]["target"], entry["outcome"]["cause"]), ("programs", "timeout"))
        self.sink.fail.clear()
        self.answer_ok(item.id)
        self.assertEqual([e["result"] for e in self.entries()], ["answered", "unconfirmed"])

    def test_a_server_error_or_a_lost_connection(self) -> None:
        self.synced()
        self.rename_hub(P_SCI, "Space Sciences")
        self.sync()
        item = self.item("scope_name_hub_changed", P_SCI)
        self.switch_scopes()
        for n, (failure, code, why) in enumerate((
            (502, "middleware_failed", {"cause": "status", "status": 502}),
            (504, "middleware_failed", {"cause": "status", "status": 504}),
            (requests.exceptions.ConnectionError("reset"), "airtable_unreachable", {"cause": "connection"}),
        ), start=1):
            self.sink.fail["PATCH"] = failure
            detail = self.refused(item.id, code)  # the refusal is as before
            self.assertNotIn("may_be_applied", detail)
            entries = self.entries(sent_only=True)
            self.assertEqual((len(entries), entries[0]["result"], entries[0]["user_email"]), (n, "unconfirmed", ADMIN_EMAIL))
            self.assertEqual(entries[0]["outcome"].items() & why.items(), why.items())
            self.assertEqual((entries[0]["outcome"]["target"], "row_id" in entries[0]["outcome"]), ("programs", True))
        self.db.expire_all()
        self.assertEqual(self.item("scope_name_hub_changed", P_SCI).status, "open")


class UnconfirmedDeleteTests(Answers, MoveFixture):
    def test_the_delete_of_a_moves_retry(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.sink.fail["DELETE"] = 401  # the first click: new row made, old one refused
        self.refused(item.id, "move_delete_failed", CONFIRM)
        self.sink.fail["DELETE"] = requests.Timeout("no answer")  # the retry: the delete is all it sends
        self.assertEqual(self.refused(item.id, "move_delete_failed", CONFIRM)["cause"], "write_unconfirmed")
        self.assertEqual([e["result"] for e in self.of(item)], ["unconfirmed", "partial"])
        self.assertEqual(self.of(item)[0]["outcome"]["cause"], "timeout")

    def test_a_first_click_is_one_partial_row_that_says_why(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.sink.fail["DELETE"] = requests.Timeout("no answer")
        self.refused(item.id, "move_delete_failed", CONFIRM)
        (entry,) = self.of(item)
        self.assertEqual((entry["result"], entry["outcome"]["cause"]), ("partial", "write_unconfirmed"))
        self.assertIs(entry["outcome"]["unclear"], True)

    def test_a_move_whose_delete_is_answered_502_twice(self) -> None:
        item, _aid = self.moved()
        self.switch()
        self.sink.fail["DELETE"] = 502
        self.assertEqual(self.refused(item.id, "move_delete_failed", CONFIRM)["cause"], "middleware_failed")
        (entry,) = self.of(item)
        self.assertEqual((entry["result"], entry["outcome"]["unclear"]), ("partial", True))
        self.refused(item.id, "move_delete_failed", CONFIRM)  # the retry: the delete is all it sends
        self.assertEqual([e["result"] for e in self.of(item)], ["unconfirmed", "partial"])
        self.assertEqual((self.of(item)[0]["outcome"]["cause"], self.of(item)[0]["outcome"]["status"]), ("status", 502))


# ---------------------------------------------------------
# Every caller that rolls an answer back keeps what it left (review, 2026-12-20)
# ---------------------------------------------------------


class AfterRollbackTests(Answers, JobFixture):
    """`resolutions.keep_after_rollback`: the route, the bulk loop and the
    background job all save what a refused answer left in Airtable, and a
    save that fails never hides the refusal."""

    def refusing(self, hook=None):
        """Every answer is refused as a lost change would be, with a row to keep."""

        def refuse(_db, item_id, **_kw):
            exc = AirtableSyncError("middleware_failed", "The middleware answered HTTP 502.")

            def keep(session) -> None:
                session.add(AirtableSyncLogV2(
                    run_id=None, resolution_item_id=item_id, entity="user", action=sent_markers.ACTION_UNCONFIRMED,
                    actor_email=ADMIN_EMAIL, subject="Someone", new_value='{"target": "users", "cause": "status"}',
                ))

            exc.after_rollback = hook or keep
            raise exc

        return mock.patch.object(resolutions, "resolve_item", refuse)

    def kept(self) -> list[tuple]:
        return [(e["result"], e["item_id"], e["payload"]) for e in self.entries()]

    def test_the_bulk_loop_keeps_it(self) -> None:
        with self.refusing():
            data = self.bulk_ok({"item_ids": self.conflicts, "choice": "keep_current"})
        self.assertEqual((data["failed"]["code"], data["resolved"]), ("middleware_failed", []))
        # The item is still open: its payload is not this click's to show.
        self.assertEqual(self.kept(), [("unconfirmed", min(self.conflicts), None)])

    def test_the_background_job_keeps_it(self) -> None:
        with self.refusing():
            job = self.start_ok()
        self.assertEqual((job["status"], job["failed"]["code"]), ("failed", "middleware_failed"))
        self.assertEqual(self.kept(), [("unconfirmed", min(self.conflicts), None)])

    def test_a_save_that_fails_never_hides_the_refusal(self) -> None:
        def bad_row(session) -> None:  # the commit refuses it (the entity's check)
            session.add(AirtableSyncLogV2(run_id=None, entity="nope", action=sent_markers.ACTION_UNCONFIRMED))

        def boom(_session) -> None:
            raise RuntimeError("secret text")

        for hook, kind in ((boom, "RuntimeError"), (bad_row, "IntegrityError")):
            with self.refusing(hook), self.assertLogs(resolutions.logger, "ERROR") as logged:
                res = self.resolve(self.conflicts[0], "keep_current")
            self.assertEqual((res.status_code, res.json()["detail"]["code"]), (409, "middleware_failed"), res.text)
            self.assertIn(kind, logged.output[0])
            self.assertNotIn("secret text", logged.output[0])
            self.assertEqual(self.entries(), [])
        # The session still works: the same item is answered afterwards.
        self.assertEqual(self.resolve(self.conflicts[0], "keep_current").status_code, 200)
        self.assertEqual(len(self.entries()), 1)

    def test_nothing_to_keep_is_nothing_done(self) -> None:
        resolutions.keep_after_rollback(self.db, AirtableSyncError("invalid_choice", "No."))
        self.assertEqual(self.entries(), [])


del SyncFixture, ScopeFixture, MoveFixture, RowsFixture, JobFixture  # fixtures only: not this module's tests

if __name__ == "__main__":
    unittest.main()
