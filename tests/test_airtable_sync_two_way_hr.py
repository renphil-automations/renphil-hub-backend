"""Airtable sync, 2-way phase 2W-3 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.2 to §5.5, §5.9, §5.12, §7; §9 rows Mode, 1-way untouched, Rule 1, Rule 2,
The click, HR fields, The switches, Secrets, `hub:` records): Accept Hub on HR
fields.

  - `accept_hub` is offered only in 2-way, only on `field_conflict` (not
    headshot / is_fellow / name; not a blank Hub Work Email) and on E1, and
    gained or lost with the mode at read time
  - one click: fresh Hub state, the live Airtable read (stale → 409, already
    equal → no write), blank values (confirm_clear; Work Email never), the
    Work Email duplicate check, the write (live) or its simulation (switch
    off), `hub_sent`, the log rows; zero and two matching rows; nothing
    committed when the write fails; the write happens before the commit
  - Rule 1: the base stays at Airtable's OLD value; the next run's three
    outcomes (still old → Hub kept, the value arrived → agreed, a third
    value → conflict); a remembered accept_hub makes no Airtable call
  - Rule 2: `airtable_write_pending` while Airtable lags, then
    `airtable_write_confirmed` and the entry cleared; dropped after a further
    Hub change
  - the old bulk-resolve route refuses accept_hub (409), and so does the
    background job until 2W-10; `writeback` in the status payload
  - the `hub:` records: their own entities, never seen by the Users step

Reuses phase 6's fixture (real runner and steps, a fake Airtable reader, the
real router). The Airtable WRITE side is the real middleware sink over an
in-memory middleware (tests/airtable_sync_fake_middleware.py) that serves the
same tables the fake reader serves, so a live write is what the next run
reads. Nothing is ever sent.

C-2 (middleware plan §5): Accept Hub on HR fields is WITHDRAWN (the middleware
has no update for the Users table). The click is refused up front and no
longer offered: `HrAcceptHubWithdrawnTests`. The tests that pinned the HR
click itself are skipped, not deleted, each with the rule it pinned.
"""

from __future__ import annotations

import logging
from datetime import date

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import ADMIN_EMAIL, BASE, PAT, T_ROLES, T_USERS, U  # noqa: E402

import requests  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.db_v2.models.airtable_sync import (  # noqa: E402
    AirtableSyncItemV2,
    AirtableSyncLogV2,
    AirtableSyncRecordV2,
)
from app.services.airtable_sync import two_way  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError, get_settings_row  # noqa: E402
from scripts import migrate_airtable_sync_two_way as migration  # noqa: E402
from tests.airtable_sync_fake_middleware import install  # noqa: E402

def R(n: int) -> str:
    """A Users "Record ID" the writer accepts (`^rec[A-Za-z0-9]{14}$`)."""
    return f"recUSER{n:010d}"


def http_error(status: int, text: str = "") -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response._content = text.encode()
    return requests.HTTPError(f"{status} Client Error: {text}", response=response)


class TwoWayHrFixture(phase6.SyncFixture):
    """Phase 6's people (Ada signed in and agreeing, Bo differing on First
    Name and StartDate, Cy new), with record ids the writer accepts, the
    in-memory middleware as the write side (`self.sink`), and the mode set
    per test."""

    def setUp(self) -> None:
        super().setUp()
        remap = {U(n): R(n) for n in range(1, 10)}
        for r in self.tables[T_USERS]["records"]:
            r["fields"]["Record ID"] = remap[r["fields"]["Record ID"]]
        for r in self.tables[T_ROLES]["records"]:
            r["fields"]["Employee Record ID"] = remap[r["fields"]["Employee Record ID"]]
        self.sink = install(self, self.tables, self.settings)

    # ── helpers ──────────────────────────────────────────────────────────

    def at(self, n: int) -> dict:
        for r in self.tables[T_USERS]["records"]:
            if r["fields"].get("Record ID") == R(n):
                return r["fields"]
        raise KeyError(n)

    def set_mode(self, mode: str = "two_way") -> None:
        self.db.expire_all()
        get_settings_row(self.db).sync_mode = mode
        self.db.commit()

    def switch_users(self, on: bool = True) -> None:
        self.settings.AIRTABLE_SYNC_WRITE_USERS = on

    def resolve_with(self, item_id: int, choice: str, data: dict | None = None):
        body = {"choice": choice} if data is None else {"choice": choice, "data": data}
        return self.client.post(f"/v2/airtable-sync/items/{item_id}/resolve", json=body, headers=self.auth(ADMIN_EMAIL))

    def accept_hub_ok(self, item_id: int, data: dict | None = None) -> dict:
        res = self.resolve_with(item_id, "accept_hub", data)
        self.assertEqual(res.status_code, 200, res.text)
        self.db.expire_all()
        return res.json()["data"]

    def accept_hub_refused(self, item_id: int, code: str, data: dict | None = None) -> dict:
        res = self.resolve_with(item_id, "accept_hub", data)
        self.assertEqual(res.status_code, 409, res.text)
        detail = res.json()["detail"]
        self.assertEqual(detail["code"], code, detail)
        self.db.expire_all()
        return detail

    def listed_choices(self, item_id: int) -> list[str]:
        res = self.client.get("/v2/airtable-sync/items", params={"status": "all"}, headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 200, res.text)
        return next(i["choices"] for i in res.json()["data"]["items"] if i["id"] == item_id)

    def two_way_logs(self, rid: str | None = None) -> list[AirtableSyncLogV2]:
        self.db.expire_all()
        q = self.db.query(AirtableSyncLogV2).filter(AirtableSyncLogV2.action.like("airtable_%"))
        if rid:
            q = q.filter(AirtableSyncLogV2.airtable_record_id == rid)
        return q.order_by(AirtableSyncLogV2.id).all()

    def assert_nothing_committed(self, item_id: int, rid: str) -> None:
        self.db.expire_all()
        item = self.db.get(AirtableSyncItemV2, item_id)
        self.assertEqual((item.status, item.resolution), ("open", None))
        record = self.record(rid)
        self.assertIsNone(record.hub_sent if record is not None else None)
        self.assertEqual(self.two_way_logs(rid), [])
        self.assertEqual(self.db.query(AirtableSyncLogV2).filter_by(resolution_item_id=item_id).count(), 0)

    def first_run_two_way(self) -> None:
        """2-way, first run: Bo held by two first-link conflicts."""
        self.set_mode()
        self.run_sync()
        self.sink.calls.clear()

    def linked_and_agreed(self) -> None:
        """First run and Bo's conflicts answered with Keep current, then
        2-way: Ada and Bo linked with a full base, Cy created."""
        self.run_sync()
        self.answer_fields(R(2), "keep_current")
        self.set_mode()
        self.sink.calls.clear()


# ─────────────────────────────────────────────────────────────────────────────
# What is offered
# ─────────────────────────────────────────────────────────────────────────────


class OfferRuleTests(phase6.unittest.TestCase):
    def item(self, kind: str, field: str = "", hub="h") -> AirtableSyncItemV2:
        return AirtableSyncItemV2(kind=kind, field=field, payload={"hub": hub, "airtable": "a"})

    def test_no_hr_field_conflict_is_offered(self) -> None:
        # C-2: the Hub can't change an HR field in Airtable, whatever the field.
        for field in ("first_name", "start_date", "employment_type", "birthday_shoutout_opt_out", "personal_email", "work_email",
                      "headshot", "is_fellow", "name", "not_an_hr_field"):
            self.assertFalse(two_way.offers_accept_hub(self.item("field_conflict", field)), field)
            self.assertFalse(two_way.offers_accept_hub(self.item("field_conflict", field, hub=None)), field)

    def test_a_work_email_change_is_never_offered(self) -> None:
        self.assertFalse(two_way.offers_accept_hub(self.item("work_email_change_signed_in", hub=None)))
        self.assertFalse(two_way.offers_accept_hub(self.item("work_email_change_signed_in")))
        # The item is still known as an HR item (for the refusal's text).
        self.assertEqual(two_way.hr_field_of(self.item("work_email_change_signed_in")), "work_email")
        self.assertEqual(two_way.hr_field_of(self.item("field_conflict", "first_name")), "first_name")

    def test_other_kinds_are_not_offered_in_2w3(self) -> None:
        # Scope names are offered from 2W-4 (test_airtable_sync_two_way_scopes).
        for kind in ("assignment_conflict", "assignment_removed", "cluster_edge_removed", "email_taken", "possible_match"):
            self.assertFalse(two_way.offers_accept_hub(self.item(kind)), kind)


class ModeTests(TwoWayHrFixture):
    def test_one_way_never_offers_or_accepts_accept_hub(self) -> None:
        self.run_sync()
        item = self.item("field_conflict", R(2), "first_name")
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current"])
        self.accept_hub_refused(item.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id, R(2))

    def test_two_way_does_not_offer_it_on_an_hr_item_either(self) -> None:
        self.run_sync()
        item = self.item("field_conflict", R(2), "first_name")
        self.set_mode("two_way")
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current"])
        self.assertEqual(self.item("field_conflict", R(2), "first_name").payload["choices"], ["accept_airtable", "keep_current"])
        self.set_mode("one_way")
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current"])
        self.accept_hub_refused(item.id, "invalid_choice")

    @phase6.unittest.skip("C-2 removed: Accept Hub on an HR item (the resolve answer listing accept_hub on the person's other open HR items); survives as HrAcceptHubWithdrawnTests")
    def test_the_resolve_answer_lists_accept_hub_on_the_other_open_items(self) -> None:
        self.first_run_two_way()
        first = self.item("field_conflict", R(2), "first_name")
        out = self.accept_hub_ok(first.id)
        self.assertEqual(out["item"]["choices"], [])
        self.assertEqual([i["choices"] for i in out["open_items"]], [["accept_airtable", "keep_current", "accept_hub"]])

    def test_a_blank_hub_work_email_is_not_offered(self) -> None:
        # Bo has no Work Email in the Hub: linked by name, a first-link conflict.
        self.edit_user(self.bo, work_email=None)
        self.first_run_two_way()
        item = self.item("field_conflict", R(2), "work_email")
        self.assertEqual(self.listed_choices(item.id), ["accept_airtable", "keep_current"])
        self.accept_hub_refused(item.id, "invalid_choice")
        self.assertEqual(self.sink.calls, [])


# ─────────────────────────────────────────────────────────────────────────────
# One click (§5.4)
# ─────────────────────────────────────────────────────────────────────────────


class HrAcceptHubWithdrawnTests(TwoWayHrFixture):
    """C-2: the click refuses up front, with the approved text, before any
    read; nothing is offered, nothing is committed."""

    TEXT = "The Hub can't change HR fields in Airtable. Use Accept Airtable, or change the field in Airtable."

    def test_the_text(self) -> None:
        self.assertEqual(two_way.HR_ACCEPT_HUB_WITHDRAWN, self.TEXT)
        self.assertNotIn("\u2014", self.TEXT)

    def test_a_field_conflict_refuses_accept_hub_in_two_way(self) -> None:
        self.first_run_two_way()
        for live in (False, True):
            self.switch_users(live)
            for field in ("first_name", "start_date"):
                item = self.item("field_conflict", R(2), field)
                self.assertNotIn("accept_hub", self.listed_choices(item.id))
                detail = self.accept_hub_refused(item.id, "invalid_choice")
                self.assertEqual(detail["message"], self.TEXT)
                self.assertEqual(detail["choices"], ["accept_airtable", "keep_current"])
                self.assert_nothing_committed(item.id, R(2))
        self.assertEqual(self.sink.calls, [])  # not even a read
        self.assertEqual(self.at(2)["First Name"], "Bo")  # Airtable untouched
        self.assertEqual(self.user(self.bo).first_name, "Robert")

    def test_a_work_email_change_refuses_accept_hub_in_two_way(self) -> None:
        self.linked_and_agreed()
        self.at(1)["Work Email"] = "ada.new@renphil.org"
        self.run_sync()
        item = self.item("work_email_change_signed_in", R(1))
        self.assertEqual(self.listed_choices(item.id), ["apply_keep_alias", "apply_drop_old", "skip"])
        self.switch_users(True)
        detail = self.accept_hub_refused(item.id, "invalid_choice")
        self.assertEqual(detail["message"], self.TEXT)
        self.assertEqual(self.sink.calls, [])
        self.assertEqual(self.at(1)["Work Email"], "ada.new@renphil.org")
        self.assertEqual(self.item("work_email_change_signed_in", R(1)).status, "open")

    def test_the_core_refuses_whatever_calls_it(self) -> None:
        self.first_run_two_way()
        self.switch_users(True)
        item = self.item("field_conflict", R(2), "first_name")
        with self.assertRaises(AirtableSyncError) as ctx:
            two_way.accept_hub_hr(self.db, item, {}, settings=self.settings, log=lambda *a, **k: None, actor_email=ADMIN_EMAIL)
        self.assertEqual((ctx.exception.code, ctx.exception.message), ("invalid_choice", self.TEXT))
        self.assertEqual(self.sink.calls, [])

    def test_the_other_choices_still_work_in_two_way(self) -> None:
        self.first_run_two_way()
        self.resolved_ok(self.item("field_conflict", R(2), "first_name").id, "accept_airtable")
        self.resolved_ok(self.item("field_conflict", R(2), "start_date").id, "keep_current")
        self.assertEqual(self.user(self.bo).first_name, "Bo")
        self.assertEqual(self.sink.calls, [])


@phase6.unittest.skip("C-2 removed: the Accept Hub click on an HR field (fresh Hub state, the live Users read, the write or its simulation, hub_sent); survives as HrAcceptHubWithdrawnTests (the click is refused)")
class ClickTests(TwoWayHrFixture):
    def test_switch_off_simulates_and_records_hub_sent(self) -> None:
        self.first_run_two_way()
        item = self.item("field_conflict", R(2), "first_name")
        out = self.accept_hub_ok(item.id)
        # The write does not wait for the person's other open item (C4 is
        # only the Hub side).
        self.assertEqual(out["outcome"]["applied"], False)
        self.assertEqual(out["outcome"]["waiting_on"], ["field_conflict"])
        self.assertEqual(out["outcome"]["airtable"]["write"], "simulated")
        # One find, the schema, no write; Airtable untouched.
        self.assertEqual([c[0] for c in self.sink.calls], ["find", "schema"])
        self.assertIn("{Record ID} = 'recUSER0000000002'", self.sink.calls[0][2])
        self.assertEqual(self.at(2)["First Name"], "Bo")
        sent = self.record(R(2)).hub_sent["first_name"]
        self.assertEqual(
            {k: sent[k] for k in ("value", "sent", "airtable_before", "simulated", "by", "item_id", "table", "row_id")},
            {
                "value": "Robert", "sent": {"First Name": "Robert"}, "airtable_before": "Bo", "simulated": True,
                "by": ADMIN_EMAIL, "item_id": item.id, "table": "users", "row_id": "recAPIu2",
            },
        )
        resolved = self.db.get(AirtableSyncItemV2, item.id)
        self.assertEqual((resolved.status, resolved.resolution), ("resolved", "accept_hub"))
        self.assertEqual(
            resolved.resolution_data,
            {"field": "first_name", "sent": "Robert", "airtable_before": "Bo", "write": "simulated", "row_id": "recAPIu2"},
        )
        [log] = self.two_way_logs(R(2))
        self.assertEqual((log.action, log.field, log.old_value, log.actor_email), ("airtable_write_simulated", "first_name", "Bo", ADMIN_EMAIL))
        self.assertIsNone(log.run_id)
        self.assertEqual(log.resolution_item_id, item.id)
        self.assertIn('"First Name": "Robert"', log.new_value)

    def test_switch_on_writes_the_cell(self) -> None:
        self.first_run_two_way()
        self.switch_users(True)
        item = self.item("field_conflict", R(2), "start_date")
        out = self.accept_hub_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "written")
        self.assertEqual(self.sink.writes(), [("update", T_USERS, "recAPIu2", {"StartDate": "2023-06-01"})])
        self.assertEqual(self.at(2)["StartDate"], "2023-06-01")
        self.assertFalse(self.record(R(2)).hub_sent["start_date"]["simulated"])
        self.assertEqual([l.action for l in self.two_way_logs(R(2))], ["airtable_written"])

    def test_the_hub_side_is_keep_current_rule_1(self) -> None:
        self.first_run_two_way()
        self.switch_users(True)
        self.accept_hub_ok(self.item("field_conflict", R(2), "first_name").id)
        out = self.resolved_ok(self.item("field_conflict", R(2), "start_date").id, "keep_current")
        self.assertTrue(out["outcome"]["applied"])
        bo = self.user(self.bo)
        self.assertEqual((bo.airtable_record_id, bo.first_name), (R(2), "Robert"))  # the Hub is unchanged
        # The base is Airtable's OLD value, not what was sent.
        self.assertEqual(self.record(R(2)).base["first_name"], "Bo")

    def test_stale_hub_value(self) -> None:
        self.first_run_two_way()
        item = self.item("field_conflict", R(2), "first_name")
        self.edit_user(self.bo, first_name="Rob")
        detail = self.accept_hub_refused(item.id, "item_stale")
        self.assertEqual((detail["shown"], detail["now"]), ("Robert", "Rob"))
        self.assertEqual(self.sink.calls, [])  # refused before Airtable is read
        self.assert_nothing_committed(item.id, R(2))

    def test_stale_airtable_value(self) -> None:
        self.first_run_two_way()
        self.switch_users(True)
        item = self.item("field_conflict", R(2), "first_name")
        self.at(2)["First Name"] = "Bobby"  # changed in Airtable after the run
        detail = self.accept_hub_refused(item.id, "item_stale")
        self.assertEqual((detail["shown"], detail["now"]), ("Bo", "Bobby"))
        self.assertEqual(self.sink.writes(), [])
        self.assert_nothing_committed(item.id, R(2))

    def test_already_equal_writes_nothing(self) -> None:
        self.first_run_two_way()
        self.switch_users(True)
        item = self.item("field_conflict", R(2), "first_name")
        self.at(2)["First Name"] = "Robert"  # someone typed the Hub's value
        out = self.accept_hub_ok(item.id)
        self.assertEqual(out["outcome"]["airtable"]["write"], "already_equal")
        self.assertEqual(self.sink.writes(), [])
        self.assertIsNone(self.record(R(2)).hub_sent)
        self.assertEqual([l.action for l in self.two_way_logs(R(2))], ["airtable_already_equal"])

    def test_zero_matching_rows(self) -> None:
        self.first_run_two_way()
        item = self.item("field_conflict", R(2), "first_name")
        self.tables[T_USERS]["records"] = [r for r in self.tables[T_USERS]["records"] if r["id"] != "recAPIu2"]
        self.accept_hub_refused(item.id, "airtable_record_not_found")
        self.assert_nothing_committed(item.id, R(2))

    def test_two_matching_rows(self) -> None:
        self.first_run_two_way()
        item = self.item("field_conflict", R(2), "first_name")
        self.tables[T_USERS]["records"].append({"id": "recAPIdup", "fields": {"Record ID": R(2), "Name": "Bo"}})
        detail = self.accept_hub_refused(item.id, "airtable_record_ambiguous")
        self.assertEqual(sorted(detail["row_ids"]), ["recAPIdup", "recAPIu2"])
        self.assert_nothing_committed(item.id, R(2))

    def test_nothing_committed_when_the_write_fails(self) -> None:
        self.first_run_two_way()
        self.switch_users(True)
        item = self.item("field_conflict", R(2), "first_name")
        self.sink.fail["update"] = http_error(422, "INVALID_VALUE_FOR_COLUMN")
        detail = self.accept_hub_refused(item.id, "airtable_write_failed")
        self.assertEqual(detail["status"], 422)
        self.assert_nothing_committed(item.id, R(2))

    def test_the_write_is_made_before_the_commit(self) -> None:
        self.first_run_two_way()
        self.switch_users(True)
        item = self.item("field_conflict", R(2), "first_name")
        # One shared SQLite connection: a second session would see the
        # uncommitted rows, so the ORDER of the write and the commits is
        # recorded instead.
        events: list[str] = []
        self.sink.on_update = lambda: events.append("airtable_write")
        listener = lambda _conn: events.append("db_commit")  # noqa: E731
        phase6.event.listen(self.engine, "commit", listener)
        self.addCleanup(phase6.event.remove, self.engine, "commit", listener)
        self.accept_hub_ok(item.id)
        self.assertEqual(events[0], "airtable_write")  # nothing committed before the write
        self.assertIn("db_commit", events[1:])
        self.assertEqual(self.db.get(AirtableSyncItemV2, item.id).status, "resolved")

    def test_a_general_failure_is_a_409_and_commits_nothing(self) -> None:
        self.first_run_two_way()
        item = self.item("field_conflict", R(2), "first_name")
        self.sink.fail["find"] = http_error(401, "AUTHENTICATION_REQUIRED")
        self.accept_hub_refused(item.id, "airtable_token_refused")
        self.assert_nothing_committed(item.id, R(2))

    def test_users_table_not_configured(self) -> None:
        self.first_run_two_way()
        item = self.item("field_conflict", R(2), "first_name")
        self.settings.USERS_TABLE = " "
        detail = self.accept_hub_refused(item.id, "writeback_not_configured")
        self.assertEqual(detail["missing"], ["AIRTABLE_SYNC_WRITE_USERS_TABLE"])  # or its fallback, USERS_TABLE
        self.assertEqual(self.sink.calls, [])
        self.assert_nothing_committed(item.id, R(2))


# ─────────────────────────────────────────────────────────────────────────────
# HR fields (§5.5) and conversion (§5.9)
# ─────────────────────────────────────────────────────────────────────────────


@phase6.unittest.skip("C-2 removed: HR values sent by Accept Hub (confirm_clear, conversion by the live field type, the Work Email duplicate check, E1); survives as HrAcceptHubWithdrawnTests (the click is refused)")
class HrFieldTests(TwoWayHrFixture):
    def test_blank_hub_value_needs_confirm_clear(self) -> None:
        self.edit_user(self.bo, first_name=None)
        self.first_run_two_way()
        self.switch_users(True)
        item = self.item("field_conflict", R(2), "first_name")
        self.accept_hub_refused(item.id, "hub_value_blank")
        self.assert_nothing_committed(item.id, R(2))
        out = self.accept_hub_ok(item.id, {"confirm_clear": True})
        self.assertEqual(out["item"]["resolution_data"]["confirm_clear"], True)
        self.assertEqual(self.sink.writes(), [("update", T_USERS, "recAPIu2", {"First Name": None})])
        self.assertNotIn("First Name", self.at(2))

    def test_conversion_date_and_multi_in_the_hubs_order(self) -> None:
        self.linked_and_agreed()
        self.switch_users(True)
        # Both sides changed each field differently → conflicts on Ada.
        self.edit_user(self.ada, manager_tech_stack_selections="Figma, Slack", start_date=date(2020, 5, 4))
        self.at(1)["Manager Tech Stack Selections"] = ["Notion"]
        self.at(1)["StartDate"] = "2021-01-01"
        self.run_sync()
        for field in ("manager_tech_stack_selections", "start_date"):
            self.accept_hub_ok(self.item("field_conflict", R(1), field).id)
        self.assertEqual(
            self.sink.writes(),
            [
                ("update", T_USERS, "recAPIu1", {"Manager Tech Stack Selections": ["Figma", "Slack"]}),
                ("update", T_USERS, "recAPIu1", {"StartDate": "2020-05-04"}),
            ],
        )

    def test_checkbox_is_sent_as_a_boolean(self) -> None:
        self.linked_and_agreed()
        self.switch_users(True)
        # First link agreed true; the Hub unticks it and Airtable changes
        # another way: give the base another value so both differ.
        record = self.record(R(1))
        record.base = {**record.base, "birthday_shoutout_opt_out": None}
        self.db.commit()
        self.edit_user(self.ada, birthday_shoutout_opt_out=False)
        self.run_sync()
        item = self.item("field_conflict", R(1), "birthday_shoutout_opt_out")
        self.accept_hub_ok(item.id)
        self.assertEqual(self.sink.writes(), [("update", T_USERS, "recAPIu1", {"Birthday Shout-Out Opt-Out": False})])
        self.assertNotIn("Birthday Shout-Out Opt-Out", self.at(1))  # unticked = absent

    def test_an_invalid_option_is_refused_and_commits_nothing(self) -> None:
        self.linked_and_agreed()
        self.switch_users(True)
        self.edit_user(self.ada, manager_tech_stack_selections="Figma, Zoom")
        self.at(1)["Manager Tech Stack Selections"] = ["Notion"]
        self.run_sync()
        item = self.item("field_conflict", R(1), "manager_tech_stack_selections")
        detail = self.accept_hub_refused(item.id, "invalid_option")
        self.assertEqual(detail["value"], "Zoom")
        self.assertEqual(self.sink.writes(), [])
        self.assert_nothing_committed(item.id, R(1))

    def test_work_email_field_conflict_and_the_duplicate_check(self) -> None:
        self.linked_and_agreed()
        self.switch_users(True)
        self.edit_user(self.bo, work_email="robert@renphil.org")
        self.at(2)["Work Email"] = "bo2@renphil.org"
        self.run_sync()
        item = self.item("field_conflict", R(2), "work_email")
        # Another Airtable row holds the address (as its alias).
        self.at(3)["Alias Email"] = "Robert@RenPhil.org"
        detail = self.accept_hub_refused(item.id, "email_in_use_in_airtable")
        self.assertEqual(detail["email"], "robert@renphil.org")
        self.assertEqual(self.sink.writes(), [])
        self.assert_nothing_committed(item.id, R(2))
        del self.at(3)["Alias Email"]
        self.accept_hub_ok(item.id)
        finds = [c[2] for c in self.sink.calls if c[0] == "find"]
        self.assertTrue(any("LOWER(TRIM({Work Email}" in f and "'robert@renphil.org'" in f for f in finds), finds)
        self.assertEqual(self.sink.writes()[-1], ("update", T_USERS, "recAPIu2", {"Work Email": "robert@renphil.org"}))

    def test_e1_accept_hub_writes_and_stops_holding_the_person(self) -> None:
        self.linked_and_agreed()
        self.at(1)["Work Email"] = "ada.new@renphil.org"
        self.run_sync()
        item = self.item("work_email_change_signed_in", R(1))
        self.assertEqual(
            self.listed_choices(item.id), ["apply_keep_alias", "apply_drop_old", "skip", "accept_hub"]
        )
        self.switch_users(True)
        out = self.accept_hub_ok(item.id)
        self.assertTrue(out["outcome"]["applied"])  # not held any more
        self.assertEqual(self.sink.writes(), [("update", T_USERS, "recAPIu1", {"Work Email": "ada@renphil.org"})])
        self.assertEqual(self.user(self.ada).work_email, "ada@renphil.org")
        self.assertEqual(self.record(R(1)).base["work_email"], "ada.new@renphil.org")  # Rule 1
        # Next run: the write arrived → agreed, confirmed, nothing raised.
        self.sink.calls.clear()
        run = self.run_sync()
        self.assertEqual(self.items(rid=R(1)), [])
        self.assertEqual(self.record(R(1)).base["work_email"], "ada@renphil.org")
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_confirmed", rid=R(1))], ["work_email"])
        self.assertIsNone(self.record(R(1)).hub_sent)
        self.assertEqual(self.sink.calls, [])

    def test_e1_simulated_the_person_is_not_held_and_the_hub_kept(self) -> None:
        self.linked_and_agreed()
        self.at(1)["Work Email"] = "ada.new@renphil.org"
        self.run_sync()
        self.accept_hub_ok(self.item("work_email_change_signed_in", R(1)).id)
        self.at(1)["First Name"] = "Ada II"
        run = self.run_sync()
        ada = self.user(self.ada)
        self.assertEqual((ada.work_email, ada.first_name), ("ada@renphil.org", "Ada II"))  # not held
        self.assertEqual(self.items(rid=R(1)), [])
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_pending", rid=R(1))], ["work_email"])
        self.assertEqual(self.users_summary(run)["airtable_writes_pending"], 1)

    def test_e1_blank_hub_work_email_is_not_offered(self) -> None:
        item = AirtableSyncItemV2(kind="work_email_change_signed_in", field="", payload={"hub": None})
        self.assertFalse(two_way.offers_accept_hub(item))


# ─────────────────────────────────────────────────────────────────────────────
# The next runs: Rule 1 and Rule 2 (§5.3)
# ─────────────────────────────────────────────────────────────────────────────


@phase6.unittest.skip("C-2 removed: the runs after an HR Accept Hub (Rule 1 and Rule 2 for an HR field). No click can make such an entry any more; users_step still reads an OLD remembered accept_hub as keep_current, untested here: gone")
class NextRunTests(TwoWayHrFixture):
    def answer_bo(self, *, live: bool) -> None:
        self.first_run_two_way()
        self.switch_users(live)
        self.accept_hub_ok(self.item("field_conflict", R(2), "first_name").id)
        self.resolved_ok(self.item("field_conflict", R(2), "start_date").id, "keep_current")
        self.sink.calls.clear()

    def test_still_old_in_airtable_the_hub_is_kept_and_pending(self) -> None:
        self.answer_bo(live=False)
        run = self.run_sync()
        self.assertEqual(self.user(self.bo).first_name, "Robert")
        self.assertEqual(self.items(rid=R(2)), [])
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_pending", rid=R(2))], ["first_name"])
        self.assertEqual([l.field for l in self.logs(run, "hub_differs", rid=R(2))], ["start_date"])
        self.assertEqual(self.users_summary(run)["airtable_writes_pending"], 1)
        self.assertIn("first_name", self.record(R(2)).hub_sent)
        self.assertEqual(self.sink.calls, [])  # runs never write

    def test_the_write_arrived_agreed_and_confirmed(self) -> None:
        self.answer_bo(live=True)
        run = self.run_sync()
        self.assertEqual(self.record(R(2)).base["first_name"], "Robert")
        self.assertEqual(self.items(rid=R(2)), [])
        [confirmed] = self.logs(run, "airtable_write_confirmed", rid=R(2))
        self.assertEqual((confirmed.field, confirmed.old_value, confirmed.new_value), ("first_name", "Bo", "Robert"))
        self.assertEqual(self.users_summary(run)["airtable_writes_confirmed"], 1)
        self.assertIsNone(self.record(R(2)).hub_sent)
        self.assertEqual(self.sink.calls, [])

    def test_a_third_value_in_airtable_is_a_conflict(self) -> None:
        self.answer_bo(live=True)
        self.at(2)["First Name"] = "Bobby"
        self.run_sync()
        conflict = self.item("field_conflict", R(2), "first_name")
        self.assertEqual((conflict.payload["airtable"], conflict.payload["hub"]), ("Bobby", "Robert"))
        self.assertEqual(self.user(self.bo).first_name, "Robert")

    def test_a_further_hub_change_drops_the_entry(self) -> None:
        self.answer_bo(live=False)
        self.edit_user(self.bo, first_name="Rob")
        run = self.run_sync()
        self.assertEqual([l.field for l in self.logs(run, "airtable_write_superseded", rid=R(2))], ["first_name"])
        self.assertIsNone(self.record(R(2)).hub_sent)
        self.assertIn("first_name", {l.field for l in self.logs(run, "hub_differs", rid=R(2))})

    def test_a_preview_changes_no_hub_sent(self) -> None:
        self.answer_bo(live=True)
        before = dict(self.record(R(2)).hub_sent)
        run = self.run_sync(preview=True)
        self.assertEqual(self.record(R(2)).hub_sent, before)
        self.assertEqual(len(self.logs(run, "airtable_write_confirmed", rid=R(2))), 1)
        self.assertEqual(self.sink.calls, [])

    def test_remembered_accept_hub_never_calls_airtable(self) -> None:
        self.answer_bo(live=False)
        for _ in range(2):
            self.run_sync()
        self.set_mode("one_way")
        self.run_sync()
        self.assertEqual(self.sink.calls, [])
        self.assertEqual(self.user(self.bo).first_name, "Robert")

    def test_a_remembered_accept_hub_applies_as_keep_current_in_the_run(self) -> None:
        # Answer only first_name; start_date stays open → the person waits.
        # The run that sees the other item answered applies both.
        self.first_run_two_way()
        self.accept_hub_ok(self.item("field_conflict", R(2), "first_name").id)
        self.run_sync()  # still held by start_date
        self.assertIsNone(self.user(self.bo).airtable_record_id)
        self.resolved_ok(self.item("field_conflict", R(2), "start_date").id, "keep_current")
        self.assertEqual(self.user(self.bo).airtable_record_id, R(2))
        self.assertEqual(self.record(R(2)).base["first_name"], "Bo")


# ─────────────────────────────────────────────────────────────────────────────
# Bulk, status, secrets, hub: records, migration
# ─────────────────────────────────────────────────────────────────────────────


class BulkAndStatusTests(TwoWayHrFixture):
    def test_the_old_bulk_route_refuses_accept_hub(self) -> None:
        self.first_run_two_way()
        ids = [i.id for i in self.items("field_conflict", rid=R(2))]
        res = self.bulk({"item_ids": ids, "choice": "accept_hub"})
        self.assertEqual((res.status_code, res.json()["detail"]["code"]), (409, "accept_hub_not_in_bulk_resolve"))
        res = self.bulk({"run_id": self.items()[0].last_run_id, "choice": "accept_hub"})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(len(self.items("field_conflict", rid=R(2))), 2)
        self.assertEqual(self.sink.calls, [])

    def test_the_background_job_refuses_accept_hub_until_2w10(self) -> None:
        self.first_run_two_way()
        ids = [i.id for i in self.items("field_conflict", rid=R(2))]
        res = self.client.post("/v2/airtable-sync/bulk-jobs", json={"item_ids": ids, "choice": "accept_hub"}, headers=self.auth(ADMIN_EMAIL))
        self.assertEqual((res.status_code, res.json()["detail"]["code"]), (409, "accept_hub_bulk_not_available"))
        self.assertEqual(len(self.items("field_conflict", rid=R(2))), 2)

    def test_the_existing_bulk_choices_are_unchanged_in_two_way(self) -> None:
        self.first_run_two_way()
        self.answer_fields(R(2), "keep_current")
        self.assertEqual(self.user(self.bo).airtable_record_id, R(2))

    def test_status_writeback(self) -> None:
        def writeback():
            res = self.client.get("/v2/airtable-sync/status", headers=self.auth(ADMIN_EMAIL))
            self.assertEqual(res.status_code, 200, res.text)
            return res.json()["data"]["writeback"]

        self.assertEqual(writeback(), {"scopes": "simulated", "users": "simulated", "program_roles": "simulated"})
        self.switch_users(True)
        self.assertEqual(writeback(), {"scopes": "simulated", "users": "live", "program_roles": "simulated"})


@phase6.unittest.skip("C-2 removed: the direct writer's token scrubbing on an HR click; the sink's key scrubbing is in tests.test_airtable_sync_middleware_sink: gone")
class SecretTests(TwoWayHrFixture):
    def test_the_token_never_reaches_the_answer_the_log_or_the_server_log(self) -> None:
        self.first_run_two_way()
        self.switch_users(True)
        item = self.item("field_conflict", R(2), "first_name")
        self.sink.fail["update"] = http_error(500, f"upstream echoed Bearer {PAT}")
        with self.assertLogs("app.services.airtable_sync.airtable_writer", level=logging.WARNING) as captured:
            res = self.resolve_with(item.id, "accept_hub")
        self.assertEqual(res.status_code, 409)
        self.assertNotIn(PAT, res.text)
        self.assertFalse(any(PAT in line for line in captured.output), captured.output)
        self.assertTrue(all(PAT not in (l.new_value or "") + (l.old_value or "") for l in self.db.query(AirtableSyncLogV2)))


class HubRecordTests(TwoWayHrFixture):
    def test_hub_records_have_their_own_entities_and_key(self) -> None:
        record = two_way.hub_record(self.db, "user_hub", self.ada, create=True)
        self.assertEqual((record.entity, record.airtable_record_id, record.hub_id), ("user_hub", f"hub:{self.ada}", self.ada))
        two_way.remember_sent(record, "row", {"value": "x", "simulated": True})
        self.db.commit()
        self.assertIs(two_way.hub_record(self.db, "user_hub", self.ada), record)
        for entity in ("scope_hub", "assignment_hub"):
            self.assertIsNotNone(two_way.hub_record(self.db, entity, 7, create=True))
        self.db.commit()
        with self.assertRaises(ValueError):
            two_way.hub_record(self.db, "user", 1)

    def test_no_step_reads_them(self) -> None:
        for entity in ("scope_hub", "user_hub", "assignment_hub"):
            two_way.hub_record(self.db, entity, self.ada, create=True)
        self.db.commit()
        run = self.run_sync()
        self.assertEqual(self.items("user_deleted"), [])
        self.assertEqual(self.users_summary(run).get("deleted", 0), 0)
        self.assertEqual(self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity.like("%_hub")).count(), 3)

    def test_drop_once_linked(self) -> None:
        two_way.hub_record(self.db, "scope_hub", 3, create=True)
        self.db.commit()
        self.assertTrue(two_way.drop_hub_record(self.db, "scope_hub", 3))
        self.assertFalse(two_way.drop_hub_record(self.db, "scope_hub", 3))

    def test_the_check_allows_only_the_known_entities(self) -> None:
        self.db.add(AirtableSyncRecordV2(entity="bogus_hub", airtable_record_id="hub:1"))
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()
        # Items and log rows keep the four entities.
        self.db.add(AirtableSyncItemV2(entity="user_hub", airtable_record_id="hub:1", kind="x", field="", fingerprint="f" * 64))
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()

    def test_the_migration_widens_the_records_check_from_the_model(self) -> None:
        self.assertIn((migration.RECORDS, "ck_airtable_sync_records_entity"), migration.REPLACED_CHECKS)
        text = migration._model_check(migration.RECORDS, "ck_airtable_sync_records_entity")
        for marker in migration.REPLACED_MARKERS["ck_airtable_sync_records_entity"]:
            self.assertIn(marker, text)


if __name__ == "__main__":
    phase6.unittest.main()
