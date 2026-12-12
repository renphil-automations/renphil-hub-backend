"""Roles follow the Designation options, phase B-1
(AI Docs/plan_airtable_middleware_2026-12-10.md §4, MW27 to MW34).

The middleware is never called: the options adapter runs through a real
`requests.Session` with the A-2 fake transport, and runs get their options
from an injected `options_reader`. Run-level tests reuse the phase 5 world
(SQLite in memory, foreign keys on). The options gate
(`designations.DESIGNATION_OPTIONS_READY`) is patched on; the phase 5
settings are direct mode, so `designations.active` is patched to follow the
gate alone, except in `TestMiddlewareMode`, which runs the real check on
middleware settings.
"""

from __future__ import annotations

import json
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests.test_airtable_sync_phase5 import (  # noqa: E402  (sets the placeholder DB env first)
    ADMIN_EMAIL,
    ALL_STEPS,
    P1,
    P2,
    PAT,
    T_ROLES,
    U,
    SyncFixture as Phase5Fixture,
    _now,
    key,
)
from tests.test_airtable_sync_middleware import (  # noqa: E402
    MW_FULL_SETTINGS,
    MW_KEY,
    FakeAdapter,
    MiddlewareRunCase,
    Reply,
    mw_config,
    session_with,
)

from app.db_v2.models.airtable_sync import (  # noqa: E402
    AirtableDesignationMappingV2,
    AirtableSyncItemV2,
    AirtableSyncLogV2,
    AirtableSyncRunV2,
)
from app.db_v2.models.notification import NotificationV2  # noqa: E402
from app.db_v2.models.role import RoleV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.services import rbac_service  # noqa: E402
from app.services.airtable_sync import airtable_reader, designations, middleware_source  # noqa: E402
from app.services.airtable_sync.airtable_reader import AirtableReadError  # noqa: E402
from app.services.airtable_sync.items import NAME_INPUTS_KEY, fingerprint  # noqa: E402
from app.services.airtable_sync.middleware_source import (  # noqa: E402
    OPTIONS_PATH,
    DesignationOption,
    parse_designation_options,
    read_designation_options,
)
from app.services.airtable_sync.runner import SyncRunner  # noqa: E402
from scripts.migrate_airtable_designation_ids import duplicate_report, roles_used_twice  # noqa: E402
from scripts.reset_airtable_designation_choice_ids import reset  # noqa: E402

OPTIONS = [("chMEM", "Member"), ("chLEAD", "Program Lead"), ("chADV", "Advisor"), ("chWIZ", "Wizard")]
MALFORMED = f"The middleware's answer for {OPTIONS_PATH} was not a list of Designation options."


# ---------------------------------------------------------
# The options adapter (MW27)
# ---------------------------------------------------------


class TestParse(unittest.TestCase):
    def test_id_to_name_in_order_trimmed(self) -> None:
        got = parse_designation_options({"chB": " Program Lead ", "chA": "Member"})
        self.assertEqual(got, [DesignationOption("chB", "Program Lead"), DesignationOption("chA", "Member")])

    def test_two_options_may_share_a_name(self) -> None:
        got = parse_designation_options({"ch1": "Member", "ch2": "Member"})
        self.assertEqual([o.id for o in got], ["ch1", "ch2"])

    def test_not_an_object_is_malformed(self) -> None:
        for body in ([{"id": "ch1", "name": "Member"}], "Member", None, 3, [["ch1", "Member"]]):
            with self.subTest(body=body), self.assertRaises(AirtableReadError) as caught:
                parse_designation_options(body)
            self.assertEqual(str(caught.exception), MALFORMED)

    def test_empty_object_is_its_own_failure(self) -> None:
        with self.assertRaises(AirtableReadError) as caught:
            parse_designation_options({})
        self.assertEqual(str(caught.exception), "The middleware listed no Designation options.")

    def test_blank_or_non_text_names_are_malformed(self) -> None:
        for body in ({"ch1": ""}, {"ch1": "  "}, {"ch1": 3}, {"ch1": None}, {" ": "Member"}, {"ch1": ["Member"]}):
            with self.subTest(body=body), self.assertRaises(AirtableReadError) as caught:
                parse_designation_options(body)
            self.assertEqual(str(caught.exception), MALFORMED)


class TestReadOptions(unittest.TestCase):
    def setUp(self) -> None:
        self.slept: list[float] = []

    def read(self, script: list, *, quick: bool = False):
        self.adapter = FakeAdapter({OPTIONS_PATH: script})
        return read_designation_options(
            mw_config(), quick=quick, session=session_with(self.adapter), sleep=self.slept.append
        )

    def test_placeholder_path_key_header_and_no_parameters(self) -> None:
        self.assertEqual(OPTIONS_PATH, "/designation-options")
        got = self.read([Reply(body={"chA": "Member"})])
        self.assertEqual(got, [DesignationOption("chA", "Member")])
        request, kwargs = self.adapter.sent[0]
        self.assertEqual(request.url, "https://mw.example.test/designation-options")
        self.assertEqual(request.headers["X-API-Key"], MW_KEY)
        self.assertEqual(request.method, "GET")
        self.assertNotEqual(kwargs["timeout"], middleware_source.QUICK_TIMEOUT)

    def test_a_run_gets_the_retries(self) -> None:
        got = self.read([Reply(503), Reply(body={"chA": "Member"})])
        self.assertEqual([o.name for o in got], ["Member"])
        self.assertEqual(self.slept, [middleware_source.SERVER_ERROR_BACKOFF[0]])

    def test_quick_mode_has_a_10_s_timeout_and_no_retries(self) -> None:
        with self.assertLogs("app.services.airtable_sync.middleware_source", "WARNING"), self.assertRaises(
            AirtableReadError
        ) as caught:
            self.read([Reply(503), Reply(body={"chA": "Member"})], quick=True)
        self.assertEqual(str(caught.exception), f"The middleware answered HTTP 503 while reading {OPTIONS_PATH}.")
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(self.adapter.sent[0][1]["timeout"], (10, 10))
        self.assertEqual(self.slept, [])

    def test_quick_429_and_unreachable_messages(self) -> None:
        with self.assertLogs("app.services.airtable_sync.middleware_source", "WARNING"):
            with self.assertRaises(AirtableReadError) as caught:
                self.read([Reply(429)], quick=True)
            self.assertEqual(
                str(caught.exception), f"The middleware was rate limited (HTTP 429) while reading {OPTIONS_PATH}."
            )
            with self.assertRaises(AirtableReadError) as caught:
                self.read([requests.exceptions.ConnectionError("refused")], quick=True)
        self.assertEqual(
            str(caught.exception), f"Could not reach the middleware (ConnectionError) while reading {OPTIONS_PATH}."
        )

    def test_not_json_and_malformed_answers_fail(self) -> None:
        with self.assertRaises(AirtableReadError) as caught:
            self.read([Reply(raw=b"<html>")])
        self.assertEqual(str(caught.exception), f"The middleware's answer for {OPTIONS_PATH} was not valid JSON.")
        with self.assertRaises(AirtableReadError) as caught:
            self.read([Reply(body={"records": []})])
        self.assertEqual(str(caught.exception), MALFORMED)

    def test_the_key_is_never_in_a_message_or_log_line(self) -> None:
        failures = [
            requests.exceptions.ConnectionError(f"refused for {MW_KEY}"),
            requests.exceptions.ReadTimeout(f"timed out {MW_KEY}"),
            Reply(401),
            Reply(404),
            Reply(500, raw=MW_KEY.encode()),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                with self.assertLogs("app.services.airtable_sync.middleware_source", "WARNING") as logs:
                    with self.assertRaises(AirtableReadError) as caught:
                        self.read([failure], quick=True)
                self.assertNotIn(MW_KEY, str(caught.exception))
                self.assertFalse(any(MW_KEY in line for line in logs.output), logs.output)


# ---------------------------------------------------------
# The migration's checks and the indexes (SQLite)
# ---------------------------------------------------------


class TestMigrationLogic(unittest.TestCase):
    def test_roles_used_twice_lists_them_with_their_designations(self) -> None:
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE roles (id INTEGER PRIMARY KEY, name TEXT)"))
            conn.execute(
                text(
                    "CREATE TABLE airtable_designation_mappings "
                    "(id INTEGER PRIMARY KEY, designation TEXT, action TEXT, role_id INTEGER)"
                )
            )
            conn.execute(text("INSERT INTO roles VALUES (5, 'Fellow'), (6, 'Lead')"))
            conn.execute(
                text(
                    "INSERT INTO airtable_designation_mappings VALUES "
                    "(1, 'Member', 'role', 5), (2, 'Advisor', 'dont_sync', NULL), (3, 'Lead', 'role', 6), "
                    "(4, 'Fellow', 'role', 5), (5, 'Observer', 'dont_sync', NULL), (6, 'Old', 'role', NULL), "
                    "(7, 'Old 2', 'role', NULL)"
                )
            )
            found = roles_used_twice(conn)
            self.assertEqual(found, {5: ["Member", "Fellow"]})
            self.assertEqual(duplicate_report(conn, found), "role 5 ('Fellow') is mapped from 'Member', 'Fellow'")
            conn.execute(text("DELETE FROM airtable_designation_mappings WHERE id = 4"))
            self.assertEqual(roles_used_twice(conn), {})


class TestIndexes(Phase5Fixture):
    def add(self, designation: str, action: str = "role", role_id: int | None = None, choice_id: str | None = None):
        self.db.add(
            AirtableDesignationMappingV2(
                designation=designation, action=action, role_id=role_id, choice_id=choice_id, updated_at=_now()
            )
        )
        self.db.flush()

    def test_one_role_per_role_mapping(self) -> None:
        with self.assertRaises(IntegrityError):
            self.add("Fellow", role_id=self.member_role)
        self.db.rollback()

    def test_dont_sync_rows_and_old_rows_without_a_role_are_not_affected(self) -> None:
        self.add("Observer", "dont_sync")
        self.add("Visitor", "dont_sync")
        self.add("Old", "role", None)
        self.add("Old 2", "role", None)
        self.db.commit()

    def test_choice_ids_are_unique_but_may_be_missing(self) -> None:
        self.add("Fellow", role_id=self.fellow_role, choice_id="chF")
        self.add("Observer", "dont_sync")
        with self.assertRaises(IntegrityError):
            self.add("Visitor", "dont_sync", choice_id="chF")
        self.db.rollback()


# ---------------------------------------------------------
# Runs
# ---------------------------------------------------------


class Fixture(Phase5Fixture):
    """Phase 5's world with the options gate on and the options injected."""

    def setUp(self) -> None:
        super().setUp()
        patches = [
            mock.patch.object(designations, "DESIGNATION_OPTIONS_READY", True),
            # The phase 5 settings are direct mode: follow the gate alone.
            mock.patch.object(designations, "active", lambda _config: designations.DESIGNATION_OPTIONS_READY),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.options = [DesignationOption(i, n) for i, n in OPTIONS]
        self.options_error: Exception | None = None
        self.option_reads = 0

    def gate(self, on: bool):
        return mock.patch.object(designations, "DESIGNATION_OPTIONS_READY", on)

    def read_options(self, _config) -> list[DesignationOption]:
        self.option_reads += 1
        if self.options_error is not None:
            raise self.options_error
        return list(self.options)

    def make_runner(self) -> SyncRunner:
        return SyncRunner(
            session_factory=self.Session,
            executor=lambda fn: fn(),
            source_factory=lambda _config: self.source,
            settings_provider=lambda: self.settings,
            heartbeat_interval=None,
            options_reader=self.read_options,
        )

    def run_any(self, steps=ALL_STEPS, preview=False) -> AirtableSyncRunV2:
        runner = self.make_runner()
        db = self.Session()
        try:
            started = runner.start(db, steps=list(steps), preview=preview, started_by_email=ADMIN_EMAIL)
            db.commit()
        finally:
            db.close()
        runner.launch(started)
        self.db.expire_all()
        return self.db.get(AirtableSyncRunV2, started.run_id)

    # ── Airtable side ─────────────────────────────────────────────────────

    def rename_option(self, option_id: str, name: str, *, rows: bool = True) -> None:
        """Rename an option; Airtable renames the value on every row too."""
        old = next(o.name for o in self.options if o.id == option_id)
        self.options = [DesignationOption(o.id, name if o.id == option_id else o.name) for o in self.options]
        if rows:
            for r in self.tables[T_ROLES]["records"]:
                if r["fields"]["Designation"].strip().lower() == old.lower():
                    r["fields"]["Designation"] = name

    def drop_option(self, option_id: str) -> None:
        self.options = [o for o in self.options if o.id != option_id]

    # ── Hub side ──────────────────────────────────────────────────────────

    def mapping(self, designation: str) -> AirtableDesignationMappingV2 | None:
        self.db.expire_all()
        return next(
            (m for m in self.db.query(AirtableDesignationMappingV2) if m.designation.lower() == designation.lower()),
            None,
        )

    def ids(self) -> dict[str, str | None]:
        self.db.expire_all()
        return {m.designation: m.choice_id for m in self.db.query(AirtableDesignationMappingV2)}

    def role_name(self, role_id: int) -> str:
        self.db.expire_all()
        return self.db.get(RoleV2, role_id).name

    def all_assignments(self) -> set[tuple]:
        self.db.expire_all()
        return {(a.user_id, a.role_id, a.scope_id, a.source) for a in self.db.query(RoleAssignmentV2)}

    def open_items(self, entities=("user", "program_role")) -> set[tuple]:
        self.db.expire_all()
        return {
            (i.id, i.entity, i.kind, i.airtable_record_id)
            for i in self.db.query(AirtableSyncItemV2).filter(
                AirtableSyncItemV2.status == "open", AirtableSyncItemV2.entity.in_(entities)
            )
        }

    def d_items(self, kind: str, status: str | None = "open") -> list[AirtableSyncItemV2]:
        return self.items(kind, status=status, entity="designation")

    def d_logs(self, run: AirtableSyncRunV2, action: str) -> list[AirtableSyncLogV2]:
        return [l for l in self.logs(run, action) if l.entity == "designation"]

    def put(self, rows: list[dict]):
        return self.client.put("/v2/airtable-sync/mappings", json={"mappings": rows}, headers=self.auth(ADMIN_EMAIL))

    def current_rows(self) -> list[dict]:
        self.db.expire_all()
        return [
            {"designation": m.designation, "action": m.action, "role_id": m.role_id}
            for m in self.db.query(AirtableDesignationMappingV2).order_by(AirtableDesignationMappingV2.id)
        ]


class TestFirstRun(Fixture):
    def test_ids_are_filled_by_name_and_nothing_else_changes(self) -> None:
        with self.gate(False):
            before = self.run_sync()
        self.assertEqual(self.option_reads, 0)  # gate off: no read
        self.assertNotIn("designation_sync", before.summary)
        self.assertEqual(set(self.ids().values()), {None})
        assignments, items = self.all_assignments(), self.open_items()
        names = {r: self.role_name(r) for r in (self.member_role, self.lead_role, self.fellow_role)}

        run = self.run_sync()
        self.assertEqual(self.option_reads, 1)
        self.assertEqual(self.ids(), {"Member": "chMEM", "Program Lead": "chLEAD", "Advisor": "chADV"})
        self.assertEqual({m.last_seen_name for m in self.db.query(AirtableDesignationMappingV2)}, {"Member", "Program Lead", "Advisor"})
        # Nothing else: the same assignments, the same open items (the
        # name-based fingerprints met through the alias: refreshed, not
        # superseded), the same role names, no rename.
        self.assertEqual(self.all_assignments(), assignments)
        self.assertEqual(self.open_items(), items)
        self.assertEqual(self.items(status="superseded"), [])
        self.assertEqual({r: self.role_name(r) for r in names}, names)
        self.assertEqual(self.d_logs(run, "role_renamed"), [])
        self.assertEqual(run.summary["designation_options"], 4)
        self.assertEqual(run.summary["designation_sync"]["ids_filled"], 3)
        self.assertEqual(run.summary["role_renames"], {})
        self.assertEqual(
            sorted(l.airtable_record_id for l in self.d_logs(run, "designation_id_filled")), ["chADV", "chLEAD", "chMEM"]
        )
        # Wizard has no mapping: designation_added.
        self.assertEqual([i.airtable_record_id for i in self.d_items("designation_added")], ["chWIZ"])
        self.assertEqual(self.d_items("designation_added")[0].payload, {"choice_id": "chWIZ", "name": "Wizard"})

        # The same run again: still nothing.
        run = self.run_sync()
        self.assertEqual(run.summary["designation_sync"].get("ids_filled", 0), 0)
        self.assertEqual(self.all_assignments(), assignments)
        self.assertEqual(self.open_items(), items)
        self.assertEqual(len(self.d_items("designation_added")), 1)
        self.assertEqual(self.logs(run, "role_renamed"), [])

    def test_the_fingerprints_become_id_based_and_keep_the_name_inputs(self) -> None:
        self.run_sync()
        it = self.item("unmapped_designation", key(8, P1))
        self.assertEqual(it.fingerprint, fingerprint("unmapped_designation", {"designation_id": "chWIZ"}))
        self.assertEqual(it.payload[NAME_INPUTS_KEY], {"designation": "wizard"})

    def test_an_ambiguous_name_holds_its_rows_and_the_run_succeeds(self) -> None:
        self.options = [DesignationOption("chM1", "MEMBER"), DesignationOption("chM2", "member")] + [
            DesignationOption(i, n) for i, n in OPTIONS[1:]
        ]
        self.run_sync()
        self.assertIsNone(self.ids()["Member"])  # not linked
        it = self.item("unmapped_designation", key(1, P1))
        self.assertEqual(it.payload["reason"], "ambiguous")
        self.assertEqual(it.fingerprint, fingerprint("unmapped_designation", {"designation": "member"}))  # today's inputs
        self.assertNotIn((self.member_role, self.sid(P1), "airtable_sync"), self.assignments(self.uid(1)))
        removed = [i for i in self.d_items("designation_removed") if i.payload["designation"] == "Member"]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0].payload["reason"], "no_option")

    def test_an_exact_name_wins_over_a_case_insensitive_one(self) -> None:
        self.options = self.options + [DesignationOption("chMEM2", "MEMBER")]
        self.run_sync()
        self.assertEqual(self.ids()["Member"], "chMEM")

    def test_a_failed_options_read_fails_the_run_before_any_step(self) -> None:
        counts = self.hub_counts()
        self.options_error = AirtableReadError("The middleware listed no Designation options.")
        run = self.run_any()
        self.assertEqual((run.status, run.error), ("failed", "The middleware listed no Designation options."))
        self.assertEqual(run.summary["steps"], {})
        self.assertEqual(self.hub_counts(), counts)

    def test_the_key_never_reaches_the_run(self) -> None:
        self.options_error = AirtableReadError(f"boom {PAT}")
        run = self.run_any()
        self.assertEqual(run.error, "boom ***")
        self.assertNotIn(PAT, json.dumps(run.summary))


class TestBaseGuard(Fixture):
    def test_stored_ids_none_offered_fails_before_any_write(self) -> None:
        self.run_sync()
        counts, ids = self.hub_counts(), self.ids()
        self.options = [DesignationOption(f"other{i}", n) for i, (_, n) in enumerate(OPTIONS)]
        run = self.run_any()
        self.assertEqual(run.status, "failed")
        self.assertEqual(
            run.error, "The Designation options don't match the stored ones. Is the sync pointed at a different base?"
        )
        self.assertEqual(self.hub_counts(), counts)
        self.assertEqual(self.ids(), ids)

    def test_one_stored_id_offered_is_enough(self) -> None:
        self.run_sync()
        self.options = [DesignationOption("chMEM", "Member"), DesignationOption("new", "Program Lead")]
        self.assertEqual(self.run_any().status, "succeeded")

    def test_no_stored_id_is_no_guard(self) -> None:
        self.options = [DesignationOption("x1", "Somebody")]
        self.assertEqual(self.run_any().status, "succeeded")

    # A run that matches by name (direct mode, or the gate off) while ids
    # are stored: refused, until the reset script has cleared them.

    def test_a_run_by_name_with_stored_ids_fails_before_any_write(self) -> None:
        self.run_sync()
        it = self.item("unmapped_designation", key(8, P1))
        self.resolved_ok(it.id, "skip")
        self.run_sync()
        counts, ids, items = self.hub_counts(), self.ids(), self.open_items()
        fingerprints = {i.id: i.fingerprint for i in self.db.query(AirtableSyncItemV2)}
        reads = self.option_reads
        with self.gate(False):
            for preview in (False, True):
                run = self.run_any(preview=preview)
                self.assertEqual(run.status, "failed", preview)
                self.assertEqual(
                    run.error,
                    "Designation option ids are stored, but this run does not read the Designation options. "
                    "Was the sync switched back to reading Airtable directly? Clear the stored ids before "
                    "running the sync.",
                )
                self.assertEqual(run.summary["steps"], {})
        self.assertEqual(self.option_reads, reads)
        self.assertEqual(self.hub_counts(), counts)
        self.assertEqual(self.ids(), ids)
        self.assertEqual(self.open_items(), items)
        self.assertEqual(self.items(status="superseded"), [])
        self.db.expire_all()
        self.assertEqual({i.id: i.fingerprint for i in self.db.query(AirtableSyncItemV2)}, fingerprints)

    def test_after_the_reset_a_run_by_name_keeps_the_items_and_the_answers(self) -> None:
        self.run_sync()
        it = self.item("unmapped_designation", key(8, P1))
        self.resolved_ok(it.id, "skip")
        self.run_sync()
        items, assignments = self.open_items(), self.all_assignments()
        reset(self.db)
        self.db.commit()
        with self.gate(False):
            run = self.run_sync()  # by name, as before the ids
        self.assertNotIn("designation_options", run.summary)
        self.assertEqual(set(self.ids().values()), {None})
        self.assertEqual(self.open_items(), items)  # none superseded, none reopened
        self.assertEqual(self.items(status="superseded"), [])
        self.assertEqual(self.items("unmapped_designation", rid=key(8, P1)), [])  # the Skip still holds
        self.assertEqual(self.all_assignments(), assignments)

    def test_a_run_by_name_without_stored_ids_is_not_refused(self) -> None:
        with self.gate(False):
            self.assertEqual(self.run_any().status, "succeeded")


class TestRenames(Fixture):
    def test_an_option_rename_keeps_every_match_and_renames_the_role(self) -> None:
        self.run_sync()
        assignments, items = self.all_assignments(), self.open_items()
        self.rename_option("chLEAD", "Lead Researcher")
        run = self.run_sync()
        m = self.mapping("Lead Researcher")
        self.assertEqual((m.choice_id, m.last_seen_name, m.role_id), ("chLEAD", "Lead Researcher", self.lead_role))
        self.assertEqual(self.role_name(self.lead_role), "Lead Researcher")
        self.assertEqual(self.all_assignments(), assignments)
        self.assertEqual(self.open_items(), items)  # same items, matched by id
        self.assertEqual(self.items(status="superseded"), [])
        renamed = self.d_logs(run, "role_renamed")
        self.assertEqual(
            [(l.hub_id, l.old_value, l.new_value) for l in renamed], [(self.lead_role, "Program Lead", "Lead Researcher")]
        )
        self.assertEqual(len(self.d_logs(run, "designation_renamed")), 1)
        self.assertEqual(run.summary["role_renames"], {"roles_renamed": 1})
        self.assertTrue(run.summary["renames_started"])
        self.assertNotIn("role_renames", run.summary["steps"])
        # The run note counts the rename as "updated".
        from app.services.airtable_sync import notifications

        note = (
            self.db.query(NotificationV2)
            .filter(NotificationV2.excerpt.like("Airtable sync finished%"))
            .order_by(NotificationV2.id.desc())
            .first()
        )
        updated = notifications._step_total(run.summary, notifications.UPDATED_COUNTS) + 1
        self.assertTrue(note.excerpt.startswith(f"Airtable sync finished: {updated} updated,"), note.excerpt)

    def test_whatever_steps_were_ticked(self) -> None:
        self.run_sync()
        self.rename_option("chLEAD", "Lead Researcher")
        self.run_sync(steps=("clusters",))
        self.assertEqual(self.role_name(self.lead_role), "Lead Researcher")

    def test_a_failed_run_renames_nothing(self) -> None:
        self.run_sync()
        self.rename_option("chLEAD", "Lead Researcher")
        self.step_functions_boom()
        run = self.run_any()
        self.assertEqual(run.status, "failed")
        self.assertEqual(self.role_name(self.lead_role), "Program Lead")

    def step_functions_boom(self) -> None:
        from app.services.airtable_sync.steps import STEP_FUNCTIONS

        def boom(_ctx):
            raise RuntimeError("boom")

        runner_factory = self.make_runner

        def make() -> SyncRunner:
            runner = runner_factory()
            runner.step_functions = {**STEP_FUNCTIONS, "program_roles": boom}
            return runner

        self.make_runner = make  # type: ignore[method-assign]

    def test_a_preview_renames_nothing_and_logs_what_it_would(self) -> None:
        self.run_sync()
        self.rename_option("chLEAD", "Lead Researcher")
        run = self.run_sync(preview=True)
        self.assertEqual(self.role_name(self.lead_role), "Program Lead")
        self.assertEqual(self.mapping("Program Lead").last_seen_name, "Program Lead")
        would = self.d_logs(run, "would_rename_role")
        self.assertEqual([(l.old_value, l.new_value) for l in would], [("Program Lead", "Lead Researcher")])
        self.assertEqual(run.summary["role_renames"], {"would_rename": 1})
        self.assertNotIn("renames_started", run.summary)
        self.assertEqual(len(self.d_logs(run, "designation_renamed")), 1)

    def test_a_preview_logs_would_raise_role_not_renamed(self) -> None:
        self.run_sync()
        self.rename_option("chLEAD", "Fellow")
        run = self.run_sync(preview=True)
        self.assertEqual(len(self.d_logs(run, "would_raise_role_not_renamed")), 1)
        self.assertEqual(self.d_items("role_not_renamed"), [])

    def test_a_taken_name_raises_role_not_renamed_until_it_is_free(self) -> None:
        self.run_sync()
        self.rename_option("chLEAD", "Fellow")  # the unmapped Fellow role has it
        run = self.run_sync()
        self.assertEqual(self.role_name(self.lead_role), "Program Lead")
        [it] = self.d_items("role_not_renamed")
        self.assertEqual(it.airtable_record_id, "chLEAD")
        self.assertEqual(it.hub_id, self.lead_role)
        self.assertEqual(
            {k: it.payload[k] for k in ("reason", "wanted_name", "role_name", "held_by_role_id", "held_by_role_name")},
            {
                "reason": "name_taken",
                "wanted_name": "Fellow",
                "role_name": "Program Lead",
                "held_by_role_id": self.fellow_role,
                "held_by_role_name": "Fellow",
            },
        )
        self.assertEqual(run.summary["role_renames"]["roles_not_renamed"], 1)
        self.run_sync()
        self.assertEqual(len(self.d_items("role_not_renamed")), 1)  # refreshed, not doubled

        self.db.get(RoleV2, self.fellow_role).name = "Fellow (old)"
        self.db.commit()
        self.run_sync()
        self.assertEqual(self.role_name(self.lead_role), "Fellow")
        self.assertEqual(self.d_items("role_not_renamed"), [])
        self.assertEqual(self.d_items("role_not_renamed", status="resolved")[0].resolution, "auto_closed")

    def test_role_not_renamed_closes_when_the_mapping_goes(self) -> None:
        self.run_sync()
        self.rename_option("chLEAD", "Fellow")
        self.run_sync()
        self.assertEqual(len(self.d_items("role_not_renamed")), 1)
        # The mapping followed its option ("Fellow" was free among mappings).
        self.db.delete(self.db.query(AirtableDesignationMappingV2).filter_by(choice_id="chLEAD").one())
        self.db.commit()
        self.run_sync()
        self.assertEqual(self.d_items("role_not_renamed"), [])

    def test_too_long_and_system_roles_are_not_renamed(self) -> None:
        self.run_sync()
        self.rename_option("chLEAD", "L" * 256)
        self.db.get(RoleV2, self.member_role).is_system = True  # made system after it was mapped
        self.db.commit()
        self.rename_option("chMEM", "Associate")
        self.run_sync()
        reasons = {i.airtable_record_id: i.payload["reason"] for i in self.d_items("role_not_renamed")}
        self.assertEqual(reasons, {"chLEAD": "too_long", "chMEM": "system_role"})
        self.assertEqual(self.role_name(self.member_role), "Member")

    def test_a_name_freed_in_the_same_run_is_taken_on_a_retry(self) -> None:
        self.run_sync()
        # Member's option takes Program Lead's old name; Program Lead's moves on.
        self.rename_option("chLEAD", "Lead 2")
        self.rename_option("chMEM", "Program Lead", rows=False)
        for r in self.tables[T_ROLES]["records"]:
            if r["fields"]["Designation"] == "Member":
                r["fields"]["Designation"] = "Program Lead"
        run = self.run_sync()
        self.assertEqual(self.role_name(self.lead_role), "Lead 2")
        self.assertEqual(self.role_name(self.member_role), "Program Lead")
        self.assertEqual(run.summary["role_renames"]["roles_renamed"], 2)
        # Before the steps the Member mapping could not take "Program Lead"
        # (the other mapping held it): logged once, matched by id meanwhile.
        # The renames step re-reads the mappings, and by then it is free.
        self.assertEqual(len(self.d_logs(run, "designation_name_taken")), 1)
        self.assertEqual(run.summary["designation_sync"]["designations_not_renamed"], 1)
        self.assertEqual(run.summary["role_renames"]["designations_renamed"], 1)
        m = self.db.query(AirtableDesignationMappingV2).filter_by(choice_id="chMEM").one()
        self.assertEqual((m.designation, m.last_seen_name), ("Program Lead", "Program Lead"))
        self.assertEqual(self.d_items("role_not_renamed"), [])
        # Everyone keeps their roles.
        self.assertIn((self.member_role, self.sid(P1), "airtable_sync"), self.assignments(self.uid(1)))
        self.assertIn((self.lead_role, self.sid(P2), "airtable_sync"), self.assignments(self.uid(1)))
        run = self.run_sync()
        self.assertEqual(self.logs(run, "role_renamed"), [])
        self.assertEqual(self.d_logs(run, "designation_name_taken"), [])

    def test_a_swap_is_left_as_role_not_renamed(self) -> None:
        self.run_sync()
        self.options = [
            DesignationOption(o.id, {"Member": "Program Lead", "Program Lead": "Member"}.get(o.name, o.name))
            for o in self.options
        ]
        self.run_sync()
        self.assertEqual((self.role_name(self.member_role), self.role_name(self.lead_role)), ("Member", "Program Lead"))
        self.assertEqual({i.airtable_record_id for i in self.d_items("role_not_renamed")}, {"chMEM", "chLEAD"})


class TestDesignationWarnings(Fixture):
    def test_designation_removed_while_gone_and_closed_when_back(self) -> None:
        self.run_sync()
        self.drop_option("chADV")
        run = self.run_sync()
        [it] = self.d_items("designation_removed")
        self.assertEqual(it.airtable_record_id, "chADV")
        self.assertEqual(
            {k: it.payload[k] for k in ("reason", "designation", "action")},
            {"reason": "option_gone", "designation": "Advisor", "action": "dont_sync"},
        )
        # Its rows still resolve by the mapping's name: still Don't sync.
        self.assertEqual(self.items("unmapped_designation", rid=key(7, P1)), [])
        self.run_sync()
        self.assertEqual(len(self.d_items("designation_removed")), 1)  # raised once
        self.options.append(DesignationOption("chADV", "Advisor"))
        self.run_sync()
        self.assertEqual(self.d_items("designation_removed"), [])
        self.assertIsNotNone(run)

    def test_designation_removed_closes_when_the_mapping_is_removed(self) -> None:
        self.run_sync()
        self.drop_option("chADV")
        self.run_sync()
        self.db.delete(self.mapping("Advisor"))
        self.db.commit()
        self.run_sync()
        self.assertEqual(self.d_items("designation_removed"), [])

    def test_a_mapping_no_option_has_is_removed_no_option(self) -> None:
        self.db.add(AirtableDesignationMappingV2(designation="Ghost", action="dont_sync", updated_at=_now()))
        self.db.commit()
        self.run_sync()
        ghost = self.mapping("Ghost")
        [it] = [i for i in self.d_items("designation_removed") if i.payload["designation"] == "Ghost"]
        self.assertEqual((it.airtable_record_id, it.payload["reason"]), (f"mapping:{ghost.id}", "no_option"))

    def test_designation_added_closes_once_the_option_is_mapped(self) -> None:
        self.run_sync()
        self.assertEqual(len(self.d_items("designation_added")), 1)
        rows = self.current_rows() + [{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}]
        self.assertEqual(self.put(rows).status_code, 200)
        self.run_sync()
        self.assertEqual(self.d_items("designation_added"), [])
        self.assertEqual(self.ids()["Wizard"], "chWIZ")
        self.assertIn((self.fellow_role, self.sid(P1), "airtable_sync"), self.assignments(self.uid(8)))
        # Fellow is renamed... to its Designation's name, "Wizard".
        self.assertEqual(self.role_name(self.fellow_role), "Wizard")

    def test_the_items_take_no_answer(self) -> None:
        self.run_sync()
        it = self.d_items("designation_added")[0]
        res = self.resolve(it.id, "skip")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(res.json()["detail"]["code"], "item_has_no_choices")

    def test_a_preview_writes_no_ids_and_no_items(self) -> None:
        counts = self.hub_counts()
        run = self.run_sync(preview=True)
        self.assertEqual(self.hub_counts(), counts)
        self.assertEqual(len(self.d_logs(run, "designation_id_filled")), 3)
        self.assertEqual(len(self.d_logs(run, "would_raise_designation_added")), 1)


class TestResolutionById(Fixture):
    def test_dont_sync_follows_its_option_after_a_rename(self) -> None:
        self.run_sync()
        items = self.open_items()
        self.rename_option("chADV", "Observer")
        self.run_sync()
        self.assertEqual(self.mapping("Observer").choice_id, "chADV")
        self.assertEqual(self.items("unmapped_designation", rid=key(7, P1)), [])
        self.assertEqual(self.open_items(), items)

    def test_without_options_resolution_is_by_name_as_before(self) -> None:
        index = designations.DesignationIndex.from_db(self.db)
        self.assertFalse(index.by_id_mode)
        res = index.resolve(" program lead ")
        self.assertEqual((res.option_id, res.action, res.role_id), (None, "role", self.lead_role))
        self.assertEqual(index.resolve("Nobody"), designations.Resolution())

    def test_by_id_a_name_without_option_falls_back_to_the_mapping(self) -> None:
        views = [designations.MappingView(1, "Member", "role", self.member_role, None)]
        index = designations.DesignationIndex(views, [DesignationOption("chX", "Other")])
        self.assertEqual(index.resolve("member").role_id, self.member_role)

    def test_a_remembered_answer_survives_the_switch_to_ids_and_a_rename(self) -> None:
        with self.gate(False):
            self.run_sync()
        it = self.item("unmapped_designation", key(8, P1))
        name_fp = it.fingerprint
        self.resolved_ok(it.id, "skip")
        self.run_sync()  # options read: met through the name-based alias
        self.db.expire_all()
        answered = self.db.get(AirtableSyncItemV2, it.id)
        self.assertEqual(answered.status, "resolved")
        self.assertNotEqual(answered.fingerprint, name_fp)
        self.assertEqual(answered.fingerprint, fingerprint("unmapped_designation", {"designation_id": "chWIZ"}))
        self.assertEqual(self.items("unmapped_designation", rid=key(8, P1)), [])
        self.rename_option("chWIZ", "Sorcerer")
        self.run_sync()
        self.assertEqual(self.items("unmapped_designation", rid=key(8, P1)), [])  # still remembered, by id

    def test_the_duplicate_pair_item_is_id_based_when_all_resolve(self) -> None:
        self.run_sync()
        it = self.item("duplicate_program_role", key(9, P1))
        self.assertEqual(
            it.fingerprint, fingerprint("duplicate_program_role", {"designation_ids": ["chLEAD", "chMEM"]})
        )
        self.assertEqual(it.payload[NAME_INPUTS_KEY], {"designations": ["member", "program lead"]})


class TestResetScript(Fixture):
    def test_an_answer_given_before_the_ids_survives_a_reset_and_another_base(self) -> None:
        """An answer remembered by NAME (before the options were read) is
        upgraded to the id on the first run with the gate on. It must then
        carry the name inputs, or the reset could not put its name hash
        back and the answer would be lost on a base with other ids."""
        with self.gate(False):
            self.run_sync()
            it = self.item("unmapped_designation", key(8, P1))
            self.resolved_ok(it.id, "skip")
        name_fp = fingerprint("unmapped_designation", {"designation": "wizard"})
        self.assertEqual(self.db.get(AirtableSyncItemV2, it.id).fingerprint, name_fp)
        self.assertNotIn(NAME_INPUTS_KEY, self.db.get(AirtableSyncItemV2, it.id).payload)
        payload_before = dict(self.db.get(AirtableSyncItemV2, it.id).payload)

        self.run_sync()  # the gate is on: met through the name, upgraded to the id
        self.db.expire_all()
        upgraded = self.db.get(AirtableSyncItemV2, it.id)
        self.assertEqual(upgraded.fingerprint, fingerprint("unmapped_designation", {"designation_id": "chWIZ"}))
        self.assertEqual(upgraded.payload, {**payload_before, NAME_INPUTS_KEY: {"designation": "wizard"}})
        self.assertEqual(self.items("unmapped_designation", rid=key(8, P1)), [])

        self.assertIn((it.id, "unmapped_designation", "resolved"), reset(self.db)["items"])
        self.db.commit()
        self.assertEqual(self.db.get(AirtableSyncItemV2, it.id).fingerprint, name_fp)

        # Another base: the same names under other ids.
        self.options = [DesignationOption("other" + o.id, o.name) for o in self.options]
        self.run_sync()
        self.db.expire_all()
        self.assertEqual(
            self.db.get(AirtableSyncItemV2, it.id).fingerprint,
            fingerprint("unmapped_designation", {"designation_id": "otherchWIZ"}),
        )
        self.assertEqual(self.items("unmapped_designation", rid=key(8, P1)), [])  # answer kept

    def test_dry_run_changes_nothing_and_commit_puts_the_names_back(self) -> None:
        self.run_sync()
        it = self.item("unmapped_designation", key(8, P1))
        self.resolved_ok(it.id, "skip")
        self.run_sync()
        id_fp = fingerprint("unmapped_designation", {"designation_id": "chWIZ"})
        name_fp = fingerprint("unmapped_designation", {"designation": "wizard"})

        result = reset(self.db)  # dry run: the caller rolls back
        self.assertEqual(sorted(result["mappings"]), ["Advisor", "Member", "Program Lead"])
        self.assertIn((it.id, "unmapped_designation", "resolved"), result["items"])
        self.db.rollback()
        self.assertEqual(self.ids()["Member"], "chMEM")
        self.assertEqual(self.db.get(AirtableSyncItemV2, it.id).fingerprint, id_fp)

        reset(self.db)
        self.db.commit()
        self.assertEqual(set(self.ids().values()), {None})
        self.assertEqual({m.last_seen_name for m in self.db.query(AirtableDesignationMappingV2)}, {None})
        self.assertEqual(self.db.get(AirtableSyncItemV2, it.id).fingerprint, name_fp)
        open_before = self.open_items()

        self.run_sync()  # fills the ids again, upgrades through the alias
        self.assertEqual(self.ids()["Member"], "chMEM")
        self.db.expire_all()
        self.assertEqual(self.db.get(AirtableSyncItemV2, it.id).fingerprint, id_fp)
        self.assertEqual(self.items("unmapped_designation", rid=key(8, P1)), [])  # answer kept
        self.assertEqual(self.open_items(), open_before)
        self.assertTrue(reset(self.db)["items"])  # id-based again: a reset would rewrite them
        self.db.rollback()


# ---------------------------------------------------------
# Saving mappings (MW28, MW33, decision 14) and which run renames
# ---------------------------------------------------------


class TestSave(Fixture):
    def conflict(self, rows: list[dict]) -> dict:
        res = self.put(rows)
        self.assertEqual(res.status_code, 409, res.text)
        return res.json()["detail"]

    def test_a_role_already_mapped_is_refused(self) -> None:
        detail = self.conflict(
            [
                {"designation": "Member", "action": "role", "role_id": self.member_role},
                {"designation": "Associate", "action": "role", "role_id": self.member_role},
            ]
        )
        self.assertEqual(detail["code"], "role_already_mapped")
        self.assertEqual(
            detail["message"], "'Member' already follows the Designation 'Member'. A role can follow only one Designation."
        )

    def test_system_admin_and_public_roles_are_refused(self) -> None:
        self.db.get(RoleV2, self.fellow_role).is_system = True
        self.db.commit()
        detail = self.conflict([{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}])
        self.assertEqual(detail["code"], "system_role_not_allowed")
        self.assertEqual(detail["message"], "'Fellow' is a system role and cannot be given by the Airtable sync.")
        self.assertEqual(
            self.conflict([{"designation": "Wizard", "action": "role", "role_id": self.admin_role}])["code"],
            "admin_role_not_allowed",
        )
        self.assertEqual(
            self.conflict([{"designation": "Wizard", "action": "role", "role_id": self.user_role}])["code"],
            "public_role_not_allowed",
        )

    def test_choice_ids_must_be_unique_in_a_request(self) -> None:
        detail = self.conflict(
            [
                {"designation": "Member", "action": "dont_sync", "choice_id": "chX"},
                {"designation": "Advisor", "action": "dont_sync", "choice_id": "chX"},
            ]
        )
        self.assertEqual(detail["code"], "duplicate_choice_id")

    def test_rows_match_by_id_first_and_a_save_never_clears_an_id(self) -> None:
        self.run_sync()
        before = {m.designation: m.id for m in self.db.query(AirtableDesignationMappingV2)}
        rows = self.current_rows()  # no choice ids sent
        self.assertEqual(self.put(rows).status_code, 200)
        self.assertEqual(self.ids(), {"Member": "chMEM", "Program Lead": "chLEAD", "Advisor": "chADV"})
        rows[0] = {**rows[0], "designation": "Member (renamed here)", "choice_id": "chMEM"}
        self.assertEqual(self.put(rows).status_code, 200, self.put(rows).text)
        m = self.db.query(AirtableDesignationMappingV2).filter_by(choice_id="chMEM").one()
        self.assertEqual((m.id, m.designation), (before["Member"], "Member (renamed here)"))

    def test_two_rows_may_swap_their_roles_in_one_save(self) -> None:
        res = self.put(
            [
                {"designation": "Member", "action": "role", "role_id": self.lead_role},
                {"designation": "Program Lead", "action": "role", "role_id": self.member_role},
                {"designation": "Advisor", "action": "dont_sync"},
            ]
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.mapping("Member").role_id, self.lead_role)

    def test_the_answer_says_which_run_renames(self) -> None:
        rows = self.current_rows() + [{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}]
        data = self.put(rows).json()["data"]
        self.assertEqual(
            data["renames"],
            [
                {
                    "mapping_id": self.mapping("Wizard").id,
                    "role_id": self.fellow_role,
                    "role_name": "Fellow",
                    "new_name": "Wizard",
                    "by": "next_run",
                    "run_id": None,
                }
            ],
        )
        self.assertEqual(data["mappings"][-1]["choice_id"], None)

    def add_running(self, *, trigger: str = "manual", summary: dict | None = None) -> AirtableSyncRunV2:
        now = _now()
        run = AirtableSyncRunV2(
            steps=list(ALL_STEPS),
            trigger=trigger,
            status="running",
            started_by_email=ADMIN_EMAIL,
            started_at=now,
            heartbeat_at=now,
            summary=summary or {"preview": trigger == "preview"},
        )
        self.db.add(run)
        self.db.commit()
        return run

    def test_a_save_during_a_run_before_its_renames_step_is_this_run(self) -> None:
        run = self.add_running()
        rows = self.current_rows() + [{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}]
        res = self.put(rows)
        self.assertEqual(res.status_code, 200, res.text)  # never refused for a running run
        [rename] = res.json()["data"]["renames"]
        self.assertEqual((rename["by"], rename["run_id"]), ("this_run", run.id))

    def test_a_save_after_the_renames_step_started_is_next_run(self) -> None:
        self.add_running(summary={"preview": False, "renames_started": True})
        rows = self.current_rows() + [{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}]
        [rename] = self.put(rows).json()["data"]["renames"]
        self.assertEqual((rename["by"], rename["run_id"]), ("next_run", None))

    def test_a_running_preview_or_a_stale_run_is_next_run(self) -> None:
        run = self.add_running(trigger="preview")
        rows = self.current_rows() + [{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}]
        self.assertEqual(self.put(rows).json()["data"]["renames"][0]["by"], "next_run")
        run = self.db.get(AirtableSyncRunV2, run.id)
        run.trigger, run.heartbeat_at = "manual", _now() - timedelta(days=1)
        self.db.commit()
        self.assertEqual(self.put(rows).json()["data"]["renames"][0]["by"], "next_run")

    def test_the_run_renames_what_the_save_committed_first(self) -> None:
        """The save lands between the steps and the renames step: the run
        re-reads the mappings and renames the role (decision 3; the lock
        itself is a no-op on SQLite, see the handoff)."""
        self.run_sync()
        rows = self.current_rows() + [{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}]
        original = designations.rename_roles

        def save_then_rename(ctx, options, mark_started=None):
            self.assertEqual(self.put(rows).json()["data"]["renames"][0]["by"], "this_run")
            return original(ctx, options, mark_started)

        with mock.patch.object(designations, "rename_roles", save_then_rename):
            run = self.run_sync()
        self.assertEqual(self.role_name(self.fellow_role), "Wizard")
        self.assertEqual(self.ids()["Wizard"], "chWIZ")
        self.assertEqual(run.summary["role_renames"]["roles_renamed"], 1)

    def test_gate_off_no_renames_are_announced(self) -> None:
        with self.gate(False):
            rows = self.current_rows() + [{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}]
            self.assertEqual(self.put(rows).json()["data"]["renames"], [])
        # The save rules hold with the gate off.
        with self.gate(False):
            self.assertEqual(
                self.conflict(
                    [
                        {"designation": "A", "action": "role", "role_id": self.lead_role},
                        {"designation": "B", "action": "role", "role_id": self.lead_role},
                    ]
                )["code"],
                "role_already_mapped",
            )


# ---------------------------------------------------------
# A mapped role's name (MW30) and deleting it (MW31, MW34)
# ---------------------------------------------------------


class TestRoleGuards(Fixture):
    def patch_role(self, role_id: int, body: dict):
        return self.client.patch(f"/v2/rbac/roles/{role_id}", json=body, headers=self.auth(ADMIN_EMAIL))

    def test_a_mapped_role_cannot_be_renamed_by_anyone(self) -> None:
        res = self.patch_role(self.lead_role, {"name": "Lead"})
        self.assertEqual(res.status_code, 409, res.text)
        detail = res.json()["detail"]
        self.assertEqual(detail["code"], "role_name_follows_designation")
        self.assertEqual(
            detail["message"],
            "This role is mapped to the Designation 'Program Lead' in Airtable, so its name can't be changed here. "
            "To rename it, remove the mapping in the Airtable Sync settings first.",
        )
        self.assertEqual(self.role_name(self.lead_role), "Program Lead")

    def test_the_same_name_description_and_depth_stay_editable(self) -> None:
        res = self.patch_role(self.lead_role, {"name": "Program Lead", "description": "Leads a program"})
        self.assertEqual(res.status_code, 200, res.text)
        self.db.expire_all()
        self.assertEqual(self.db.get(RoleV2, self.lead_role).description, "Leads a program")

    def test_with_the_gate_off_too(self) -> None:
        with self.gate(False):
            self.assertEqual(self.patch_role(self.member_role, {"name": "Members"}).status_code, 409)

    def test_unmapped_roles_and_the_sync_itself_can_rename(self) -> None:
        self.assertEqual(self.patch_role(self.fellow_role, {"name": "Fellows"}).status_code, 200)
        rbac_service.update_role(
            self.db, self.lead_role, name="Lead", description=None, depth=None,
            description_provided=False, follow_designation=True,
        )
        self.db.commit()
        self.assertEqual(self.role_name(self.lead_role), "Lead")

    def test_a_dont_sync_mapping_does_not_hold_a_name(self) -> None:
        # Advisor's mapping names no role; no role is held by it.
        self.assertEqual(self.patch_role(self.fellow_role, {"name": "Advisor"}).status_code, 200)

    def test_deleting_a_mapped_role_deletes_its_mapping(self) -> None:
        self.db.add(AirtableDesignationMappingV2(designation="Wizard", action="role", role_id=self.fellow_role, updated_at=_now()))
        self.db.commit()
        res = self.client.delete(f"/v2/rbac/roles/{self.fellow_role}", headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 204, res.text)
        self.assertIsNone(self.mapping("Wizard"))
        self.run_sync()
        # The option is unmapped again: designation_added.
        self.assertEqual([i.airtable_record_id for i in self.d_items("designation_added")], ["chWIZ"])

    def test_the_foreign_key_cascades(self) -> None:
        self.db.add(AirtableDesignationMappingV2(designation="Wizard", action="role", role_id=self.fellow_role, updated_at=_now()))
        self.db.commit()
        self.db.execute(text("DELETE FROM roles WHERE id = :i"), {"i": self.fellow_role})
        self.db.commit()
        self.assertIsNone(self.mapping("Wizard"))

    def test_an_old_row_without_its_role_is_unmapped_role_deleted(self) -> None:
        """MW34: a row left from before the CASCADE (action 'role', no role)."""
        self.db.add(AirtableDesignationMappingV2(designation="Wizard", action="role", role_id=None, updated_at=_now()))
        self.db.commit()
        self.run_sync()
        self.assertEqual(self.item("unmapped_designation", key(8, P1)).payload["reason"], "role_deleted")
        self.assertEqual(self.ids()["Wizard"], "chWIZ")
        self.assertEqual(self.d_items("role_not_renamed"), [])


# ---------------------------------------------------------
# The mapping screen (decision 18)
# ---------------------------------------------------------


class TestMappingScreen(Fixture):
    def get(self, options=None, error: Exception | None = None):
        reader = mock.Mock(side_effect=error, return_value=options)
        with mock.patch.object(airtable_reader, "configured_source", return_value="middleware"), mock.patch.object(
            airtable_reader, "build_config", return_value=SimpleNamespace(api_key=MW_KEY)
        ), mock.patch.object(middleware_source, "read_designation_options", reader):
            res = self.client.get("/v2/airtable-sync/mappings", headers=self.auth(ADMIN_EMAIL))
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["data"], reader

    def test_options_are_listed_live_quick_with_ids_and_stale_rows(self) -> None:
        self.run_sync()
        self.db.add(AirtableDesignationMappingV2(designation="Ghost", action="dont_sync", updated_at=_now()))
        self.db.commit()
        options = [DesignationOption("chMEM", "Member"), DesignationOption("chLEAD", "Lead Researcher"), DesignationOption("chWIZ", "Wizard"), DesignationOption("chNEW", "Advisor")]
        data, reader = self.get(options)
        self.assertEqual(reader.call_args.kwargs, {"quick": True})
        self.assertTrue(data["choices_complete"])
        self.assertIsNone(data["choices_error"])
        self.assertEqual(data["designation_choices"], ["Member", "Lead Researcher", "Wizard", "Advisor"])
        self.assertEqual(data["designation_options"][1], {"id": "chLEAD", "name": "Lead Researcher"})
        stale = {m["designation"]: m["stale"] for m in data["mappings"]}
        # Advisor's option (chADV) is gone; a new option has its name, but
        # the row is matched by id.
        self.assertEqual(stale, {"Member": False, "Program Lead": False, "Advisor": True, "Ghost": True})
        self.assertEqual(data["unmapped_choices"], ["Wizard", "Advisor"])
        lead = next(m for m in data["mappings"] if m["designation"] == "Program Lead")
        self.assertEqual((lead["choice_id"], lead["last_seen_name"]), ("chLEAD", "Program Lead"))

    def test_a_row_without_an_id_is_matched_by_name(self) -> None:
        data, _ = self.get([DesignationOption(i, n) for i, n in OPTIONS])
        self.assertEqual({m["designation"]: m["stale"] for m in data["mappings"]}, {"Member": False, "Program Lead": False, "Advisor": False})
        self.assertEqual(data["unmapped_choices"], ["Wizard"])

    def test_a_failed_read_is_a_choices_error_without_the_key(self) -> None:
        with self.assertLogs("app.routers.airtable_sync", "WARNING") as logs:
            data, _ = self.get(error=AirtableReadError("The middleware answered HTTP 503 while reading /designation-options."))
        self.assertEqual(data["choices_error"], "Could not read the Designation options from the middleware.")
        self.assertEqual(data["designation_choices"], [])
        self.assertNotIn(MW_KEY, json.dumps(data))
        self.assertFalse(any(MW_KEY in line for line in logs.output))

    def test_gate_off_keeps_the_stopgap(self) -> None:
        with self.gate(False):
            data, reader = self.get([])
        reader.assert_not_called()
        self.assertFalse(data["choices_complete"])
        self.assertEqual(data["designation_options"], [])
        self.assertNotIn("stale", {k for m in data["mappings"] for k, v in m.items() if v})


# ---------------------------------------------------------
# Middleware mode end to end, with the real `active` check
# ---------------------------------------------------------


class TestMiddlewareMode(MiddlewareRunCase):
    def make_runner(self) -> SyncRunner:
        runner = super().make_runner()
        runner.options_reader = self.read_options
        return runner

    def setUp(self) -> None:
        super().setUp()
        self.options_error: Exception | None = None
        self.reads = 0

    def read_options(self, config) -> list[DesignationOption]:
        self.reads += 1
        self.assertEqual(config.source, "middleware")
        if self.options_error is not None:
            raise self.options_error
        return [DesignationOption("chMEM", "Member"), DesignationOption("chLEAD", "Program Lead")]

    def test_gate_off_reads_no_options(self) -> None:
        run = self.run_once()
        self.assertEqual(run.status, "succeeded", run.error)
        self.assertEqual(self.reads, 0)
        self.assertNotIn("designation_sync", run.summary)

    def test_gate_on_reads_them_and_the_key_never_leaks(self) -> None:
        with mock.patch.object(designations, "DESIGNATION_OPTIONS_READY", True):
            run = self.run_once()
            self.assertEqual(run.status, "succeeded", run.error)
            self.assertEqual(self.reads, 1)
            self.assertEqual(run.summary["designation_options"], 2)
            self.options_error = AirtableReadError(f"Could not reach {MW_KEY}")
            run = self.run_once()
        self.assertEqual((run.status, run.error), ("failed", "Could not reach ***"))
        self.assertNotIn(MW_KEY, json.dumps(run.summary))
        self.db.expire_all()
        for row in self.db.query(AirtableSyncLogV2):
            self.assertNotIn(MW_KEY, f"{row.old_value} {row.new_value} {row.subject}")

    def test_direct_mode_stays_by_name(self) -> None:
        self.assertFalse(designations.active(airtable_reader.build_config(SimpleNamespace(**{**MW_FULL_SETTINGS, "AIRTABLE_SYNC_SOURCE": "airtable"}))))
        with mock.patch.object(designations, "DESIGNATION_OPTIONS_READY", True):
            self.assertTrue(designations.active(airtable_reader.build_config(SimpleNamespace(**MW_FULL_SETTINGS))))
            self.assertFalse(designations.active(airtable_reader.build_config(SimpleNamespace(**{**MW_FULL_SETTINGS, "AIRTABLE_SYNC_SOURCE": "airtable"}))))


# ---------------------------------------------------------
# Added after the mutation checks
# ---------------------------------------------------------


class TestByIdWhenNamesDisagree(Fixture):
    """A mapping whose text could not follow its option (the name was held
    by another mapping): matching must go by id, not by name."""

    def setUp(self) -> None:
        super().setUp()
        self.run_sync()
        self.db.add(AirtableDesignationMappingV2(designation="Associate", action="dont_sync", updated_at=_now()))
        self.db.commit()
        self.rename_option("chMEM", "Associate")

    def test_rows_follow_the_option_not_the_mapping_with_that_name(self) -> None:
        member_on_p1 = (self.member_role, self.sid(P1), "airtable_sync")
        run = self.run_sync()
        m = self.db.query(AirtableDesignationMappingV2).filter_by(choice_id="chMEM").one()
        self.assertEqual((m.designation, m.last_seen_name), ("Member", "Associate"))
        # The "Associate" mapping is not given chMEM, which Member holds.
        self.assertIsNone(self.mapping("Associate").choice_id)
        self.assertIn(member_on_p1, self.assignments(self.uid(1)))
        self.assertEqual(self.items("assignment_removed", rid=key(1, P1)), [])
        self.assertEqual(len(self.d_logs(run, "designation_name_taken")), 1)
        run = self.run_sync()
        self.assertEqual(self.d_logs(run, "designation_name_taken"), [])  # logged once
        self.assertIn(member_on_p1, self.assignments(self.uid(1)))


class TestFingerprintsMoveToIds(Fixture):
    """Items raised before the options were read (name-based) are refreshed,
    not superseded, and take their id-based fingerprint."""

    def assert_moved(self, kind: str, rid: str, entity: str, id_inputs: dict) -> None:
        it = self.item(kind, rid, entity=entity)
        self.run_sync()  # gate on
        again = self.item(kind, rid, entity=entity)
        self.assertEqual(again.id, it.id)
        self.assertEqual(again.fingerprint, fingerprint(kind, id_inputs))

    def test_unmapped_designation(self) -> None:
        with self.gate(False):
            self.run_sync()
        self.assert_moved("unmapped_designation", key(8, P1), "program_role", {"designation_id": "chWIZ"})

    def test_assignment_removed_by_dont_sync(self) -> None:
        with self.gate(False):
            self.run_sync()
            self.set_designation(1, P1, "Advisor")
            self.run_sync()
        self.assert_moved(
            "assignment_removed", key(1, P1), "program_role", {"reason": "dont_sync", "designation_id": "chADV"}
        )

    def test_assignment_conflict(self) -> None:
        with self.gate(False):
            self.run_sync()
            self.edit_row(self.managed(key(1, P1)).id, role_id=self.fellow_role)
            self.set_designation(1, P1, "Program Lead")
            self.run_sync()
        self.assert_moved(
            "assignment_conflict",
            key(1, P1),
            "program_role",
            {"designation_id": "chLEAD", "role_id": self.lead_role, "scope_id": self.sid(P1)},
        )

    def test_no_program_roles(self) -> None:
        self.set_designation(7, P2, "Advisor")
        with self.gate(False):
            self.run_sync()
        self.assert_moved(
            "no_program_roles", U(7), "user", {"dont_sync_rows": [[P1, "chADV"], [P2, "chADV"]]}
        )
        self.assertEqual(
            self.item("no_program_roles", U(7), entity="user").payload[NAME_INPUTS_KEY],
            {"dont_sync_rows": [[P1, "Advisor"], [P2, "Advisor"]]},
        )

    def test_the_users_step_resolves_dont_sync_by_id(self) -> None:
        """Advisor is ambiguous among the options: its rows are held, not
        Don't sync, so the person is not someone with no Program Roles."""
        self.set_designation(7, P2, "Advisor")
        self.options = [o for o in self.options if o.id != "chADV"] + [
            DesignationOption("chA1", "ADVISOR"),
            DesignationOption("chA2", "advisor"),
        ]
        self.run_sync()
        self.assertEqual(self.items("no_program_roles", rid=U(7), entity="user"), [])
        self.assertEqual(self.item("unmapped_designation", key(7, P1)).payload["reason"], "ambiguous")


class TestRenameEdges(Fixture):
    def test_a_rename_that_fails_on_write_is_rolled_back_and_the_run_goes_on(self) -> None:
        self.run_sync()
        self.rename_option("chMEM", "Associate")
        self.rename_option("chLEAD", "Lead 2")
        original = rbac_service.update_role

        def flaky(db, role_id, **kw):
            if role_id == self.lead_role:  # another writer took the name meanwhile
                db.get(RoleV2, role_id).name = "Fellow"
                db.flush()
            return original(db, role_id, **kw)

        with mock.patch.object(rbac_service, "update_role", flaky):
            run = self.run_sync()
        self.assertEqual(self.role_name(self.member_role), "Associate")
        self.assertEqual(self.role_name(self.lead_role), "Program Lead")
        [it] = self.d_items("role_not_renamed")
        self.assertEqual((it.airtable_record_id, it.payload["reason"]), ("chLEAD", "name_taken"))
        self.assertEqual(run.summary["role_renames"]["roles_renamed"], 1)

    def test_once_the_renames_step_read_the_mappings_a_save_is_next_run(self) -> None:
        self.run_sync()
        rows = self.current_rows() + [{"designation": "Wizard", "action": "role", "role_id": self.fellow_role}]
        original = designations.rename_roles
        answers = []

        def rename_then_save(ctx, options, mark_started=None):
            counts = original(ctx, options, mark_started)
            answers.append(self.put(rows).json()["data"]["renames"][0]["by"])
            return counts

        with mock.patch.object(designations, "rename_roles", rename_then_save):
            self.run_sync()
        self.assertEqual(answers, ["next_run"])


class TestSaveEdges(Fixture):
    def test_pending_renames_use_the_name_last_seen(self) -> None:
        m = self.mapping("Member")
        m.last_seen_name = "Associate"
        self.db.commit()
        renames = self.put(self.current_rows()).json()["data"]["renames"]
        self.assertEqual(
            [(r["role_id"], r["role_name"], r["new_name"]) for r in renames], [(self.member_role, "Member", "Associate")]
        )

    def test_the_save_takes_the_sync_lock(self) -> None:
        import app.routers.airtable_sync as sync_router

        with mock.patch.object(sync_router, "take_sync_lock") as lock:
            self.assertEqual(self.put(self.current_rows()).status_code, 200)
        lock.assert_called_once()

    def test_delete_role_deletes_the_mappings_itself(self) -> None:
        """Without relying on the foreign key (SQLite enforces it only with
        the pragma; the explicit delete covers any dialect)."""
        self.db.add(AirtableDesignationMappingV2(designation="Wizard", action="role", role_id=self.fellow_role, updated_at=_now()))
        self.db.commit()
        self.db.close()

        def pragma(on: bool) -> None:
            raw = self.engine.raw_connection()
            cur = raw.cursor()
            cur.execute(f"PRAGMA foreign_keys={'ON' if on else 'OFF'}")
            cur.close()
            raw.close()

        pragma(False)
        self.addCleanup(pragma, True)
        self.assertEqual(self.db.execute(text("PRAGMA foreign_keys")).scalar(), 0)
        self.db.rollback()
        self.assertTrue(rbac_service.delete_role(self.db, self.fellow_role))
        self.db.commit()
        self.assertIsNone(self.mapping("Wizard"))


if __name__ == "__main__":
    unittest.main()
