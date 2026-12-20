"""Airtable sync, 2-way phase 2W-1 (AI Docs/plan_airtable_two_way_sync_2026-11-14.md
§5.1, §5.15 "Stored" and "2-way only", §6, §7, §9 "Mode" and "1-way is
untouched"): the foundation, with no behaviour change.

  - the mode and the two review settings: default one_way / off; PUT /mode
    (strict body, Hub Admin only) stores all three and stamps who and when;
    GET /settings and GET /status return them; PUT /settings leaves them
  - a MODE change is refused (409 bulk_in_progress) while a live
    "Accept all from Hub" job exists; a review-only change, another choice,
    a stale or ended job do not block
  - every run (manual, scheduled, preview) is stamped with the mode at its
    start; GET /runs and /runs/{id} return it; a later change leaves it
  - RunContext carries the mode and the review settings, read once at the
    start; the review settings are false in 1-way whatever is stored
  - a whole run in two_way has the same Hub result and log as in one_way
  - the new columns' CHECKs and server defaults; the migration script takes
    its CHECK texts from the model

In-memory SQLite, reusing phase 7's fixture (stub steps) and phase 6's (the
real steps against a fake Airtable). Airtable is never called.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

# First: phase 7's module sets the test environment before importing the app.
from tests.test_airtable_sync_phase7 import (  # isort: skip
    ADMIN_EMAIL,
    ALL_STEPS,
    MEMBER_EMAIL,
    ALIAS_ADMIN_ALIAS,
    Phase7Fixture,
)
from tests import test_airtable_sync_phase6 as phase6  # noqa: E402

from sqlalchemy import CheckConstraint, select, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.db_v2.database import BaseV2  # noqa: E402
from app.db_v2.models.airtable_sync import (  # noqa: E402
    SYNC_MODES,
    AirtableSyncBulkJobV2,
    AirtableSyncLogV2,
    AirtableSyncRecordV2,
    AirtableSyncRunV2,
    AirtableSyncSettingsV2,
)
from app.db_v2.models.scope import ScopeV2  # noqa: E402
from app.services.airtable_sync import settings_service  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError, get_settings_row  # noqa: E402
from scripts import migrate_airtable_sync_two_way as migration  # noqa: E402

MODE_URL = "/v2/airtable-sync/mode"
SETTINGS_URL = "/v2/airtable-sync/settings"
MODE_KEYS = (
    "sync_mode", "review_scopes", "review_assignments", "sync_mode_updated_by_email", "sync_mode_updated_at", "two_way_since",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ModeFixture(Phase7Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.contexts: list[tuple] = []
        self.step_functions["clusters"] = self._capture

    def _capture(self, ctx) -> dict:
        self.contexts.append((ctx.sync_mode, ctx.review_scopes, ctx.review_assignments))
        return {}

    def put_mode(self, mode="two_way", review_scopes=False, review_assignments=False, email=ADMIN_EMAIL, **extra):
        # C-3: switching TO 2-way needs the middleware source. The request
        # alone sees it (the router reads only the source); runs here still
        # read the fake Airtable directly. The direct-source refusal is
        # pinned in test_airtable_sync_two_way_source_guard.
        body = {"mode": mode, "review_scopes": review_scopes, "review_assignments": review_assignments, **extra}
        had = hasattr(self.settings, "AIRTABLE_SYNC_SOURCE")
        old = getattr(self.settings, "AIRTABLE_SYNC_SOURCE", None)
        self.settings.AIRTABLE_SYNC_SOURCE = "middleware"
        try:
            return self.client.put(MODE_URL, json=body, headers=self.auth(email))
        finally:
            if had:
                self.settings.AIRTABLE_SYNC_SOURCE = old
            else:
                del self.settings.AIRTABLE_SYNC_SOURCE

    def put_mode_ok(self, *args, **kw) -> dict:
        res = self.put_mode(*args, **kw)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["data"]

    def get_settings(self) -> dict:
        res = self.client.get(SETTINGS_URL, headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["data"]

    def status(self) -> dict:
        res = self.client.get("/v2/airtable-sync/status", headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["data"]

    def row(self) -> AirtableSyncSettingsV2:
        self.db.expire_all()
        return get_settings_row(self.db)

    def mode_triple(self) -> tuple:
        row = self.row()
        return (row.sync_mode, row.review_scopes, row.review_assignments)

    def start_ok(self, preview=False) -> int:
        res = self.start(preview=preview)
        self.assertEqual(res.status_code, 202, res.text)
        return res.json()["data"]["run_id"]

    def add_job(self, choice="accept_hub", *, status="running", minutes_ago=0) -> int:
        at = _now() - timedelta(minutes=minutes_ago)
        job = AirtableSyncBulkJobV2(
            choice=choice,
            item_ids=[],
            total=0,
            status=status,
            started_at=at,
            heartbeat_at=at,
            finished_at=None if status == "running" else at,
        )
        self.db.add(job)
        self.db.commit()
        return job.id


# ─────────────────────────────────────────────────────────────────────────────
# Default, PUT /mode, payloads
# ─────────────────────────────────────────────────────────────────────────────


class DefaultTests(ModeFixture):
    def test_default_is_one_way_with_both_review_settings_off(self) -> None:
        data = self.get_settings()
        self.assertEqual(
            {k: data[k] for k in MODE_KEYS},
            {
                "sync_mode": "one_way",
                "review_scopes": False,
                "review_assignments": False,
                "sync_mode_updated_by_email": None,
                "sync_mode_updated_at": None,
                "two_way_since": None,
            },
        )
        self.assertEqual(self.mode_triple(), ("one_way", False, False))

    def test_status_returns_them(self) -> None:
        settings = self.status()["settings"]
        self.assertEqual((settings["sync_mode"], settings["review_scopes"], settings["review_assignments"]), ("one_way", False, False))

    def test_the_mode_values(self) -> None:
        self.assertEqual(SYNC_MODES, ("one_way", "two_way"))


class PutModeTests(ModeFixture):
    def test_stores_all_three_and_stamps_who_and_when(self) -> None:
        before = _now()
        data = self.put_mode_ok("two_way", True, False)
        self.assertEqual(self.mode_triple(), ("two_way", True, False))
        row = self.row()
        self.assertEqual(row.sync_mode_updated_by_email, ADMIN_EMAIL)
        stamped = row.sync_mode_updated_at.replace(tzinfo=timezone.utc) if row.sync_mode_updated_at.tzinfo is None else row.sync_mode_updated_at
        self.assertGreaterEqual(stamped, before - timedelta(seconds=1))
        # The same shape as GET /settings (SQLite hands the stamp back naive,
        # so only its presence is compared).
        again = self.get_settings()
        self.assertEqual(set(data), set(again))
        skip = {"next_slot", "sync_mode_updated_at", "two_way_since"}
        self.assertEqual({k: v for k, v in data.items() if k not in skip}, {k: v for k, v in again.items() if k not in skip})
        self.assertIsNotNone(again["sync_mode_updated_at"])
        self.assertEqual((data["sync_mode"], data["review_scopes"], data["review_assignments"]), ("two_way", True, False))
        self.assertEqual(data["sync_mode_updated_by_email"], ADMIN_EMAIL)
        self.assertIsNotNone(data["sync_mode_updated_at"])

    def test_back_to_one_way_keeps_the_stored_review_settings(self) -> None:
        self.put_mode_ok("two_way", True, True)
        self.put_mode_ok("one_way", True, True, email=ALIAS_ADMIN_ALIAS)
        self.assertEqual(self.mode_triple(), ("one_way", True, True))
        self.assertEqual(self.row().sync_mode_updated_by_email, ALIAS_ADMIN_ALIAS)

    def test_it_leaves_the_schedule_alone(self) -> None:
        before = self.get_settings()
        after = self.put_mode_ok("two_way", False, True)
        for key in ("schedule_enabled", "frequency", "run_time", "run_weekday", "interval_minutes", "timezone", "updated_by_email", "updated_at"):
            self.assertEqual(after[key], before[key], key)

    def test_invalid_mode_missing_key_and_unknown_key_are_rejected(self) -> None:
        bad_bodies = [
            {"mode": "both", "review_scopes": False, "review_assignments": False},
            {"mode": None, "review_scopes": False, "review_assignments": False},
            {"mode": "two_way", "review_scopes": False},
            {"review_scopes": False, "review_assignments": False},
            {"mode": "two_way", "review_scopes": False, "review_assignments": False, "extra": 1},
            {"mode": "two_way", "review_scopes": "yes", "review_assignments": False},
            {"mode": "two_way", "review_scopes": 1, "review_assignments": False},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                res = self.client.put(MODE_URL, json=body, headers=self.auth(ADMIN_EMAIL))
                self.assertEqual(res.status_code, 422, res.text)
        self.assertEqual(self.mode_triple(), ("one_way", False, False))
        self.assertIsNone(self.row().sync_mode_updated_by_email)

    def test_the_service_refuses_an_unknown_mode(self) -> None:
        with self.assertRaises(AirtableSyncError) as caught:
            settings_service.update_mode(
                self.db, mode="three_way", review_scopes=False, review_assignments=False, actor_email=ADMIN_EMAIL
            )
        self.assertEqual(caught.exception.code, "invalid_mode")
        self.assertNotIn("—", caught.exception.message)
        self.db.rollback()

    def test_a_non_admin_gets_403(self) -> None:
        res = self.put_mode(email=MEMBER_EMAIL)
        self.assertEqual(res.status_code, 403, res.text)
        self.assertEqual(self.mode_triple(), ("one_way", False, False))

    def test_put_settings_leaves_the_mode_alone(self) -> None:
        self.put_mode_ok("two_way", True, True)
        stamp = (self.row().sync_mode_updated_by_email, self.row().sync_mode_updated_at)
        res = self.client.put(
            SETTINGS_URL,
            json={"schedule_enabled": True, "frequency": "daily", "run_time": "07:30", "timezone": "Asia/Beirut"},
            headers=self.auth(ALIAS_ADMIN_ALIAS),
        )
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()["data"]
        self.assertEqual((data["sync_mode"], data["review_scopes"], data["review_assignments"]), ("two_way", True, True))
        self.assertEqual(self.mode_triple(), ("two_way", True, True))
        self.assertEqual((self.row().sync_mode_updated_by_email, self.row().sync_mode_updated_at), stamp)
        self.assertEqual(self.row().updated_by_email, ALIAS_ADMIN_ALIAS)


# ─────────────────────────────────────────────────────────────────────────────
# two_way_since (plan §5.1, §5.17): moves only when the MODE does
# ─────────────────────────────────────────────────────────────────────────────


class TwoWaySinceTests(ModeFixture):
    def since(self):
        return self.row().two_way_since

    def test_set_when_two_way_is_switched_on_and_returned(self) -> None:
        self.assertIsNone(self.since())
        before = _now()
        data = self.put_mode_ok("two_way")
        stored = self.since()
        self.assertIsNotNone(stored)
        aware = stored if stored.tzinfo else stored.replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(aware, before - timedelta(seconds=1))
        self.assertLessEqual(aware, _now() + timedelta(seconds=1))
        # The same instant as the "who and when" stamp of that change.
        self.assertEqual(stored, self.row().sync_mode_updated_at)
        self.assertIsNotNone(data["two_way_since"])
        self.assertIsNotNone(self.get_settings()["two_way_since"])
        self.assertIsNotNone(self.status()["settings"]["two_way_since"])

    def test_a_review_only_change_leaves_it(self) -> None:
        self.put_mode_ok("two_way")
        first = self.since()
        self.put_mode_ok("two_way", True, True, email=ALIAS_ADMIN_ALIAS)
        self.put_mode_ok("two_way", False, True)
        self.assertEqual(self.since(), first)
        # ...while the "who and when" stamp did move.
        self.assertEqual(self.row().sync_mode_updated_by_email, ADMIN_EMAIL)
        self.assertGreaterEqual(self.row().sync_mode_updated_at, first)

    def test_cleared_on_the_way_back_and_set_anew_next_time(self) -> None:
        self.put_mode_ok("two_way", True, True)
        first = self.since()
        data = self.put_mode_ok("one_way", True, True)
        self.assertIsNone(self.since())
        self.assertIsNone(data["two_way_since"])
        self.put_mode_ok("two_way", True, True)
        second = self.since()
        self.assertIsNotNone(second)
        self.assertGreaterEqual(second, first)

    def test_a_review_only_change_in_one_way_keeps_it_null(self) -> None:
        self.put_mode_ok("one_way", True, True)
        self.assertIsNone(self.since())

    def test_a_refused_mode_change_leaves_it(self) -> None:
        self.put_mode_ok("two_way")
        first = self.since()
        self.add_job("accept_hub")
        self.assertEqual(self.put_mode("one_way").status_code, 409)
        self.assertEqual(self.since(), first)

    def test_put_settings_leaves_it(self) -> None:
        self.put_mode_ok("two_way")
        first = self.since()
        res = self.client.put(
            SETTINGS_URL,
            json={"schedule_enabled": True, "frequency": "daily", "run_time": "07:30", "timezone": "Asia/Beirut"},
            headers=self.auth(ADMIN_EMAIL),
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.since(), first)
        self.assertIsNotNone(res.json()["data"]["two_way_since"])


# ─────────────────────────────────────────────────────────────────────────────
# Refused during "Accept all from Hub"
# ─────────────────────────────────────────────────────────────────────────────


class BulkJobGuardTests(ModeFixture):
    def test_a_mode_change_is_409_while_a_live_accept_hub_job_exists(self) -> None:
        job_id = self.add_job("accept_hub")
        res = self.put_mode("two_way", True, True)
        self.assertEqual(res.status_code, 409, res.text)
        detail = res.json()["detail"]
        self.assertEqual(detail["code"], "bulk_in_progress")
        self.assertEqual(detail["job_id"], job_id)
        self.assertNotIn("—", detail["message"])
        self.assertEqual(self.mode_triple(), ("one_way", False, False))
        self.assertIsNone(self.row().sync_mode_updated_by_email)

    def test_a_review_only_change_is_not_refused(self) -> None:
        self.add_job("accept_hub")
        self.put_mode_ok("one_way", True, True)
        self.assertEqual(self.mode_triple(), ("one_way", True, True))

    def test_a_review_only_change_in_two_way_is_not_refused(self) -> None:
        self.put_mode_ok("two_way", False, False)
        self.add_job("accept_hub")
        self.put_mode_ok("two_way", True, False)
        self.assertEqual(self.put_mode("one_way", True, False).status_code, 409)
        self.assertEqual(self.mode_triple(), ("two_way", True, False))

    def test_a_live_job_with_another_choice_does_not_block(self) -> None:
        for choice in ("accept_airtable", "skip"):
            with self.subTest(choice=choice):
                self.db.query(AirtableSyncBulkJobV2).delete()
                self.db.commit()
                self.add_job(choice)
                target = "one_way" if self.row().sync_mode == "two_way" else "two_way"
                self.put_mode_ok(target)
                self.assertEqual(self.row().sync_mode, target)

    def test_a_stale_or_ended_accept_hub_job_does_not_block(self) -> None:
        self.add_job("accept_hub", minutes_ago=10)  # no heartbeat for 10 minutes
        self.put_mode_ok("two_way")
        self.db.query(AirtableSyncBulkJobV2).delete()
        self.db.commit()
        self.add_job("accept_hub", status="succeeded")
        self.put_mode_ok("one_way")
        self.assertEqual(self.row().sync_mode, "one_way")


# ─────────────────────────────────────────────────────────────────────────────
# Runs are stamped
# ─────────────────────────────────────────────────────────────────────────────


class RunStampTests(ModeFixture):
    def test_a_run_and_a_preview_are_stamped(self) -> None:
        manual = self.start_ok()
        self.put_mode_ok("two_way")
        preview = self.start_ok(preview=True)
        self.assertEqual(self.run_row(manual).sync_mode, "one_way")
        self.assertEqual(self.run_row(preview).sync_mode, "two_way")

    def test_a_scheduled_run_is_stamped(self) -> None:
        self.put_mode_ok("two_way")
        runner = self.make_runner()
        db = self.Session()
        try:
            started = runner.start(db, steps=list(ALL_STEPS), preview=False, trigger="scheduled", scheduled_slot=_now())
            db.commit()
        finally:
            db.close()
        self.assertEqual(self.run_row(started.run_id).sync_mode, "two_way")

    def test_a_later_mode_change_leaves_an_old_runs_stamp(self) -> None:
        self.put_mode_ok("two_way")
        run_id = self.start_ok()
        self.put_mode_ok("one_way")
        self.assertEqual(self.run_row(run_id).sync_mode, "two_way")
        res = self.client.get(f"/v2/airtable-sync/runs/{run_id}", headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.json()["data"]["sync_mode"], "two_way")

    def test_runs_and_status_return_the_stamp(self) -> None:
        old = self.add_run(status="succeeded").id  # a run from before the column: NULL
        first = self.start_ok()
        self.put_mode_ok("two_way")
        second = self.start_ok(preview=True)
        res = self.client.get("/v2/airtable-sync/runs", headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 200, res.text)
        stamps = {r["id"]: r["sync_mode"] for r in res.json()["data"]}
        self.assertEqual(stamps, {old: None, first: "one_way", second: "two_way"})
        res = self.client.get(f"/v2/airtable-sync/runs/{old}", headers=self.auth(ADMIN_EMAIL))
        self.assertIsNone(res.json()["data"]["sync_mode"])
        self.assertEqual(self.status()["last_run"]["sync_mode"], "two_way")


# ─────────────────────────────────────────────────────────────────────────────
# RunContext
# ─────────────────────────────────────────────────────────────────────────────


class RunContextTests(ModeFixture):
    def test_one_way_forces_review_off_whatever_is_stored(self) -> None:
        self.put_mode_ok("one_way", True, True)
        self.start_ok()
        self.start_ok(preview=True)
        self.assertEqual(self.contexts, [("one_way", False, False), ("one_way", False, False)])

    def test_two_way_carries_the_stored_review_settings(self) -> None:
        for scopes, assignments in ((False, False), (True, False), (False, True), (True, True)):
            self.put_mode_ok("two_way", scopes, assignments)
            self.start_ok()
            self.start_ok(preview=True)
        self.assertEqual(
            self.contexts,
            [
                ("two_way", False, False), ("two_way", False, False),
                ("two_way", True, False), ("two_way", True, False),
                ("two_way", False, True), ("two_way", False, True),
                ("two_way", True, True), ("two_way", True, True),
            ],
        )

    def test_read_once_at_the_start(self) -> None:
        # A change while the run is going does not reach its later steps.
        self.put_mode_ok("two_way", True, True)

        def clusters(ctx) -> dict:
            self.contexts.append((ctx.sync_mode, ctx.review_scopes, ctx.review_assignments))
            db = self.Session()
            try:
                settings_service.update_mode(
                    db, mode="one_way", review_scopes=False, review_assignments=False, actor_email=ADMIN_EMAIL
                )
                db.commit()
            finally:
                db.close()
            return {}

        def programs(ctx) -> dict:
            self.contexts.append((ctx.sync_mode, ctx.review_scopes, ctx.review_assignments))
            return {}

        self.step_functions["clusters"] = clusters
        self.step_functions["programs"] = programs
        run_id = self.start_ok()
        self.assertEqual(self.contexts, [("two_way", True, True), ("two_way", True, True)])
        self.assertEqual(self.run_row(run_id).sync_mode, "two_way")
        self.assertEqual(self.mode_triple(), ("one_way", False, False))


# ─────────────────────────────────────────────────────────────────────────────
# A whole run behaves the same in both modes (§9 "1-way is untouched")
# ─────────────────────────────────────────────────────────────────────────────


# Columns that hold the time of the test, not the sync's result.
_VOLATILE_SUFFIXES = ("_at",)
_SKIPPED_TABLES = {"airtable_sync_settings", "airtable_sync_runs", "airtable_sync_log"}


def _hub_state(fixture) -> dict:
    """Every table's rows (sorted), minus timestamps and the tables that hold
    the mode itself, the run rows and the log (compared on their own)."""
    db = fixture.Session()
    try:
        state = {}
        for table in BaseV2.metadata.sorted_tables:
            if table.name in _SKIPPED_TABLES:
                continue
            columns = [c for c in table.columns if not c.name.endswith(_VOLATILE_SUFFIXES)]
            rows = db.execute(select(*columns)).all()
            state[table.name] = sorted((tuple(r) for r in rows), key=repr)
        return state
    finally:
        db.close()


def _log(fixture, run_id: int) -> list[tuple]:
    db = fixture.Session()
    try:
        rows = db.query(AirtableSyncLogV2).filter(AirtableSyncLogV2.run_id == run_id).order_by(AirtableSyncLogV2.id).all()
        return [(r.entity, r.action, r.airtable_record_id, r.hub_id, r.subject, r.field, r.old_value, r.new_value) for r in rows]
    finally:
        db.close()


class SameRunInBothModesTests(unittest.TestCase):
    def _run_in(self, mode: str) -> dict:
        fixture = phase6.SyncFixture("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.addCleanup(fixture.doCleanups)
        # Review settings stored on: in 2-way nothing reads them yet either.
        settings_service.update_mode(
            fixture.db, mode=mode, review_scopes=True, review_assignments=True, actor_email=phase6.ADMIN_EMAIL
        )
        # Middleware phase C-4: the fixture's own Hub-made people (Admin,
        # Member) would each be asked about in 2-way. Off, so the only
        # difference is their count (`hub_people_not_sent`).
        fixture.db.query(phase6.UserV2).filter(phase6.UserV2.airtable_record_id.is_(None)).update({"send_to_airtable": False})
        fixture.db.commit()
        out: dict = {"runs": []}
        preview = fixture.run_sync(preview=True)
        first = fixture.run_sync()
        # A Hub-only rename of the cluster (logged `hub_differs` today; a
        # 2-way item from 2W-4 on) and an Airtable-only rename of the program.
        record = fixture.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity == "cluster").one()
        fixture.db.get(ScopeV2, record.hub_id).name = "Space (Hub name)"
        fixture.db.commit()
        fixture.tables[phase6.T_PROGRAMS]["records"][0]["fields"]["Name"] = "Space Science II"
        second = fixture.run_sync()
        for run in (preview, first, second):
            self.assertEqual(run.sync_mode, mode)
            out["runs"].append((run.trigger, run.status, run.summary, _log(fixture, run.id)))
        out["state"] = _hub_state(fixture)
        return out

    def test_two_way_matches_one_way(self) -> None:
        """Identical, except what 2W-4 adds in 2-way (2-way plan §5.6.1,
        §5.11): the Hub-only cluster rename raises ONE `scope_name_hub_changed`
        item in the second run (its `hub_differs` log row stays in both
        modes), and that run's note counts it as "1 Hub changes"."""
        one = self._run_in("one_way")
        two = self._run_in("two_way")
        # 2W-8 (§5.7.3): a 2-way run also counts the hand-made assignments it
        # can't list (here the admin's own, on All Scopes). Only a count.
        for _t, _s, summary, _log_rows in two["runs"]:
            self.assertEqual(summary["steps"]["program_roles"].pop("hub_assignments_not_listable"), 1)
            self.assertEqual(summary["steps"]["users"].pop("hub_people_not_sent"), 2)
        for _t, _s, summary, _log_rows in one["runs"]:
            self.assertNotIn("hub_assignments_not_listable", summary["steps"]["program_roles"])
            self.assertNotIn("hub_people_not_sent", summary["steps"]["users"])
        self.assertTrue(one["runs"][1][3], "the first real run should log changes")
        self.assertEqual(two["runs"][:2], one["runs"][:2])
        (t1, s1, sum1, log1), (t2, s2, sum2, log2) = one["runs"][2], two["runs"][2]
        self.assertEqual((t2, s2, log2), (t1, s1, log1))
        self.assertTrue(any(row[1] == "hub_differs" for row in log1))
        clusters_one, clusters_two = dict(sum1["steps"]["clusters"]), dict(sum2["steps"]["clusters"])
        self.assertEqual(clusters_two.pop("items_opened"), 1)
        self.assertNotIn("items_opened", clusters_one)
        self.assertEqual(clusters_two, clusters_one)
        self.assertEqual({k: v for k, v in sum2["steps"].items() if k != "clusters"}, {k: v for k, v in sum1["steps"].items() if k != "clusters"})
        self.assertEqual(two["state"].keys(), one["state"].keys())
        for table in one["state"]:
            with self.subTest(table=table):
                if table == "airtable_sync_items":
                    extra = [r for r in two["state"][table] if r not in one["state"][table]]
                    self.assertEqual(len(extra), 1)
                    self.assertIn("scope_name_hub_changed", extra[0])
                    self.assertEqual([r for r in two["state"][table] if r not in extra], one["state"][table])
                elif table == "notifications":
                    # The second run's note counts the item as a Hub change (§5.11).
                    as_one = [tuple(str(v).replace(", 1 Hub changes", "") if isinstance(v, str) else v for v in r) for r in two["state"][table]]
                    self.assertEqual(as_one, one["state"][table])
                    self.assertTrue(any(", 1 Hub changes" in str(v) for r in two["state"][table] for v in r))
                else:
                    self.assertEqual(two["state"][table], one["state"][table])


# ─────────────────────────────────────────────────────────────────────────────
# Columns, CHECKs and the migration script
# ─────────────────────────────────────────────────────────────────────────────


class ColumnTests(Phase7Fixture):
    def test_settings_server_defaults(self) -> None:
        self.db.execute(text("INSERT INTO airtable_sync_settings (id) VALUES (1)"))
        self.db.commit()
        row = self.db.execute(
            text(
                "SELECT sync_mode, review_scopes, review_assignments, sync_mode_updated_by_email, sync_mode_updated_at, "
                "two_way_since FROM airtable_sync_settings"
            )
        ).one()
        self.assertEqual(tuple(row), ("one_way", 0, 0, None, None, None))

    def test_bulk_job_server_defaults(self) -> None:
        self.db.execute(
            text(
                "INSERT INTO airtable_sync_bulk_jobs (choice, item_ids, status, started_at) "
                "VALUES ('accept_airtable', '[]', 'succeeded', CURRENT_TIMESTAMP)"
            )
        )
        self.db.commit()
        row = self.db.execute(text("SELECT skipped, skipped_items, simulated FROM airtable_sync_bulk_jobs")).one()
        self.assertEqual(tuple(row), (0, None, 0))

    def test_python_defaults(self) -> None:
        job = AirtableSyncBulkJobV2(choice="accept_airtable", item_ids=[], status="succeeded")
        record = AirtableSyncRecordV2(entity="cluster", airtable_record_id="recX")
        self.db.add_all([job, record])
        self.db.commit()
        self.assertEqual((job.skipped, job.skipped_items, job.simulated), (0, None, False))
        self.assertIsNone(record.hub_sent)
        record.hub_sent = {"name": "Space"}
        self.db.commit()
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncRecordV2, record.id).hub_sent, {"name": "Space"})

    def test_settings_check(self) -> None:
        row = get_settings_row(self.db)
        self.db.commit()
        for mode in SYNC_MODES:
            row.sync_mode = mode
            self.db.commit()
        row.sync_mode = "three_way"
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()

    def test_run_check(self) -> None:
        for mode in (None, *SYNC_MODES):
            self.db.add(AirtableSyncRunV2(steps=["clusters"], trigger="manual", status="succeeded", sync_mode=mode))
            self.db.commit()
        self.db.add(AirtableSyncRunV2(steps=["clusters"], trigger="manual", status="succeeded", sync_mode="both"))
        with self.assertRaises(IntegrityError):
            self.db.commit()
        self.db.rollback()


class MigrationScriptTests(unittest.TestCase):
    def test_every_check_it_adds_comes_from_the_model(self) -> None:
        for table, name in migration.NEW_CHECKS:
            with self.subTest(name=name):
                self.assertTrue(migration._model_check(table, name))
                self.assertIn(name, migration.CHECK_MARKERS)

    def test_the_model_has_no_sync_mode_check_the_script_misses(self) -> None:
        names = {
            c.name
            for t in (AirtableSyncRunV2.__table__, AirtableSyncSettingsV2.__table__)
            for c in t.constraints
            if isinstance(c, CheckConstraint) and "sync_mode" in str(c.sqltext)
        }
        self.assertEqual(names, set(migration.CHECK_MARKERS))

    def test_the_column_ddl_matches_the_model(self) -> None:
        for table_name, column, ddl, (_dtype, length, nullable, default) in migration.COLUMNS:
            with self.subTest(column=f"{table_name}.{column}"):
                col = migration._TABLES[table_name].c[column]
                self.assertEqual(col.nullable, nullable == "YES")
                if length is not None:
                    self.assertEqual(col.type.length, length)
                self.assertEqual(col.server_default is not None, default is not None)
                self.assertEqual("NOT NULL" in ddl, nullable == "NO")


if __name__ == "__main__":
    unittest.main()
