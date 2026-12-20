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
click itself went with it.
"""

from __future__ import annotations

# First: phase 6 sets the test environment before importing the app.
from tests import test_airtable_sync_phase6 as phase6  # isort: skip
from tests.test_airtable_sync_phase6 import ADMIN_EMAIL, BASE, T_ROLES, T_USERS, U  # noqa: E402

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
        # Middleware phase C-4: the Users step does read `user_hub` records
        # now, and drops the one of a person who is linked (Ada). The other
        # two are nobody's to read here.
        left = sorted(r.entity for r in self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity.like("%_hub")))
        self.assertEqual(left, ["assignment_hub", "scope_hub"])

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
