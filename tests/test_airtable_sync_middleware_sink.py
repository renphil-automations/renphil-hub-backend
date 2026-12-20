"""The middleware sink, phase C-1
(AI Docs/plan_airtable_middleware_2026-12-10.md §5.3 to §5.5).

The middleware is never called: the sink runs on a REAL `requests.Session`
with a fake transport adapter mounted (as in test_airtable_sync_middleware),
scripted per method and path, and a recording `sleep`. The answer bodies are
the ones of the middleware's API reference.

Also here: the environment's write switch (AIRTABLE_MIDDLEWARE_WRITES) and
the one function that decides whether a table's writes are live.
"""

from __future__ import annotations

import json
import logging
import re
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qsl, urlparse

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError
from requests.structures import CaseInsensitiveDict

# First: sets the placeholder DB environment before the app is imported.
from tests.test_airtable_sync_middleware import FakeAdapter, Reply, session_with  # isort: skip
from tests import test_airtable_sync_two_way_source_guard as guard  # noqa: E402

from app.schemas.airtable_sync import SyncStatusData  # noqa: E402
from app.services.airtable_sync import additions, airtable_reader  # noqa: E402
from app.services.airtable_sync import airtable_writer as w  # noqa: E402
from app.services.airtable_sync import middleware_sink as ms  # noqa: E402
from app.services.airtable_sync.settings_service import AirtableSyncError  # noqa: E402

KEY = "mwKEY-0123456789-VERY-SECRET"
URL = "https://mw.example.test"

CL1 = "recA1b2C3d4E5f6G7"
CL2 = "recH8i9J0k1L2m3N4"
PR1 = "recP1q2R3s4T5u6V7"
EM1 = "recE1m2P3l4O5y6E7"
RO1 = "recR1o2L3e4S5x6Y7"
NEW = "recN1e2W3n4E5w6N7"

LOGGER = "app.services.airtable_sync.middleware_sink"


def settings(**overrides) -> SimpleNamespace:
    """Middleware mode, every switch on."""
    base = {
        "AIRTABLE_SYNC_SOURCE": "middleware",
        "AIRTABLE_MIDDLEWARE_URL": URL,
        "AIRTABLE_MIDDLEWARE_API_KEY": KEY,
        "AIRTABLE_MIDDLEWARE_WRITES": "on",
        "AIRTABLE_SYNC_WRITE_SCOPES": True,
        "AIRTABLE_SYNC_WRITE_USERS": True,
        "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES": True,
    }
    return SimpleNamespace(**{**base, **overrides})


def rec(rid: str, **fields) -> dict:
    return {"id": rid, "createdTime": "2026-12-07T10:00:00.000Z", "fields": fields}


def recs(*records) -> dict:
    return {"records": list(records)}


def deleted(*ids) -> dict:
    return {"records": [{"id": i, "deleted": True} for i in ids]}


FIELDS_403 = {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": ["Budget", "name"]}}
RECORDS_403 = {"detail": {"error": "RECORDS_NOT_IN_VIEW", "records": [PR1]}}

ROLE = rec(RO1, **{"record_id": RO1, "employee_record_id": [EM1], "original_program_record_id": [PR1], "designation": "Member"})
ROLE_SEEN = {"designation": "Member", "employee_record_id": EM1, "original_program_record_id": [PR1]}
CLUSTER = rec(CL1, **{"record_id": CL1, "name": "Health", "origin": "Hub"})
CLUSTER_SEEN = {"name": "Health", "origin": "Hub"}

# What no user-facing message may hold: a plan, phase or decision reference.
PLAN_WORDS = re.compile(r"MW\d|§|(?i:phase)|R\d\d|C-\d")


class Wire(FakeAdapter):
    """FakeAdapter scripted per "METHOD /path": replies (or exceptions) in
    order, the last one repeating. A request nothing scripts fails the test."""

    def send(self, request, **kwargs):
        self.sent.append((request, kwargs))
        key = f"{request.method} {urlparse(request.url).path}"
        if key not in self.script:
            raise AssertionError(f"unexpected request: {key}")
        queue = self.script[key]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        response = requests.Response()
        response.status_code = item.status
        response._content = item.raw
        response.headers = CaseInsensitiveDict(item.headers)
        response.url = request.url
        response.request = request
        response.encoding = "utf-8"
        return response


class SinkCase(unittest.TestCase):
    def sink(self, script: dict | None = None, *, profile: str = "run", **overrides) -> ms.MiddlewareSink:
        self.adapter = Wire(script or {})
        self.sleeps: list[float] = []
        config = ms.build_sink_config(settings(**overrides))
        return ms.MiddlewareSink(config, profile=profile, session=session_with(self.adapter), sleep=self.sleeps.append)

    def methods(self) -> list[str]:
        return [request.method for request, _ in self.adapter.sent]

    def writes(self) -> list[str]:
        return [m for m in self.methods() if m != "GET"]

    def request(self, index: int = -1) -> requests.PreparedRequest:
        return self.adapter.sent[index][0]

    def body(self, index: int = -1) -> dict:
        return json.loads(self.request(index).body)

    def query(self, index: int = -1) -> list[tuple[str, str]]:
        return parse_qsl(urlparse(self.request(index).url).query)

    def fails(self, code: str, fn, *args, **kwargs) -> AirtableSyncError:
        with self.assertRaises(AirtableSyncError) as ctx:
            fn(*args, **kwargs)
        error = ctx.exception
        self.assertEqual(error.code, code, error.message)
        self.assert_clean(error)
        return error

    def assert_clean(self, error: AirtableSyncError) -> None:
        """Neither the key nor the URL; plain user-facing text."""
        text = error.message + repr(error.details)
        self.assertNotIn(KEY, text)
        self.assertNotIn("mw.example.test", text)
        self.assertNotIn("—", error.message)
        self.assertNotIn("§", error.message)
        self.assertIsNone(PLAN_WORDS.search(error.message), error.message)

    def everything_live(self, script: dict | None = None, **overrides) -> ms.MiddlewareSink:
        sink = self.sink(script, **overrides)
        self.assertTrue(all(sink.config.is_live(entity) for entity in ms.ENTITIES))
        return sink


# ---------------------------------------------------------
# The switch (airtable_writer) and everything that follows it
# ---------------------------------------------------------


class WriteSwitchTests(unittest.TestCase):
    def test_only_on_turns_the_environment_switch_on(self) -> None:
        for value in ("on", "ON", " ON ", "On\n"):
            self.assertTrue(w.middleware_writes_on(SimpleNamespace(AIRTABLE_MIDDLEWARE_WRITES=value)), repr(value))
        for value in (None, "", "  ", "off", "true", "True", "1", "yes", "enabled", "o n", True, 1):
            self.assertFalse(w.middleware_writes_on(SimpleNamespace(AIRTABLE_MIDDLEWARE_WRITES=value)), repr(value))
        self.assertFalse(w.middleware_writes_on(SimpleNamespace()))

    def test_middleware_mode_needs_both_switches(self) -> None:
        off = settings(AIRTABLE_MIDDLEWARE_WRITES="off")
        self.assertEqual(w.write_modes(off), {"scopes": "simulated", "users": "simulated", "program_roles": "simulated"})
        self.assertEqual(
            w.simulated_reasons(off),
            {"scopes": "environment_switch", "users": "environment_switch", "program_roles": "environment_switch"},
        )
        # (C-2: the direct writer's config is gone; the sink's says the same.)
        self.assertFalse(any(ms.build_sink_config(off).is_live(entity) for entity in ms.ENTITIES))

        on = settings(AIRTABLE_SYNC_WRITE_USERS=False)
        self.assertEqual(w.write_modes(on), {"scopes": "live", "users": "simulated", "program_roles": "live"})
        self.assertEqual(w.simulated_reasons(on), {"scopes": None, "users": "table_switch", "program_roles": None})
        config = ms.build_sink_config(on)
        self.assertEqual(
            {entity: config.is_live(entity) for entity in ms.ENTITIES},
            {"clusters": True, "programs": True, "users": False, "program_roles": True},
        )

    def test_the_environment_switch_wins_when_both_are_off(self) -> None:
        both_off = settings(AIRTABLE_MIDDLEWARE_WRITES=None, AIRTABLE_SYNC_WRITE_SCOPES=False)
        self.assertEqual(w.simulated_reason(both_off, w.SWITCH_SCOPES), "environment_switch")
        self.assertFalse(w.is_live(both_off, w.SWITCH_SCOPES))

    def test_unknown_values_are_off_in_middleware_mode(self) -> None:
        for value in (None, "", "true", "1", "yes"):
            self.assertEqual(
                w.simulated_reason(settings(AIRTABLE_MIDDLEWARE_WRITES=value), w.SWITCH_USERS), "environment_switch", value
            )

    def test_direct_mode_ignores_the_environment_switch(self) -> None:
        for source in (None, "", "airtable"):
            for env in (None, "off", "on"):
                s = settings(AIRTABLE_SYNC_SOURCE=source, AIRTABLE_MIDDLEWARE_WRITES=env, AIRTABLE_SYNC_WRITE_USERS=False)
                self.assertEqual(w.write_modes(s), {"scopes": "live", "users": "simulated", "program_roles": "live"})
                self.assertEqual(w.simulated_reasons(s), {"scopes": None, "users": "table_switch", "program_roles": None})

    def test_an_unreadable_source_is_never_live(self) -> None:
        s = settings(AIRTABLE_SYNC_SOURCE="copies")
        self.assertEqual(w.write_modes(s), {"scopes": "simulated", "users": "simulated", "program_roles": "simulated"})
        self.assertFalse(any(w.is_live(s, switch) for switch in ms.ENTITY_SWITCHES.values()))
        self.assertEqual(w.simulated_reason(s, w.SWITCH_SCOPES), "environment_switch")

    def test_additions_follow_the_switch(self) -> None:
        entry = {"simulated": True}
        off = additions.Additions(run_id=1, settings=settings(AIRTABLE_MIDDLEWARE_WRITES="off"), since=None, dry_run=True)
        for switch in ("scopes", "users", "program_roles"):
            self.assertFalse(off.live(switch))
            self.assertFalse(off.reopened(entry, switch))  # nothing is reopened
        on = additions.Additions(run_id=1, settings=settings(), since=None, dry_run=True)
        for switch in ("scopes", "users", "program_roles"):
            self.assertTrue(on.live(switch))
            self.assertTrue(on.reopened(entry, switch))

    def test_old_status_payloads_still_validate(self) -> None:
        fields = SyncStatusData.model_fields
        self.assertFalse(fields["middleware_writes"].is_required())
        self.assertFalse(fields["writeback_simulated_reason"].is_required())
        self.assertEqual(fields["middleware_writes"].default, "off")


class StatusTests(guard.GuardFixture):
    def test_status_names_the_switch_and_the_reasons(self) -> None:
        data = self.status()
        self.assertEqual(data["middleware_writes"], "off")
        self.assertEqual(data["writeback"], {"scopes": "simulated", "users": "simulated", "program_roles": "simulated"})
        self.assertEqual(
            data["writeback_simulated_reason"],
            {"scopes": "table_switch", "users": "table_switch", "program_roles": "table_switch"},
        )

        self.middleware()
        self.settings.AIRTABLE_SYNC_WRITE_USERS = True
        data = self.status()
        self.assertEqual(data["middleware_writes"], "off")
        self.assertEqual(data["writeback"]["users"], "simulated")
        self.assertEqual(
            data["writeback_simulated_reason"],
            {"scopes": "environment_switch", "users": "environment_switch", "program_roles": "environment_switch"},
        )

        self.settings.AIRTABLE_MIDDLEWARE_WRITES = " ON "
        data = self.status()
        self.assertEqual(data["middleware_writes"], "on")
        self.assertEqual(data["writeback"], {"scopes": "simulated", "users": "live", "program_roles": "simulated"})
        self.assertEqual(
            data["writeback_simulated_reason"], {"scopes": "table_switch", "users": None, "program_roles": "table_switch"}
        )


# ---------------------------------------------------------
# Config
# ---------------------------------------------------------


class ConfigTests(SinkCase):
    def test_config(self) -> None:
        config = ms.build_sink_config(settings(AIRTABLE_MIDDLEWARE_URL=URL + "/", AIRTABLE_SYNC_WRITE_USERS=False))
        self.assertEqual(config.url, URL)
        self.assertEqual(config.api_key, KEY)
        self.assertTrue(config.writes_on)
        self.assertEqual(dict(config.live), {"clusters": True, "programs": True, "users": False, "program_roles": True})
        self.assertNotIn(KEY, repr(config))

    def test_environment_switch_off_means_nothing_is_live(self) -> None:
        for value in (None, "", "off", "true", "1", "yes"):
            config = ms.build_sink_config(settings(AIRTABLE_MIDDLEWARE_WRITES=value))
            self.assertFalse(config.writes_on, value)
            self.assertFalse(any(config.is_live(e) for e in ms.ENTITIES), value)
        self.assertTrue(ms.build_sink_config(settings(AIRTABLE_MIDDLEWARE_WRITES=" ON ")).is_live("clusters"))

    def test_missing_url_or_key(self) -> None:
        error = self.fails(
            "writeback_not_configured",
            ms.build_sink_config,
            settings(AIRTABLE_MIDDLEWARE_URL=" ", AIRTABLE_MIDDLEWARE_API_KEY=None),
        )
        self.assertIn("AIRTABLE_MIDDLEWARE_URL, AIRTABLE_MIDDLEWARE_API_KEY", error.message)
        self.assertTrue(ms.is_general_middleware_failure(error))
        error = self.fails("writeback_not_configured", ms.build_sink_config, settings(AIRTABLE_MIDDLEWARE_API_KEY=""))
        self.assertEqual(error.details["missing"], ["AIRTABLE_MIDDLEWARE_API_KEY"])

    def test_a_bad_url_is_not_configured_and_never_shown(self) -> None:
        for raw in ("http://mw.example.test", "https://user:s3cret@mw.example.test", "https://mw.example.test?token=s3cret"):
            error = self.fails("writeback_not_configured", ms.build_sink_config, settings(AIRTABLE_MIDDLEWARE_URL=raw))
            self.assertIn("AIRTABLE_MIDDLEWARE_URL", error.message)
            self.assertNotIn("s3cret", error.message + repr(error.details))

    def test_a_hand_built_config_with_a_bad_url_is_refused(self) -> None:
        bad = ("http://mw.example.test", "https://user:s3cret@mw.example.test", "https://mw.example.test?token=s3cret",
               "ftp://mw.example.test", "mw.example.test", "", None)
        for raw in bad:
            error = self.fails("writeback_not_configured", ms.SinkConfig, url=raw, api_key=KEY, writes_on=True)
            self.assertIn("AIRTABLE_MIDDLEWARE_URL", error.message)
            self.assertNotIn("s3cret", error.message + repr(error.details))
            self.assertTrue(ms.is_general_middleware_failure(error))
        self.assertEqual(ms.SinkConfig(url=URL + "/", api_key=KEY).url, URL)

    def test_a_hand_built_config_with_a_bad_key_is_refused(self) -> None:
        bad = ("", " ", "abc def", "abc\ndef", "abc\r\nX-Evil: 1", "abc\tdef", "abc\x00def", "abc\x7fdef", "clé-secrète",
               " " + KEY, KEY + "\n", None, 12345, b"bytes-key")
        for raw in bad:
            error = self.fails("writeback_not_configured", ms.SinkConfig, url=URL, api_key=raw, writes_on=True)
            self.assertIn("AIRTABLE_MIDDLEWARE_API_KEY", error.message)
            self.assertIn("printable ASCII", error.message)
            if isinstance(raw, str) and raw.strip():
                self.assertNotIn(raw, error.message + repr(error.details))
                self.assertNotIn(raw.strip(), error.message + repr(error.details))
        ms.SinkConfig(url=URL, api_key="!~" + KEY)  # the whole printable range

    def test_a_key_with_a_line_break_is_refused_before_any_log(self) -> None:
        for raw in ("abc\ndef-0123456789", "abc\r\nX-Evil: 1", "abc def-0123456789"):
            with self.assertNoLogs(LOGGER, level="DEBUG"):
                error = self.fails("writeback_not_configured", ms.build_sink_config, settings(AIRTABLE_MIDDLEWARE_API_KEY=raw))
            self.assertEqual(error.details["missing"], ["AIRTABLE_MIDDLEWARE_API_KEY"])
            self.assertNotIn(raw, error.message + repr(error.details))
            self.assertNotIn("X-Evil", error.message + repr(error.details))

    def test_a_hand_built_config_keeps_only_true_switches(self) -> None:
        config = ms.SinkConfig(url=URL, api_key=KEY, writes_on="on", live={"clusters": True})
        self.assertFalse(config.writes_on)
        self.assertFalse(config.is_live("clusters"))
        config = ms.SinkConfig(url=URL, api_key=KEY, writes_on=True, live={"clusters": "yes", "users": True})
        self.assertEqual((config.is_live("clusters"), config.is_live("users")), (False, True))

    def test_writes_are_on_only_with_the_middleware_source(self) -> None:
        self.assertTrue(ms.build_sink_config(settings()).writes_on)
        for source in (None, "", "airtable", "Airtable", "copies", "middleware2"):
            config = ms.build_sink_config(settings(AIRTABLE_SYNC_SOURCE=source))
            self.assertFalse(config.writes_on, source)
            self.assertFalse(any(config.is_live(e) for e in ms.ENTITIES), source)

    def test_the_real_settings_default_is_off(self) -> None:
        from app.config import Settings

        info = Settings.model_fields["AIRTABLE_MIDDLEWARE_WRITES"]
        self.assertFalse(info.is_required())
        self.assertIsNone(info.default)
        self.assertFalse(w.middleware_writes_on(SimpleNamespace(AIRTABLE_MIDDLEWARE_WRITES=info.default)))

    def test_unknown_profile(self) -> None:
        with self.assertRaises(ValueError):
            ms.MiddlewareSink(ms.build_sink_config(settings()), profile="bulk")

    def test_profiles(self) -> None:
        run, click = ms.PROFILES["run"], ms.PROFILES["click"]
        self.assertEqual(
            (run.timeout, run.rate_limit_retries, run.rate_limit_wait, run.backoff, run.retry_connection_errors),
            ((10, 120), 3, 30, (5, 15, 45), True),
        )
        self.assertEqual(
            (click.timeout, click.rate_limit_retries, click.rate_limit_wait, click.backoff, click.retry_connection_errors),
            ((5, 20), 0, 0, (2,), False),
        )

    def test_labels_are_the_sinks_own(self) -> None:
        self.assertEqual(
            dict(ms._LABELS), {"clusters": "Clusters", "programs": "Programs", "users": "Users", "program_roles": "Program Roles"}
        )

    def test_paths_and_constants(self) -> None:
        self.assertEqual(set(ms.ENTITIES), set(airtable_reader.MIDDLEWARE_PATHS))
        self.assertNotIn("name", ms.ENTITIES["users"].create)
        self.assertEqual(dict(ms.ENTITIES["users"].update), {})
        self.assertEqual(dict(ms.ENTITIES["program_roles"].update), {"designation": "select"})
        self.assertEqual([e for e, s in ms.ENTITIES.items() if s.deletable], ["program_roles"])
        self.assertIs(ms.PROGRAM_CREATE_ENABLED, True)  # C-3, MW40 (was False)
        for entity, spec in ms.ENTITIES.items():  # every writable field is a documented one
            for name in {*spec.create, *spec.update}:
                self.assertIn(name, airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS[entity])


# ---------------------------------------------------------
# Requests
# ---------------------------------------------------------


class RequestTests(SinkCase):
    def assert_headers(self, index: int = -1) -> None:
        request = self.request(index)
        self.assertEqual(request.headers["X-API-Key"], KEY)
        self.assertEqual(request.headers["Accept"], "application/json")
        self.assertEqual(self.adapter.sent[index][1]["timeout"], (10, 120))

    def test_read_table(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(200, recs(CLUSTER))]})
        rows = sink.read_table("clusters", ["name", "origin", "name"])
        self.assertEqual(rows, [{"id": CL1, "fields": {"name": "Health", "origin": "Hub"}}])  # not Record ID: not asked
        self.assertEqual(self.methods(), ["GET"])
        self.assertEqual(urlparse(self.request().url).path, "/clusters")
        self.assertEqual(self.query(), [("fields", "name"), ("fields", "origin")])
        self.assertIsNone(self.request().body)
        self.assert_headers()

    def test_read_table_refuses_unknown_fields_and_an_empty_list(self) -> None:
        sink = self.sink()
        for fields in (["Budget"], [], "name"):
            with self.assertRaises(ValueError):
                sink.read_table("users", fields)
        with self.assertRaises(ValueError):
            sink.read_table("budgets", ["name"])
        self.assertEqual(self.adapter.sent, [])

    def test_read_returns_only_the_fields_asked_for(self) -> None:
        """A middleware that ignores `?fields=` must not hand personal data on."""
        person = rec(EM1, **{"record_id": EM1, "work_email": "jane@example.org", "Home Address": "1 Main St", "DOB": "1990-01-01"})
        sink = self.sink({"GET /users": [Reply(200, recs(person))]})
        self.assertEqual(sink.read_table("users", ["work_email"]), [{"id": EM1, "fields": {"work_email": "jane@example.org"}}])
        self.assertEqual(sink.find("users", ["work_email"], lambda r: True)[0]["fields"], {"work_email": "jane@example.org"})
        self.assertEqual(sink.read_records("users", [EM1], ["work_email"])[EM1]["fields"], {"work_email": "jane@example.org"})

        role = rec(RO1, **{**ROLE["fields"], "record_id": RO1, "program": "Rural Clinics"})
        sink = self.sink({"GET /program-roles": [Reply(200, recs(role))]}, AIRTABLE_MIDDLEWARE_WRITES="off")
        result = sink.delete("program_roles", RO1, expected=ROLE_SEEN)
        self.assertEqual(dict(result.before), {**ROLE["fields"], "record_id": RO1})  # no "program"

    def test_read_records_without_ids_makes_no_request(self) -> None:
        sink = self.sink()
        self.assertEqual(sink.read_records("clusters", [], ["name"]), {})
        self.assertEqual(sink.read_records("clusters", iter(()), ["name"]), {})
        self.assertEqual(self.adapter.sent, [])
        with self.assertRaises(ValueError):
            sink.read_records("clusters", [], ["Budget"])
        with self.assertRaises(ValueError):
            sink.read_records("budgets", [], ["name"])

    def test_no_cache(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(200, recs(CLUSTER))]})
        sink.read_table("clusters", ["name"])
        sink.read_table("clusters", ["name"])
        self.assertEqual(self.methods(), ["GET", "GET"])

    def test_find_one_none_several(self) -> None:
        table = recs(rec(CL1, name="Health"), rec(CL2, name="health "), rec(NEW, name="Space"))
        sink = self.sink({"GET /clusters": [Reply(200, table)]})

        def named(name):
            return lambda r: (r["fields"].get("name") or "").strip().lower() == name

        self.assertEqual([r["id"] for r in sink.find("clusters", ["name"], named("space"))], [NEW])
        self.assertEqual(sink.find("clusters", ["name"], named("ocean")), [])
        self.assertEqual([r["id"] for r in sink.find("clusters", ["name"], named("health"))], [CL1, CL2])
        self.assertEqual(self.query(), [("fields", "name")])

    def test_read_records_is_one_get_for_several_ids(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(200, recs(rec(CL1, name="Health"), rec(CL2, name="Space")))]})
        found = sink.read_records("clusters", [CL1, NEW, CL2, CL1], ["name"])
        self.assertEqual(found, {CL1: {"id": CL1, "fields": {"name": "Health"}}, NEW: None, CL2: {"id": CL2, "fields": {"name": "Space"}}})
        self.assertEqual(self.methods(), ["GET"])
        self.fails("invalid_value", sink.read_records, "clusters", ["nope"], ["name"])
        self.assertEqual(self.methods(), ["GET"])

    def test_create_cluster(self) -> None:
        sink = self.sink({"POST /clusters": [Reply(201, recs(rec(NEW, name="Health", origin="Hub")))]})
        result = sink.create("clusters", {"name": " Health ", "origin": "Hub"})
        self.assertEqual(self.methods(), ["POST"])
        self.assertEqual(urlparse(self.request().url).path, "/clusters")
        self.assertEqual(self.query(), [])
        self.assertEqual(self.body(), {"records": [{"fields": {"name": "Health", "origin": "Hub"}}]})
        self.assertEqual(self.request().headers["Content-Type"], "application/json")
        self.assert_headers()
        self.assertEqual(
            (result.operation, result.target, result.row_id, result.before, dict(result.sent), result.status),
            ("create", "clusters", NEW, None, {"name": "Health", "origin": "Hub"}, "written"),
        )

    def test_create_program_role_sends_single_ids_as_arrays(self) -> None:
        made = rec(RO1, **{**ROLE["fields"], "designation": "Program Lead"})
        sink = self.sink({"POST /program-roles": [Reply(201, recs(made))]})
        values = {"employee_record_id": EM1, "original_program_record_id": [PR1], "designation": " Program Lead "}
        result = sink.create("program_roles", values)
        self.assertEqual(
            self.body(),
            {"records": [{"fields": {"employee_record_id": [EM1], "original_program_record_id": [PR1], "designation": "Program Lead"}}]},
        )
        self.assertEqual(result.row_id, RO1)

    def test_create_user_never_sends_name(self) -> None:
        sink = self.sink({"POST /users": [Reply(201, recs(rec(NEW)))]})
        values = {"first_name": "Jane", "last_name": "Doe", "work_email": "jane@example.org", "alias_email": None}
        sink.create("users", values)
        self.assertEqual(
            self.body(),
            {"records": [{"fields": {"first_name": "Jane", "last_name": "Doe", "work_email": "jane@example.org", "alias_email": ""}}]},
        )
        self.assertNotIn("name", self.body()["records"][0]["fields"])
        self.fails("field_not_writable", sink.create, "users", {**values, "name": "Jane Doe"})
        self.assertEqual(self.methods(), ["POST"])

    def test_update(self) -> None:
        after = rec(CL1, **{"record_id": CL1, "name": "Health & Wellbeing", "origin": "Hub"})
        sink = self.sink({"GET /clusters": [Reply(200, recs(CLUSTER, rec(CL2, name="Space")))], "PATCH /clusters": [Reply(200, recs(after))]})
        result = sink.update("clusters", CL1, {"name": "Health & Wellbeing"}, expected={"name": "Health"})
        self.assertEqual(self.methods(), ["GET", "PATCH"])
        self.assertEqual(self.query(0), [("fields", "name"), ("fields", "record_id")])  # only what the check needs
        self.assertEqual(urlparse(self.request().url).path, "/clusters")
        self.assertEqual(self.query(), [])
        self.assertEqual(self.body(), {"records": [{"id": CL1, "fields": {"name": "Health & Wellbeing"}}]})
        self.assert_headers()
        self.assertEqual(
            (result.operation, result.target, result.row_id, dict(result.sent), result.status),
            ("update", "clusters", CL1, {"name": "Health & Wellbeing"}, "written"),
        )
        self.assertEqual(dict(result.before), {"record_id": CL1, "name": "Health"})  # what the check read

    def test_update_program_clusters_replaces_the_whole_list(self) -> None:
        program = rec(PR1, **{"record_id": PR1, "name": "Rural Clinics", "cluster_record_id": [CL1]})
        sink = self.sink({"GET /programs": [Reply(200, recs(program))], "PATCH /programs": [Reply(200, recs(program))]})
        sink.update("programs", PR1, {"cluster_record_id": [CL1, CL2, CL1]}, expected={"cluster_record_id": CL1})
        self.assertEqual(self.body(), {"records": [{"id": PR1, "fields": {"cluster_record_id": [CL1, CL2]}}]})
        sink.update("programs", PR1, {"cluster_record_id": []}, expected={"cluster_record_id": [CL1]})
        self.assertEqual(self.body(), {"records": [{"id": PR1, "fields": {"cluster_record_id": []}}]})

    def test_update_designation(self) -> None:
        sink = self.sink({"GET /program-roles": [Reply(200, recs(ROLE))], "PATCH /program-roles": [Reply(200, recs(ROLE))]})
        sink.update("program_roles", RO1, {"designation": "Program Lead"}, expected={"designation": "Member"})
        self.assertEqual(self.query(0), [("fields", "designation"), ("fields", "record_id")])
        self.assertEqual(self.body(), {"records": [{"id": RO1, "fields": {"designation": "Program Lead"}}]})
        for name in ("employee_record_id", "original_program_record_id"):  # PATCH takes Designation only
            self.fails("field_not_writable", sink.update, "program_roles", RO1, {name: EM1}, expected={"designation": "Member"})
        self.assertEqual(self.methods(), ["GET", "PATCH"])

    def test_delete(self) -> None:
        sink = self.sink({"GET /program-roles": [Reply(200, recs(ROLE))], "DELETE /program-roles": [Reply(200, deleted(RO1))]})
        result = sink.delete("program_roles", RO1, expected=ROLE_SEEN)
        self.assertEqual(self.methods(), ["GET", "DELETE"])
        self.assertEqual(
            self.query(0),
            [("fields", "designation"), ("fields", "employee_record_id"), ("fields", "original_program_record_id"), ("fields", "record_id")],
        )
        self.assertEqual(urlparse(self.request().url).path, "/program-roles")
        self.assertEqual(self.query(), [("ids", RO1)])
        self.assertIsNone(self.request().body)
        self.assert_headers()
        self.assertEqual((result.operation, result.target, result.row_id, dict(result.sent), result.status), ("delete", "program_roles", RO1, {}, "written"))
        self.assertEqual(dict(result.before), ROLE["fields"])

    def test_body_keys_are_only_records_id_fields(self) -> None:
        sink = self.sink({
            "GET /clusters": [Reply(200, recs(CLUSTER))],
            "PATCH /clusters": [Reply(200, recs(CLUSTER))],
            "POST /clusters": [Reply(201, recs(rec(NEW)))],
        })
        sink.create("clusters", {"name": "Health"})
        self.assertEqual(set(self.body()), {"records"})
        self.assertEqual(set(self.body()["records"][0]), {"fields"})
        sink.update("clusters", CL1, {"name": "New"}, expected=CLUSTER_SEEN)
        self.assertEqual(set(self.body()), {"records"})
        self.assertEqual(set(self.body()["records"][0]), {"id", "fields"})
        for request, _ in self.adapter.sent:
            self.assertNotIn(b"typecast", request.body or b"")

    def test_batches(self) -> None:
        ids = [f"recBATCH{n:09d}" for n in range(10)]
        sink = self.sink({"POST /clusters": [Reply(201, recs(*(rec(i) for i in ids)))]})
        self.assertEqual(sink._post_records("clusters", [{"name": f"C{n}"} for n in range(10)]), ids)
        self.assertEqual(len(self.body()["records"]), 10)
        for rows in ([], [{"name": "x"}] * 11):
            with self.assertRaises(ValueError):
                sink._post_records("clusters", rows)
        self.assertEqual(self.methods(), ["POST"])

    def test_create_many(self) -> None:
        ids = [f"recBATCH{n:09d}" for n in range(3)]
        answer = recs(*(rec(i, name=f"C{n}", origin="Hub") for n, i in enumerate(ids)))
        sink = self.sink({"POST /clusters": [Reply(201, answer)]})
        results = sink.create_many("clusters", [{"name": f" C{n} ", "origin": "Hub"} for n in range(3)])
        self.assertEqual(self.methods(), ["POST"])  # ONE request
        self.assertEqual(self.body(), {"records": [{"fields": {"name": f"C{n}", "origin": "Hub"}} for n in range(3)]})
        self.assertEqual([(r.operation, r.target, r.row_id, r.status) for r in results], [("create", "clusters", i, "written") for i in ids])
        self.assertEqual([dict(r.sent) for r in results], [{"name": f"C{n}", "origin": "Hub"} for n in range(3)])

    @mock.patch.object(ms, "PROGRAM_CREATE_ENABLED", False)  # C-3: the off refusal, pinned with the constant off
    def test_create_many_validates_every_row_before_any_call(self) -> None:
        sink = self.everything_live({"POST /clusters": [Reply(201, recs(rec(NEW)))]})
        good = {"name": "Health"}
        self.fails("invalid_value", sink.create_many, "clusters", [good, {"name": " "}])
        self.fails("field_not_writable", sink.create_many, "clusters", [good, {"name": "x", "Budget": "1"}])
        self.fails("field_not_writable", sink.create_many, "users", [{"first_name": "J", "last_name": "D", "work_email": "j@example.org", "name": "J D"}])
        self.fails("program_create_off", sink.create_many, "programs", [{"name": "x"}])
        for rows in ([], [good] * 11, good, "Health", None, [good, "Health"]):
            with self.assertRaises(ValueError, msg=repr(rows)):
                sink.create_many("clusters", rows)
        with self.assertRaises(ValueError):
            sink.create_many("budgets", [good])
        self.assertEqual(self.adapter.sent, [])

    def test_create_many_simulates_when_not_live(self) -> None:
        for overrides in ({"AIRTABLE_MIDDLEWARE_WRITES": "off"}, {"AIRTABLE_SYNC_WRITE_SCOPES": False}, {"AIRTABLE_SYNC_SOURCE": "airtable"}):
            sink = self.sink(**overrides)
            results = sink.create_many("clusters", [{"name": "A"}, {"name": "B"}])
            self.assertEqual([(r.status, r.row_id, dict(r.sent)) for r in results], [("simulated", None, {"name": "A"}), ("simulated", None, {"name": "B"})])
            self.fails("invalid_value", sink.create_many, "clusters", [{"name": "A"}, {"name": ""}])  # still validated
            self.assertEqual(self.adapter.sent, [], overrides)

    def test_post_records_checks_its_rows_itself(self) -> None:
        """It takes shaped rows from whoever calls it: nothing unshaped leaves."""
        sink = self.everything_live({"POST /clusters": [Reply(201, recs(rec(NEW)))], "POST /users": [Reply(201, recs(rec(NEW)))],
                                     "POST /program-roles": [Reply(201, recs(rec(NEW)))]})
        bad = [
            ("users", [{"first_name": "J", "last_name": "D", "work_email": "j@example.org", "name": "J D"}]),
            ("clusters", [{"name": "x", "Budget": "1"}]),
            ("clusters", [{"name": 5}]),
            ("clusters", [{"name": "x", "origin": ""}]),  # an empty select leaves as null, never ""
            ("clusters", [{}]),
            ("clusters", ["name"]),
            ("clusters", ({"name": "x"},)),
            ("program_roles", [{"employee_record_id": EM1, "original_program_record_id": [PR1], "designation": "Member"}]),
            ("program_roles", [{"employee_record_id": ["N/A"], "original_program_record_id": [PR1], "designation": "Member"}]),
            ("program_roles", [{"employee_record_id": [EM1 + "\n"], "original_program_record_id": [PR1], "designation": "Member"}]),
        ]
        for entity, rows in bad:
            with self.assertRaises(ValueError, msg=repr(rows)):
                sink._post_records(entity, rows)
        self.assertEqual(self.adapter.sent, [])

    def test_post_records_and_create_many_respect_the_table_switch(self) -> None:
        sink = self.sink({"POST /clusters": [Reply(201, recs(rec(NEW)))]}, AIRTABLE_SYNC_WRITE_SCOPES=False)
        self.assertTrue(sink.config.writes_on)
        error = self.fails("middleware_writes_off", sink._post_records, "clusters", [{"name": "x"}])
        self.assertEqual(error.message, "Writing to the Airtable Clusters table through the middleware is switched off on this server.")
        self.assertTrue(ms.is_general_middleware_failure(error))
        self.assertEqual([r.status for r in sink.create_many("clusters", [{"name": "x"}])], ["simulated"])
        self.assertEqual(sink.create("clusters", {"name": "x"}).status, "simulated")
        self.assertEqual(self.adapter.sent, [])

    def test_created_ids_must_line_up_with_the_rows_sent(self) -> None:
        a, b = "recBATCH000000000", "recBATCH000000001"
        rows = [{"name": "A", "origin": "Hub"}, {"name": "B", "origin": "Hub"}]
        clear = [
            recs(rec(a, name="A"), rec(b, name="B")),
            recs(rec(a, name=" A "), rec(b)),  # compared as the stale check compares; an absent field is fine
            recs({"id": a}, {"id": b}),
            recs(rec(a, record_id=a), rec(b, record_id=b)),  # only keys the Hub knows, none of them sent
            recs(rec(a, name="A", Budget=1), rec(b, name="B", Budget=2)),  # an unknown field beside a compared one
        ]
        for answer in clear:
            sink = self.sink({"POST /clusters": [Reply(201, answer)]})
            self.assertEqual([r.row_id for r in sink.create_many("clusters", rows)], [a, b])
        unclear = [
            recs(rec(a, name="B"), rec(b, name="A")),  # the answer is in another order
            recs(rec(a, name="A"), rec(b, name="Other")),
            recs(rec(a, name="A", origin="Airtable"), rec(b, name="B")),
            # Fields repeated under names the Hub does not know: nothing could be compared.
            recs(rec(a, Name="B"), rec(b, Name="A")),
            recs(rec(a, Name="A"), rec(b, Name="B")),
            recs(rec(a, name="A")),
            recs(rec(a, name="A"), rec(b, name="B"), rec(NEW)),
            recs(rec(a, name="A"), rec(a, name="B")),  # one id for two rows
            recs(rec(a, name="A"), rec(b + "\n", name="B")),
        ]
        for answer in unclear:
            sink = self.sink({"POST /clusters": [Reply(201, answer)]})
            with self.assertLogs(LOGGER, level="WARNING"):
                error = self.fails("outcome_unknown", sink.create_many, "clusters", rows)
            self.assertEqual(error.details["cause"], "body")
            self.assertFalse(ms.stops_job(error))
            self.assertEqual(self.methods(), ["POST"])

        role = {"employee_record_id": [EM1], "original_program_record_id": [PR1], "designation": "Member"}
        sink = self.sink({"POST /program-roles": [Reply(201, recs(rec(RO1, **{**role, "employee_record_id": [CL2]})))]})
        with self.assertLogs(LOGGER, level="WARNING"):
            self.fails("outcome_unknown", sink.create, "program_roles", role)
        # One row, answered by Airtable names: its record ids can't be compared.
        named = {"Employee Record ID": [CL2], "Original Program Record ID": [PR1], "Designation": "Member"}
        sink = self.sink({"POST /program-roles": [Reply(201, recs(rec(RO1, **named)))]})
        with self.assertLogs(LOGGER, level="WARNING"):
            self.fails("outcome_unknown", sink.create, "program_roles", role)

    def test_a_created_id_with_a_trailing_newline_is_outcome_unknown(self) -> None:
        for bad in (NEW + "\n", "\n" + NEW, NEW + " ", NEW + "x"):
            sink = self.sink({"POST /clusters": [Reply(201, recs(rec(bad)))]})
            with self.assertLogs(LOGGER, level="WARNING"):
                self.fails("outcome_unknown", sink.create, "clusters", {"name": "New"})


# ---------------------------------------------------------
# Value shapes (MW17)
# ---------------------------------------------------------


class ShapeTests(SinkCase):
    def test_record_ids_are_always_an_array(self) -> None:
        self.assertEqual(ms.shape_cell("record_ids", CL1), [CL1])
        self.assertEqual(ms.shape_cell("record_ids", f" {CL1} "), [CL1])
        self.assertEqual(ms.shape_cell("record_ids", [CL1, CL2, CL1]), [CL1, CL2])
        self.assertEqual(ms.shape_cell("record_ids", (CL2, CL1)), [CL2, CL1])
        for empty in (None, "", "  ", [], ()):
            self.assertEqual(ms.shape_cell("record_ids", empty), [])

    def test_bad_record_ids(self) -> None:
        for bad in ("N/A", "Null", "rec123", [CL1, "none"], [None], [""], 7, {"id": CL1}, f"{CL1},{CL2}"):
            with self.assertRaises(AirtableSyncError, msg=repr(bad)) as ctx:
                ms.shape_cell("record_ids", bad, "cluster_record_id")
            self.assertEqual(ctx.exception.code, "invalid_value")

    def test_text_and_select(self) -> None:
        self.assertEqual(ms.shape_cell("text", "  Health "), "Health")
        self.assertEqual(ms.shape_cell("select", " Hub "), "Hub")
        for empty in (None, "", "   "):
            self.assertEqual(ms.shape_cell("text", empty), "")
            self.assertIsNone(ms.shape_cell("select", empty))
        self.assertEqual(ms.shape_cell("text", "None"), "None")  # a real value is the caller's business
        for kind in ("text", "select"):
            for bad in (5, True, ["Hub"], {"name": "Hub"}):
                with self.assertRaises(AirtableSyncError) as ctx:
                    ms.shape_cell(kind, bad, "name")
                self.assertEqual(ctx.exception.code, "invalid_value")

    def test_designation_cell_sends_the_option_name(self) -> None:
        self.assertEqual(ms.designation_cell(" Program Lead "), "Program Lead")
        self.assertIsNone(ms.designation_cell(""))
        with mock.patch.object(ms, "designation_cell", return_value="selCHOICEID") as cell:
            sink = self.sink({"GET /program-roles": [Reply(200, recs(ROLE))], "PATCH /program-roles": [Reply(200, recs(ROLE))]})
            sink.update("program_roles", RO1, {"designation": "Program Lead"}, expected={"designation": "Member"})
        cell.assert_called_once_with("Program Lead")
        self.assertEqual(self.body()["records"][0]["fields"], {"designation": "selCHOICEID"})

    def test_an_empty_value_never_leaves_as_a_word(self) -> None:
        """Every writable field of every entity, both operations."""
        expected = {"record_ids": [], "text": "", "select": None}
        checked = 0
        for entity, spec in ms.ENTITIES.items():
            for operation, allowed in (("create", spec.create), ("update", spec.update)):
                for name, kind in allowed.items():
                    for empty in (None, "", "   ", [], ()):
                        if kind != "record_ids" and not (empty is None or isinstance(empty, str)):
                            continue
                        cells = ms.MiddlewareSink._cells(entity, allowed, {name: empty})
                        cell = cells[name]
                        self.assertEqual(cell, expected[kind], (entity, operation, name, empty))
                        self.assertFalse(isinstance(cell, str) and cell != "", (entity, name))
                        self.assertIn(json.dumps(cell), ('""', "null", "[]"))
                        checked += 1
        self.assertGreater(checked, 40)

    def test_emptied_cells_on_the_wire(self) -> None:
        program = rec(PR1, **{"record_id": PR1, "name": "Rural Clinics", "cluster_record_id": [CL1], "origin": "Hub"})
        sink = self.sink({"GET /programs": [Reply(200, recs(program))], "PATCH /programs": [Reply(200, recs(program))]})
        seen = {"name": "Rural Clinics", "cluster_record_id": [CL1], "origin": "Hub"}
        sink.update("programs", PR1, {"name": None, "cluster_record_id": None}, expected=seen)
        self.assertEqual(json.loads(self.request().body)["records"][0]["fields"], {"name": "", "cluster_record_id": []})
        # An emptied select leaves as null (a PATCH's one select is Program Roles' Designation).
        sink = self.sink({"GET /program-roles": [Reply(200, recs(ROLE))], "PATCH /program-roles": [Reply(200, recs(ROLE))]})
        sink.update("program_roles", RO1, {"designation": ""}, expected={"designation": "Member"})
        self.assertEqual(json.loads(self.request().body)["records"][0]["fields"], {"designation": None})
        self.assertIn(b'"designation": null', self.request().body)

    def test_create_requirements(self) -> None:
        sink = self.sink()
        role = {"employee_record_id": EM1, "original_program_record_id": PR1, "designation": "Member"}
        user = {"first_name": "Jane", "last_name": "Doe", "work_email": "jane@example.org"}
        bad = [
            ("clusters", {"name": "  "}),
            ("clusters", {"origin": "Hub"}),
            ("program_roles", {**role, "employee_record_id": []}),
            ("program_roles", {**role, "employee_record_id": [EM1, CL1]}),
            ("program_roles", {**role, "original_program_record_id": None}),
            ("program_roles", {**role, "designation": " "}),
            ("program_roles", {k: v for k, v in role.items() if k != "designation"}),
            ("program_roles", {**role, "employee_record_id": "not-an-id"}),
            ("users", {**user, "work_email": ""}),
            ("users", {**user, "first_name": None}),
            ("users", {k: v for k, v in user.items() if k != "last_name"}),
        ]
        for entity, values in bad:
            self.fails("invalid_value", sink.create, entity, values)
        with mock.patch.object(ms, "PROGRAM_CREATE_ENABLED", True):
            self.fails("invalid_value", sink.create, "programs", {"name": "", "cluster_record_id": [CL1]})
        self.assertEqual(self.adapter.sent, [])

    def test_fields_outside_the_list(self) -> None:
        sink = self.sink()
        error = self.fails("field_not_writable", sink.create, "clusters", {"name": "Health", "Budget": "1"})
        self.assertEqual(error.details["fields"], ["Budget"])
        self.assertEqual(error.message, "The middleware does not let the Hub write 'Budget' in the Airtable Clusters table.")
        self.fails("field_not_writable", sink.update, "clusters", CL1, {"record_id": CL2}, expected={"name": "x"})
        self.fails("field_not_writable", sink.create, "program_roles", {"program": "x"})
        self.assertEqual(self.adapter.sent, [])


# ---------------------------------------------------------
# Operations the Hub never sends
# ---------------------------------------------------------


class RefusedOperationTests(SinkCase):
    def test_delete_only_program_roles(self) -> None:
        sink = self.sink()
        for entity in ("clusters", "programs", "users"):
            error = self.fails("delete_not_allowed", sink.delete, entity, CL1, expected={"name": "Health"})
            self.assertFalse(ms.is_general_middleware_failure(error))
            self.fails("delete_not_allowed", sink.delete, entity, CL1, expected={})  # before anything else
        self.assertEqual(self.adapter.sent, [])  # not even the read

    def test_users_have_no_update(self) -> None:
        sink = self.sink()
        error = self.fails("operation_not_allowed", sink.update, "users", EM1, {"first_name": "J"}, expected={"first_name": "Jane"})
        self.assertEqual(error.message, "The middleware does not allow this change on the Airtable Users table.")
        self.assertEqual(self.adapter.sent, [])

    # (Rewritten for C-3: creating programs is on in the source now, MW40;
    # this pins the refusal while the constant is switched off.)
    @mock.patch.object(ms, "PROGRAM_CREATE_ENABLED", False)
    def test_program_create_is_off(self) -> None:
        sink = self.sink()
        values = {"name": "Rural Clinics", "cluster_record_id": CL1, "origin": "Hub"}
        error = self.fails("program_create_off", sink.create, "programs", values)
        self.assertEqual(error.message, "Creating programs in Airtable is switched off on this server.")
        self.assertFalse(ms.is_general_middleware_failure(error))
        self.fails("program_create_off", sink.create, "programs", {})  # before the values are looked at
        self.fails("program_create_off", sink._post_records, "programs", [{"name": "x"}])
        self.assertEqual(self.adapter.sent, [])

    def test_program_create_works_once_switched_on(self) -> None:
        sink = self.sink({"POST /programs": [Reply(201, recs(rec(NEW)))]})
        with mock.patch.object(ms, "PROGRAM_CREATE_ENABLED", True):
            result = sink.create("programs", {"name": "Rural Clinics", "cluster_record_id": CL1, "origin": "Hub"})
        self.assertEqual(self.body(), {"records": [{"fields": {"name": "Rural Clinics", "cluster_record_id": [CL1], "origin": "Hub"}}]})
        self.assertEqual((result.row_id, result.status), (NEW, "written"))

    def test_unknown_entity_and_bad_ids(self) -> None:
        sink = self.sink()
        for call in (
            lambda: sink.create("budgets", {"name": "x"}),
            lambda: sink.update("budgets", CL1, {"name": "x"}, expected={"name": "y"}),
            lambda: sink.delete("budgets", CL1, expected={"name": "y"}),
            lambda: sink.update("clusters", CL1, {}, expected={"name": "y"}),
        ):
            with self.assertRaises(ValueError):
                call()
        self.fails("invalid_value", sink.update, "clusters", "rec123", {"name": "x"}, expected={"name": "y"})
        self.fails("invalid_value", sink.delete, "program_roles", "../users", expected={"designation": "y"})
        self.fails("invalid_value", sink.delete, "program_roles", "rec1234567890abcd\nx", expected=ROLE_SEEN)
        self.assertEqual(self.adapter.sent, [])


# ---------------------------------------------------------
# `_send` trusts no caller
# ---------------------------------------------------------


class SendBackstopTests(SinkCase):
    """Everything live, and the request still does not leave."""

    ROW = {"records": [{"fields": {"name": "x"}}]}
    PATCH_ROW = {"records": [{"id": CL1, "fields": {"name": "x"}}]}

    def all_wired(self) -> ms.MiddlewareSink:
        ok = [Reply(200, recs())]
        script = {f"{method} {path}": ok for method in ("GET", "POST", "PATCH", "DELETE") for path in airtable_reader.MIDDLEWARE_PATHS.values()}
        return self.everything_live(script)

    @mock.patch.object(ms, "PROGRAM_CREATE_ENABLED", False)  # C-3: the off refusal, pinned with the constant off
    def test_operations_outside_the_matrix(self) -> None:
        sink = self.all_wired()
        for entity in ("clusters", "programs", "users"):
            error = self.fails("delete_not_allowed", sink._send, "DELETE", entity, params=[("ids", CL1)])
            self.assertFalse(ms.is_general_middleware_failure(error))
            self.fails("delete_not_allowed", sink._send, "DELETE", entity)
        self.fails("operation_not_allowed", sink._send, "PATCH", "users")
        self.fails("operation_not_allowed", sink._send, "PATCH", "users", body={"records": [{"id": EM1, "fields": {"first_name": "J"}}]})
        self.fails("program_create_off", sink._send, "POST", "programs", body=self.ROW)
        for method in ("GET", "POST", "PATCH", "DELETE"):
            with self.assertRaises(ValueError):
                sink._send(method, "budgets")
        for method in ("PUT", "HEAD", "get", "", None):
            with self.assertRaises(ValueError):
                sink._send(method, "clusters")
        self.assertEqual(self.adapter.sent, [])

    def test_body_shapes(self) -> None:
        sink = self.all_wired()
        eleven = {"records": [{"fields": {"name": f"C{n}"}} for n in range(11)]}
        bad_posts = [
            None,
            {},
            {"records": []},
            eleven,
            {"records": [{"fields": {"name": "x"}}], "typecast": True},
            {"records": [{"fields": {"name": "x"}}], "performUpsert": {"fieldsToMergeOn": ["name"]}},
            {"records": [{"fields": {"name": "x"}, "id": CL1}]},
            {"records": [{"fields": {"name": "x"}, "typecast": True}]},
            {"records": [{"fields": {}}]},
            {"records": [{"fields": {"name": "x", "record_id": CL1}}]},
            {"records": [{"fields": {"Budget": "1"}}]},
            {"records": [{"fields": {"name": ["x"]}}]},
            {"records": ["name"]},
            {"records": {"fields": {"name": "x"}}},
            [{"fields": {"name": "x"}}],
        ]
        for body in bad_posts:
            with self.assertRaises(ValueError, msg=repr(body)):
                sink._send("POST", "clusters", body=body)
        with self.assertRaises(ValueError):  # users take First Name and Last Name, never Name
            sink._send("POST", "users", body={"records": [{"fields": {"name": "Jane Doe"}}]})
        bad_patches = [
            None,
            self.ROW,  # no id
            {"records": [{"id": CL1, "fields": {"name": "x"}}], "typecast": True},
            {"records": [{"id": "rec123", "fields": {"name": "x"}}]},
            {"records": [{"id": CL1 + "\n", "fields": {"name": "x"}}]},
            {"records": [{"id": "../users", "fields": {"name": "x"}}]},
            {"records": [{"id": CL1, "fields": {"record_id": CL2}}]},
            {"records": [{"id": CL1, "fields": {}}]},
            {"records": [{"id": CL1, "fields": {"name": "x"}, "createdTime": "now"}]},
        ]
        for body in bad_patches:
            with self.assertRaises(ValueError, msg=repr(body)):
                sink._send("PATCH", "clusters", body=body)
        with self.assertRaises(ValueError):  # PATCH takes Designation only
            sink._send("PATCH", "program_roles", body={"records": [{"id": RO1, "fields": {"employee_record_id": [EM1]}}]})
        self.assertEqual(self.adapter.sent, [])

    def test_query_shapes(self) -> None:
        sink = self.all_wired()
        calls = [
            ("GET", "clusters", {}),  # no fields = every field
            ("GET", "clusters", {"params": []}),
            ("GET", "clusters", {"params": [("fields", "name"), ("view", "All")]}),
            ("GET", "clusters", {"params": [("filterByFormula", "1")]}),
            ("GET", "users", {"params": [("fields", "Budget")]}),
            ("GET", "clusters", {"params": [("fields", "name")], "body": {"records": []}}),
            ("GET", "clusters", {"params": {"fields": "name"}}),
            ("DELETE", "program_roles", {}),
            ("DELETE", "program_roles", {"params": []}),
            ("DELETE", "program_roles", {"params": [("ids", "rec123")]}),
            ("DELETE", "program_roles", {"params": [("ids", RO1 + "\n")]}),
            ("DELETE", "program_roles", {"params": [("ids", RO1), ("fields", "designation")]}),
            ("DELETE", "program_roles", {"params": [("records[]", RO1)]}),
            ("DELETE", "program_roles", {"params": [("ids", RO1)] * 11}),
            ("DELETE", "program_roles", {"params": [("ids", RO1)], "body": {"records": [{"id": RO1}]}}),
            ("POST", "clusters", {"body": self.ROW, "params": [("typecast", "true")]}),
            ("PATCH", "clusters", {"body": self.PATCH_ROW, "params": [("ids", CL1)]}),
        ]
        for method, entity, kwargs in calls:
            with self.assertRaises(ValueError, msg=repr((method, entity, kwargs))):
                sink._send(method, entity, **kwargs)
        self.assertEqual(self.adapter.sent, [])

    def test_the_documented_shapes_do_leave(self) -> None:
        sink = self.all_wired()
        sink._send("GET", "clusters", params=[("fields", "name")])
        sink._send("POST", "clusters", body=self.ROW)
        sink._send("PATCH", "clusters", body=self.PATCH_ROW)
        sink._send("DELETE", "program_roles", params=[("ids", RO1)])
        self.assertEqual(self.methods(), ["GET", "POST", "PATCH", "DELETE"])

    def test_every_write_needs_its_own_table_live(self) -> None:
        requests_for = {
            "clusters": [("POST", {"body": self.ROW}), ("PATCH", {"body": self.PATCH_ROW})],
            "users": [("POST", {"body": {"records": [{"fields": {"work_email": "j@example.org"}}]}})],
            "program_roles": [
                ("POST", {"body": {"records": [{"fields": {"designation": "Member"}}]}}),
                ("PATCH", {"body": {"records": [{"id": RO1, "fields": {"designation": "Member"}}]}}),
                ("DELETE", {"params": [("ids", RO1)]}),
            ],
        }
        switches = {"clusters": "AIRTABLE_SYNC_WRITE_SCOPES", "users": "AIRTABLE_SYNC_WRITE_USERS", "program_roles": "AIRTABLE_SYNC_WRITE_PROGRAM_ROLES"}
        for entity, calls in requests_for.items():
            sink = self.sink(**{switches[entity]: False})
            self.assertTrue(sink.config.writes_on)
            for method, kwargs in calls:
                error = self.fails("middleware_writes_off", sink._send, method, entity, **kwargs)
                self.assertIn(f"the Airtable {ms._LABELS[entity]} table", error.message)
            self.assertEqual(self.adapter.sent, [])
        # A config forged with the environment's switch on but no table: the same.
        config = ms.SinkConfig(url=URL, api_key=KEY, writes_on=True)
        self.adapter = Wire({})
        sink = ms.MiddlewareSink(config, session=session_with(self.adapter))
        self.fails("middleware_writes_off", sink._send, "POST", "clusters", body=self.ROW)
        self.assertEqual(self.adapter.sent, [])

    def test_a_direct_source_only_simulates(self) -> None:
        script = {"GET /clusters": [Reply(200, recs(CLUSTER))], "GET /program-roles": [Reply(200, recs(ROLE))]}
        for source in (None, "airtable", "copies"):
            sink = self.sink(script, AIRTABLE_SYNC_SOURCE=source)
            results = [
                sink.create("clusters", {"name": "Space"}),
                sink.update("clusters", CL1, {"name": "Wellbeing"}, expected={"name": "Health"}),
                sink.delete("program_roles", RO1, expected=ROLE_SEEN),
            ]
            self.assertEqual([r.status for r in results], ["simulated"] * 3, source)
            self.fails("middleware_writes_off", sink._send, "POST", "clusters", body=self.ROW)
            self.fails("middleware_writes_off", sink._post_records, "clusters", [{"name": "x"}])
            self.assertEqual(self.writes(), [], source)


# ---------------------------------------------------------
# The write switch
# ---------------------------------------------------------


class SwitchSinkTests(SinkCase):
    SCRIPT = {
        "GET /clusters": [Reply(200, recs(CLUSTER))],
        "GET /program-roles": [Reply(200, recs(ROLE))],
    }

    def run_all(self, sink) -> list:
        return [
            sink.create("clusters", {"name": "Space", "origin": "Hub"}),
            sink.create("users", {"first_name": "Jane", "last_name": "Doe", "work_email": "jane@example.org"}),
            sink.create("program_roles", {"employee_record_id": EM1, "original_program_record_id": PR1, "designation": "Member"}),
            sink.update("clusters", CL1, {"name": "Wellbeing"}, expected={"name": "Health"}),
            sink.update("program_roles", RO1, {"designation": "Program Lead"}, expected={"designation": "Member"}),
            sink.delete("program_roles", RO1, expected=ROLE_SEEN),
        ]

    def test_environment_switch_off_never_writes(self) -> None:
        for value in (None, "", "  ", "off", "true", "1", "yes", "On!", True):
            for tables in (True, False):
                sink = self.sink(
                    self.SCRIPT,
                    AIRTABLE_MIDDLEWARE_WRITES=value,
                    AIRTABLE_SYNC_WRITE_SCOPES=tables,
                    AIRTABLE_SYNC_WRITE_USERS=tables,
                    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES=tables,
                )
                results = self.run_all(sink)
                self.assertEqual([r.status for r in results], ["simulated"] * 6, (value, tables))
                self.assertEqual(self.writes(), [], (value, tables))
                self.assertEqual(self.methods(), ["GET", "GET", "GET"])  # the read before write is still made
                self.assertEqual([r.row_id for r in results], [None, None, None, CL1, RO1, RO1])
                self.assertEqual(dict(results[3].sent), {"name": "Wellbeing"})
                self.assertEqual(dict(results[3].before), {"record_id": CL1, "name": "Health"})

    def test_on_in_any_case_writes(self) -> None:
        for value in ("on", "ON", " ON "):
            sink = self.sink({**self.SCRIPT, "PATCH /clusters": [Reply(200, recs(CLUSTER))]}, AIRTABLE_MIDDLEWARE_WRITES=value)
            result = sink.update("clusters", CL1, {"name": "Wellbeing"}, expected={"name": "Health"})
            self.assertEqual((result.status, self.writes()), ("written", ["PATCH"]), value)

    def test_table_switch_off_simulates_that_table_only(self) -> None:
        script = {**self.SCRIPT, "PATCH /clusters": [Reply(200, recs(CLUSTER))], "POST /clusters": [Reply(201, recs(rec(NEW)))],
                  "POST /users": [Reply(201, recs(rec(NEW)))]}
        sink = self.sink(script, AIRTABLE_SYNC_WRITE_PROGRAM_ROLES=False)
        results = self.run_all(sink)
        self.assertEqual([r.status for r in results], ["written", "written", "simulated", "written", "simulated", "simulated"])
        self.assertEqual(self.methods(), ["POST", "POST", "GET", "PATCH", "GET", "GET"])

    def test_a_simulated_write_still_runs_the_stale_check(self) -> None:
        sink = self.sink(self.SCRIPT, AIRTABLE_MIDDLEWARE_WRITES="off")
        self.fails("airtable_changed", sink.update, "clusters", CL1, {"name": "x"}, expected={"name": "Other"})
        self.fails("airtable_record_not_found", sink.delete, "program_roles", NEW, expected=ROLE_SEEN)
        self.fails("invalid_value", sink.create, "clusters", {"name": ""})

    def test_the_send_method_refuses_by_itself(self) -> None:
        sink = self.sink(self.SCRIPT, AIRTABLE_MIDDLEWARE_WRITES="off")
        for method in ("POST", "PATCH", "DELETE"):
            error = self.fails("middleware_writes_off", sink._send, method, "clusters", body={"records": []})
            self.assertEqual(error.message, "Writing to Airtable through the middleware is switched off on this server.")
        self.fails("middleware_writes_off", sink._post_records, "clusters", [{"name": "x"}])
        self.assertEqual(self.adapter.sent, [])
        with self.assertRaises(ValueError):
            self.sink()._send("PUT", "clusters")
        self.assertEqual(self.adapter.sent, [])

    def test_send_is_the_only_caller_of_the_session(self) -> None:
        import inspect

        source = inspect.getsource(ms)
        self.assertEqual(source.count("self._session.request("), 1)
        self.assertEqual(source.count("self._session."), 1)
        self.assertIn("self._session.request(", inspect.getsource(ms.MiddlewareSink._send))


# ---------------------------------------------------------
# Read before write
# ---------------------------------------------------------


class ReadBeforeWriteTests(SinkCase):
    def roles(self, *records, **more) -> ms.MiddlewareSink:
        return self.sink({
            "GET /program-roles": [Reply(200, recs(*records))],
            "PATCH /program-roles": [Reply(200, recs(ROLE))],
            "DELETE /program-roles": [Reply(200, deleted(RO1))],
            **more,
        })

    def test_unchanged_is_written(self) -> None:
        sink = self.roles(ROLE)
        self.assertTrue(sink.update("program_roles", RO1, {"designation": "Lead"}, expected=ROLE_SEEN).written)
        self.assertTrue(sink.delete("program_roles", RO1, expected=ROLE_SEEN).written)
        self.assertEqual(self.methods(), ["GET", "PATCH", "GET", "DELETE"])  # a fresh read each time

    def test_changed_writes_nothing(self) -> None:
        sink = self.roles(rec(RO1, **{**ROLE["fields"], "designation": "Program Lead"}))
        error = self.fails("airtable_changed", sink.update, "program_roles", RO1, {"designation": "Lead"}, expected=ROLE_SEEN)
        self.assertEqual(error.message, "Airtable changed since the last run. Run the sync, then try again.")
        self.assertEqual(error.details["fields"], ["designation"])
        self.assertFalse(ms.is_general_middleware_failure(error))
        self.fails("airtable_changed", sink.delete, "program_roles", RO1, expected=ROLE_SEEN)
        self.assertEqual(self.writes(), [])

    def test_a_changed_link_writes_nothing(self) -> None:
        sink = self.roles(rec(RO1, **{**ROLE["fields"], "original_program_record_id": [CL2]}))
        error = self.fails("airtable_changed", sink.delete, "program_roles", RO1, expected=ROLE_SEEN)
        self.assertEqual(error.details["fields"], ["original_program_record_id"])
        self.assertEqual(self.writes(), [])

    def test_gone_writes_nothing(self) -> None:
        sink = self.roles(rec(NEW, **ROLE["fields"]))
        error = self.fails("airtable_record_not_found", sink.delete, "program_roles", RO1, expected=ROLE_SEEN)
        self.assertEqual(error.message, "This row is no longer in the Airtable Program Roles table. Run the sync, then try again.")
        self.assertFalse(ms.is_general_middleware_failure(error))
        self.fails("airtable_record_not_found", sink.update, "program_roles", RO1, {"designation": "x"}, expected=ROLE_SEEN)
        self.assertEqual(self.writes(), [])

    def test_record_id_mismatch_writes_nothing(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(200, recs(rec(CL1, **{"record_id": CL2, "name": "Health"})))]})
        error = self.fails("record_id_mismatch", sink.update, "clusters", CL1, {"name": "x"}, expected={"name": "Health"})
        self.assertEqual(error.message, "This row's Record ID does not match its Airtable id. Nothing was written.")
        self.assertFalse(ms.is_general_middleware_failure(error))
        self.assertEqual(self.writes(), [])

    def test_a_missing_record_id_field_is_fine(self) -> None:
        # Airtable leaves an empty field out: ONE row without it is fine, as
        # long as the read answers Record ID for some row of the table.
        bare = rec(RO1, **{k: v for k, v in ROLE["fields"].items() if k != "record_id"})
        other = rec(CL2, **{**ROLE["fields"], "record_id": CL2, "employee_record_id": [CL1]})
        sink = self.roles(bare, other)
        self.assertTrue(sink.update("program_roles", RO1, {"designation": "Lead"}, expected={"designation": "Member"}).written)

    def test_a_record_id_that_no_row_answers_writes_nothing(self) -> None:
        # The key is not served, or is answered under another name: the
        # safety rule could not check any row, so nothing is written.
        role = {k: v for k, v in ROLE["fields"].items() if k != "record_id"}
        for answered in (role, {**role, "Record ID": CL2}, {**role, "record_id": ""}, {**role, "record_id": []}):
            with self.subTest(answered=sorted(answered)):
                sink = self.roles(rec(RO1, **answered))
                error = self.fails(
                    "middleware_failed", sink.update, "program_roles", RO1, {"designation": "Lead"}, expected={"designation": "Member"}
                )
                self.assertEqual(
                    error.message, "The middleware did not answer the Record ID of any row in the Airtable Program Roles table."
                )
                self.assertEqual(error.details["fields"], ["record_id"])
                self.assertTrue(ms.is_general_middleware_failure(error))
                self.fails("middleware_failed", sink.delete, "program_roles", RO1, expected=ROLE_SEEN)
                self.assertEqual(self.writes(), [])
        # A created row that can't be checked is not linked (and nothing raises).
        sink = self.sink({"GET /clusters": [Reply(200, recs(rec(NEW, **{"Record ID": CL2})))]})
        created = w.WriteResult("create", "clusters", NEW, None, {}, w.WRITTEN)
        with self.assertLogs(w.logger, level="WARNING"):
            self.assertIsNone(w.AirtableWriter(sink).linkable_row_id(created))
        # An empty table, and a read that does not ask for Record ID, are not failures.
        sink = self.sink({"GET /clusters": [Reply(200, recs()), Reply(200, recs(rec(CL1, name="Health")))]})
        self.assertEqual(sink.read_table("clusters", ["name", "record_id"]), [])
        self.assertEqual(sink.read_table("clusters", ["name"]), [{"id": CL1, "fields": {"name": "Health"}}])

    def test_record_id_is_asked_for_even_when_the_key_list_loses_it(self) -> None:
        # What switched the rule off at the merge: the key was not in the
        # list, so it was quietly not asked for. Now the read raises.
        documented = airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS
        sink = self.sink({"GET /clusters": [Reply(200, recs(CLUSTER))], "PATCH /clusters": [Reply(200, recs(CLUSTER))]})
        with mock.patch.dict(documented, {"clusters": documented["clusters"] - {ms.RECORD_ID_FIELD}}):
            with self.assertRaises(ValueError):
                sink.update("clusters", CL1, {"name": "New"}, expected={"name": "Health"})
            with self.assertRaises(ValueError):
                w.AirtableWriter(sink).locate("clusters", CL1, ["name"])
            with self.assertRaises(ValueError):
                w.AirtableWriter(sink).find_named("clusters", "Health")
        self.assertEqual(self.adapter.sent, [])

    def test_an_update_never_sends_origin(self) -> None:
        # Origin is set once, by the create: no PATCH carries it.
        program = rec(PR1, **{"record_id": PR1, "name": "Rural Clinics", "origin": "Airtable"})
        sink = self.everything_live({"GET /clusters": [Reply(200, recs(CLUSTER))], "GET /programs": [Reply(200, recs(program))]})
        for entity, rid in (("clusters", CL1), ("programs", PR1)):
            self.assertIn(ms.ORIGIN_FIELD, ms.ENTITIES[entity].create)
            self.assertNotIn(ms.ORIGIN_FIELD, ms.ENTITIES[entity].update)
            error = self.fails("field_not_writable", sink.update, entity, rid, {"origin": "Hub"}, expected={"origin": "Airtable"})
            self.assertEqual(error.details["fields"], ["origin"])
            body = {"records": [{"id": rid, "fields": {"origin": "Hub"}}]}
            with self.assertRaises(ValueError):  # the backstop of `_send` too
                sink._send("PATCH", entity, body=body)
        self.assertEqual(self.adapter.sent, [])

    def test_expected_is_required(self) -> None:
        sink = self.roles(ROLE)
        for expected in ({}, None, [("designation", "Member")]):
            with self.assertRaises(ValueError):
                sink.update("program_roles", RO1, {"designation": "Lead"}, expected=expected)
            with self.assertRaises(ValueError):
                sink.delete("program_roles", RO1, expected=expected)
        with self.assertRaises(TypeError):
            sink.delete("program_roles", RO1)
        with self.assertRaises(TypeError):
            sink.update("program_roles", RO1, {"designation": "Lead"})
        with self.assertRaises(ValueError):  # not a field the middleware returns
            sink.delete("program_roles", RO1, expected={**ROLE_SEEN, "Budget": 1})
        self.assertEqual(self.adapter.sent, [])

    def test_an_update_must_check_every_field_it_writes(self) -> None:
        program = rec(PR1, **{"record_id": PR1, "name": "Rural Clinics", "cluster_record_id": [CL1], "origin": "Hub"})
        sink = self.everything_live({"GET /programs": [Reply(200, recs(program))], "PATCH /programs": [Reply(200, recs(program))],
                                     "GET /program-roles": [Reply(200, recs(ROLE))], "PATCH /program-roles": [Reply(200, recs(ROLE))]})
        seen = {"name": "Rural Clinics", "cluster_record_id": [CL1], "origin": "Hub", "record_id": PR1}
        unchecked = [
            ("programs", PR1, {"name": "x"}, {"origin": "Hub"}),
            ("programs", PR1, {"name": "x", "cluster_record_id": [CL2]}, {"name": "Rural Clinics"}),
            ("programs", PR1, {"cluster_record_id": [CL2]}, {"name": "Rural Clinics", "origin": "Hub"}),
            ("programs", PR1, {"name": "x"}, {"record_id": PR1}),  # Record ID alone never suffices
            ("program_roles", RO1, {"designation": "Lead"}, {"record_id": RO1}),
            ("program_roles", RO1, {"designation": "Lead"}, {"employee_record_id": EM1, "original_program_record_id": PR1}),
        ]
        for entity, rid, values, expected in unchecked:
            with self.assertRaises(ValueError, msg=repr((values, expected))):
                sink.update(entity, rid, values, expected=expected)
        self.assertEqual(self.adapter.sent, [])  # not even the read
        self.assertTrue(sink.update("programs", PR1, {"name": "x"}, expected=seen).written)  # more than is written is fine
        self.assertEqual(self.methods(), ["GET", "PATCH"])

    def test_a_delete_must_check_the_whole_row(self) -> None:
        role = rec(RO1, **{**ROLE["fields"], "record_id": RO1})
        sink = self.everything_live({"GET /program-roles": [Reply(200, recs(role))], "DELETE /program-roles": [Reply(200, deleted(RO1))]})
        partial = [
            {"record_id": RO1},  # Record ID alone never suffices
            {"designation": "Member"},
            {"employee_record_id": EM1, "original_program_record_id": PR1},
            {"employee_record_id": EM1, "designation": "Member"},
            {"original_program_record_id": PR1, "designation": "Member", "record_id": RO1},
            {"program": "Rural Clinics", "record_id": RO1},
        ]
        for expected in partial:
            with self.assertRaises(ValueError, msg=repr(expected)):
                sink.delete("program_roles", RO1, expected=expected)
        self.assertEqual(self.adapter.sent, [])  # not even the read
        self.assertTrue(sink.delete("program_roles", RO1, expected={**ROLE_SEEN, "record_id": RO1}).written)
        self.assertEqual(ms.ENTITIES["program_roles"].delete_expected, ("employee_record_id", "original_program_record_id", "designation"))

    def test_record_id_mismatch_on_the_delete_path(self) -> None:
        sink = self.roles(rec(RO1, **{**ROLE["fields"], "record_id": CL2}))
        error = self.fails("record_id_mismatch", sink.delete, "program_roles", RO1, expected=ROLE_SEEN)
        self.assertEqual(error.message, "This row's Record ID does not match its Airtable id. Nothing was written.")
        self.assertEqual(error.details["row_id"], RO1)
        self.assertFalse(ms.stops_job(error))
        self.assertEqual(self.methods(), ["GET"])

    def test_values_are_compared_by_kind(self) -> None:
        def row(**changes) -> dict:
            return rec(RO1, **{k: v for k, v in {**ROLE["fields"], **changes}.items() if v is not ...})

        same = [
            ({"employee_record_id": EM1}, {"employee_record_id": [EM1]}),
            ({"employee_record_id": [EM1]}, {"employee_record_id": EM1}),
            ({"employee_record_id": f" {EM1} "}, {"employee_record_id": [EM1]}),
            ({"employee_record_id": [EM1, PR1]}, {"employee_record_id": [PR1, EM1]}),
            ({"employee_record_id": f"{EM1}, {PR1}"}, {"employee_record_id": [PR1, EM1]}),
            ({"designation": " Member "}, {"designation": "Member"}),
        ]
        for seen, live in same:
            sink = self.roles(row(**live))
            self.assertTrue(sink.delete("program_roles", RO1, expected={**ROLE_SEEN, **seen}).written, (seen, live))
        for empty in (None, "", "  ", []):
            sink = self.roles(rec(RO1, record_id=RO1))  # every other cell is empty: Airtable leaves them out
            all_empty = {"employee_record_id": empty, "original_program_record_id": empty, "designation": empty if empty != [] else None}
            self.assertTrue(sink.delete("program_roles", RO1, expected=all_empty).written)
            for live in ([], "", None):
                sink = self.roles(row(**{"employee_record_id": live}))
                self.assertTrue(sink.delete("program_roles", RO1, expected={**ROLE_SEEN, "employee_record_id": empty}).written)
        different = [
            ({"employee_record_id": EM1}, {"employee_record_id": [EM1, PR1]}),
            ({"employee_record_id": []}, {"employee_record_id": [EM1]}),
            ({"designation": "Member"}, {"designation": ...}),  # the cell was emptied
            ({"designation": "member"}, {"designation": "Member"}),
            ({"program": "A"}, {"program": "B"}),  # not a field the Hub writes: compared as text
        ]
        for seen, live in different:
            sink = self.roles(row(**live))
            error = self.fails("airtable_changed", sink.delete, "program_roles", RO1, expected={**ROLE_SEEN, **seen})
            self.assertEqual(error.details["fields"], list(seen))
            self.assertEqual(self.writes(), [])


# ---------------------------------------------------------
# Errors
# ---------------------------------------------------------


class CallCase(SinkCase):
    """One failing (or answering) call per method, on clusters and Program Roles."""

    def cluster_sink(self, method: str, *replies, profile: str = "run") -> ms.MiddlewareSink:
        return self.sink({"GET /clusters": [Reply(200, recs(CLUSTER))], f"{method} /clusters": list(replies)}, profile=profile)

    def role_sink(self, method: str, *replies, profile: str = "run") -> ms.MiddlewareSink:
        return self.sink({"GET /program-roles": [Reply(200, recs(ROLE))], f"{method} /program-roles": list(replies)}, profile=profile)

    def patch(self, sink):
        return lambda: sink.update("clusters", CL1, {"name": "New"}, expected=CLUSTER_SEEN)

    def delete(self, sink):
        return lambda: sink.delete("program_roles", RO1, expected=ROLE_SEEN)

    def post(self, sink):
        return lambda: sink.create("clusters", {"name": "New", "origin": "Hub"})

    def get(self, sink):
        return lambda: sink.read_table("clusters", ["name", "origin"])


class ErrorTests(CallCase):
    def test_401_is_general(self) -> None:
        for method, call in (("GET", self.get), ("POST", self.post), ("PATCH", self.patch)):
            sink = self.sink({"GET /clusters": [Reply(200, recs(CLUSTER))], f"{method} /clusters": [Reply(401, {"detail": "bad key"})]})
            error = self.fails("middleware_key_refused", call(sink))
            self.assertEqual(error.message, "The middleware refused the Hub's API key.")
            self.assertTrue(ms.is_general_middleware_failure(error))
            self.assertEqual(self.sleeps, [])

    def test_403_fields_not_allowed_on_a_write(self) -> None:
        for method, call in (("POST", self.post), ("PATCH", self.patch)):
            error = self.fails("field_not_writable", call(self.cluster_sink(method, Reply(403, FIELDS_403))))
            # "Budget" is the middleware's word, not a field the Hub sent.
            self.assertEqual(error.details["fields"], ["name"])
            self.assertEqual(error.message, "The middleware does not let the Hub write 'Name' in the Airtable Clusters table.")
            self.assertFalse(ms.is_general_middleware_failure(error))
            self.assertEqual(self.writes(), [method])

    def test_403_fields_not_allowed_on_a_read_is_general(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(403, FIELDS_403)]})
        error = self.fails("middleware_failed", self.get(sink))
        self.assertEqual(error.message, "The middleware does not let the Hub read 'Name' in the Airtable Clusters table.")
        self.assertEqual(error.details["fields"], ["name"])
        self.assertTrue(ms.is_general_middleware_failure(error))
        error = self.fails("middleware_failed", self.patch(sink))  # the read before a write too
        self.assertEqual(self.writes(), [])

    def test_403_records_on_patch_and_delete(self) -> None:
        program = rec(PR1, **{"record_id": PR1, "name": "Rural Clinics"})
        sink = self.sink({"GET /programs": [Reply(200, recs(program))], "PATCH /programs": [Reply(403, RECORDS_403)]})
        error = self.fails("record_outside_view", sink.update, "programs", PR1, {"name": "x"}, expected={"name": "Rural Clinics"})
        self.assertEqual(error.message, "This program is not in the Airtable view the Hub syncs, so the Hub can't change it.")
        self.assertFalse(ms.is_general_middleware_failure(error))
        self.assertFalse(ms.stops_job(error))

    def test_403_records_is_the_view_rule_only_for_programs_with_ids(self) -> None:
        program = rec(PR1, **{"record_id": PR1, "name": "Rural Clinics"})
        for records in ([], None, "all", {}):  # names no record
            reply = Reply(403, {"detail": {"error": "RECORDS_NOT_IN_VIEW", "records": records}})
            sink = self.sink({"GET /programs": [Reply(200, recs(program))], "PATCH /programs": [reply]})
            error = self.fails("middleware_refused", sink.update, "programs", PR1, {"name": "x"}, expected={"name": "Rural Clinics"})
            self.assertEqual(error.message, "The middleware refused this change on the Airtable Programs table.")
        # Only programs are read through a view.
        self.fails("middleware_refused", self.patch(self.cluster_sink("PATCH", Reply(403, RECORDS_403))))
        self.fails("middleware_refused", self.delete(self.role_sink("DELETE", Reply(403, RECORDS_403))))
        sink = self.role_sink("PATCH", Reply(403, RECORDS_403))
        self.fails("middleware_refused", sink.update, "program_roles", RO1, {"designation": "Lead"}, expected=ROLE_SEEN)
        with mock.patch.object(ms, "PROGRAM_CREATE_ENABLED", True):
            sink = self.sink({"POST /programs": [Reply(403, RECORDS_403)]})
            self.fails("middleware_refused", sink.create, "programs", {"name": "Rural Clinics"})

    def test_an_unrecognised_403_on_a_read_is_general(self) -> None:
        for reply in (Reply(403, {"detail": "Forbidden"}), Reply(403, {"detail": {"error": "SOMETHING_NEW"}}),
                      Reply(403, raw=b"<html>forbidden</html>"), Reply(403, RECORDS_403)):
            sink = self.sink({"GET /clusters": [reply]})
            error = self.fails("middleware_failed", self.get(sink))
            self.assertEqual(error.message, "The middleware answered HTTP 403 while reading the Airtable Clusters table.")
            self.assertEqual(error.details["status"], 403)
            self.assertTrue(ms.is_general_middleware_failure(error))
            self.assertTrue(ms.stops_job(error))
            error = self.fails("middleware_failed", self.patch(sink))  # the read before a write too
            self.assertEqual(self.writes(), [])
        sink = self.sink({"GET /programs": [Reply(403, RECORDS_403)]})
        error = self.fails("middleware_failed", sink.read_table, "programs", ["name"])
        self.assertEqual(error.message, "The middleware answered HTTP 403 while reading the Airtable Programs table.")

    def test_any_other_403_is_never_general(self) -> None:
        bodies = [
            Reply(403, {"detail": "Forbidden"}),
            Reply(403, {"detail": {"error": "SOMETHING_NEW"}}),
            Reply(403, raw=b"<html>forbidden</html>"),
            Reply(403, {"detail": {"error": "FIELDS_NOT_ALLOWED_V2", "fields": ["origin"]}}),
        ]
        for reply in bodies:
            for method, call in (("PATCH", self.patch), ("POST", self.post)):
                error = self.fails("middleware_refused", call(self.cluster_sink(method, reply)))
                self.assertEqual(error.message, "The middleware refused this change on the Airtable Clusters table.")
                self.assertFalse(ms.is_general_middleware_failure(error))
            error = self.fails("middleware_refused", self.delete(self.role_sink("DELETE", reply)))
            self.assertFalse(ms.is_general_middleware_failure(error))
        # `detail.records` on a POST is not the view rule (nothing was named by id).
        self.fails("middleware_refused", self.post(self.cluster_sink("POST", Reply(403, RECORDS_403))))
        self.assertNotIn("middleware_refused", ms.GENERAL_FAILURE_CODES)

    def test_404_after_the_read_is_not_found(self) -> None:
        error = self.fails("airtable_record_not_found", self.patch(self.cluster_sink("PATCH", Reply(404, {"detail": "Not Found"}))))
        self.assertEqual(error.message, "This row is no longer in the Airtable Clusters table. Run the sync, then try again.")
        self.assertFalse(ms.is_general_middleware_failure(error))
        self.assertEqual(self.methods(), ["GET", "PATCH"])
        self.fails("airtable_record_not_found", self.delete(self.role_sink("DELETE", Reply(404, {"detail": "Not Found"}))))
        self.assertEqual(self.methods(), ["GET", "DELETE"])

    def test_a_program_that_is_gone_is_gone_from_the_view(self) -> None:
        text = "This program is no longer in the Airtable view the Hub syncs. Run the sync, then try again."
        program = rec(PR1, **{"record_id": PR1, "name": "Rural Clinics"})
        sink = self.sink({"GET /programs": [Reply(200, recs(program))], "PATCH /programs": [Reply(404, {"detail": "Not Found"})]})
        error = self.fails("airtable_record_not_found", sink.update, "programs", PR1, {"name": "x"}, expected={"name": "Rural Clinics"})
        self.assertEqual(error.message, text)
        sink = self.sink({"GET /programs": [Reply(200, recs())]})  # the read before the write does not find it
        error = self.fails("airtable_record_not_found", sink.update, "programs", PR1, {"name": "x"}, expected={"name": "Rural Clinics"})
        self.assertEqual(error.message, text)
        self.assertFalse(ms.is_general_middleware_failure(error))
        for entity, label in (("clusters", "Clusters"), ("users", "Users"), ("program_roles", "Program Roles")):
            self.assertEqual(
                ms.MiddlewareSink._not_found(entity).message,
                f"This row is no longer in the Airtable {label} table. Run the sync, then try again.",
            )

    def test_404_on_get_or_post_is_general(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(404, {"detail": "Not Found"})], "POST /clusters": [Reply(404, {"detail": "Not Found"})]})
        error = self.fails("middleware_failed", self.get(sink))
        self.assertEqual(error.message, "The middleware answered HTTP 404 while reading the Airtable Clusters table.")
        self.assertTrue(ms.is_general_middleware_failure(error))
        error = self.fails("middleware_failed", self.post(sink))
        self.assertEqual(error.message, "The middleware answered HTTP 404 while writing the Airtable Clusters table.")
        self.assertTrue(ms.is_general_middleware_failure(error))

    def test_405(self) -> None:
        error = self.fails("operation_not_allowed", self.patch(self.cluster_sink("PATCH", Reply(405, {"detail": "Method Not Allowed"}))))
        self.assertEqual(error.message, "The middleware does not allow this change on the Airtable Clusters table.")
        self.assertFalse(ms.is_general_middleware_failure(error))

    def test_422_message_goes_to_details_truncated_and_scrubbed(self) -> None:
        long = f"Field Origin cannot accept the value: {KEY} " + "x" * 400
        error = self.fails("invalid_value", self.patch(self.cluster_sink("PATCH", Reply(422, {"detail": long}))))
        self.assertEqual(error.message, "Airtable rejected a value for the Clusters table.")
        message = error.details["airtable_message"]
        self.assertEqual(len(message), 200)
        self.assertTrue(message.startswith("Field Origin cannot accept the value: *** x"))
        self.assertNotIn(KEY, message)
        self.assertFalse(ms.is_general_middleware_failure(error))

        # In any case.
        for variant in (KEY.upper(), KEY.lower(), KEY.swapcase()):
            error = self.fails("invalid_value", self.patch(self.cluster_sink("PATCH", Reply(422, {"detail": f"bad value {variant} here"}))))
            self.assertEqual(error.details["airtable_message"], "bad value *** here")
        # A piece of the key (8 characters or more, in any case): the whole text is dropped.
        pieces = (KEY[:8], KEY[-8:], KEY[5:20], KEY[3:11].swapcase(), KEY[:-1], KEY[1:].upper(), "x" * 300 + KEY[10:18])
        for piece in pieces:
            for body in ({"detail": f"bad value {piece} here"}, {"detail": {"message": f"{piece}"}}, {"message": f"got {piece}"}):
                error = self.fails("invalid_value", self.patch(self.cluster_sink("PATCH", Reply(422, body))))
                self.assertNotIn("airtable_message", error.details, piece)
                self.assertNotIn(piece.lower(), repr(error.details).lower())
        error = self.fails("invalid_value", self.patch(self.cluster_sink("PATCH", Reply(422, {"detail": f"short piece {KEY[:7]}"}))))
        self.assertEqual(error.details["airtable_message"], f"short piece {KEY[:7]}")

        for body in ({"detail": {"message": "Bad option"}}, {"message": "Bad option"}, {"detail": {"error": "Bad option"}}):
            error = self.fails("invalid_value", self.post(self.cluster_sink("POST", Reply(422, body))))
            self.assertEqual(error.details["airtable_message"], "Bad option")
        for reply in (Reply(422, {"detail": [{"loc": ["body"], "msg": "bad"}]}), Reply(422, raw=b"nope"), Reply(422, [1])):
            error = self.fails("invalid_value", self.post(self.cluster_sink("POST", reply)))
            self.assertNotIn("airtable_message", error.details)
        self.assertEqual(self.writes(), ["POST"])  # a 422 wrote nothing: not outcome_unknown, not retried

    def test_500_and_other_statuses_fail_at_once(self) -> None:
        for status in (500, 400, 409, 418, 501):
            for call, make, method in ((self.patch, self.cluster_sink, "PATCH"), (self.delete, self.role_sink, "DELETE")):
                error = self.fails("middleware_failed", call(make(method, Reply(status, {}))))
                self.assertIn(f"The middleware answered HTTP {status} while writing the Airtable", error.message)
                self.assertTrue(ms.is_general_middleware_failure(error))
                self.assertEqual(len(self.writes()), 1)
                self.assertEqual(self.sleeps, [])
            sink = self.sink({"GET /clusters": [Reply(status, {})]})
            error = self.fails("middleware_failed", self.get(sink))
            self.assertEqual(error.message, f"The middleware answered HTTP {status} while reading the Airtable Clusters table.")
            self.assertEqual(self.methods(), ["GET"])

    def test_redirects_are_not_followed(self) -> None:
        moved = Reply(302, {}, headers={"Location": "https://evil.example.test/clusters", "Content-Type": "application/json"})
        for method, call in (("GET", self.get), ("PATCH", self.patch), ("POST", self.post)):
            script = {"GET /clusters": [Reply(200, recs(CLUSTER))]}
            script[f"{method} /clusters"] = [moved]
            sink = self.sink(script)
            error = self.fails("middleware_failed", call(sink))
            self.assertIn("HTTP 302", error.message)
            self.assertTrue(ms.is_general_middleware_failure(error))
            self.assertEqual(self.methods().count(method), 1)
            self.assertTrue(all("evil" not in request.url for request, _ in self.adapter.sent))
        for profile in ("run", "click"):
            sink = self.role_sink("DELETE", moved, profile=profile)
            error = self.fails("middleware_failed", self.delete(sink))
            self.assertIn("HTTP 302", error.message)
            self.assertEqual((self.methods(), self.sleeps), (["GET", "DELETE"], []))
            self.assertTrue(all("evil" not in request.url for request, _ in self.adapter.sent))
            self.assertIs(self.adapter.sent[-1][0].headers.get("X-API-Key") == KEY, True)

    def test_malformed_200_bodies(self) -> None:
        for reply in (Reply(200, raw=b"<html>"), Reply(200, {"data": []}), Reply(200, recs({"id": CL1})), Reply(200, [1])):
            sink = self.sink({"GET /clusters": [reply]})
            error = self.fails("middleware_failed", self.get(sink))
            self.assertEqual(error.message, "The middleware's answer while reading the Airtable Clusters table was not what the Hub expects.")
            self.assertTrue(ms.is_general_middleware_failure(error))
            self.fails("middleware_failed", self.patch(sink))
            self.assertEqual(self.writes(), [])

    def test_unreachable(self) -> None:
        for exc in (requests.exceptions.ReadTimeout("slow"), requests.exceptions.TooManyRedirects("x"), requests.exceptions.ChunkedEncodingError("x")):
            for profile in ("run", "click"):
                sink = self.sink({"GET /clusters": [exc]}, profile=profile)
                error = self.fails("airtable_unreachable", self.get(sink))
                self.assertEqual(error.message, "Could not reach the middleware while reading the Airtable Clusters table.")
                self.assertTrue(ms.is_general_middleware_failure(error))
                self.assertEqual((self.methods(), self.sleeps), (["GET"], []))  # a read timeout is never retried

    def test_general_failure_codes(self) -> None:
        self.assertEqual(
            ms.GENERAL_FAILURE_CODES,
            {"airtable_busy", "middleware_key_refused", "middleware_failed", "airtable_unreachable", "writeback_not_configured",
             "middleware_writes_off", "airtable_token_refused"},
        )
        self.assertGreaterEqual(ms.GENERAL_FAILURE_CODES, w.GENERAL_FAILURE_CODES)
        for code in w.GENERAL_FAILURE_CODES:
            self.assertTrue(ms.is_general_middleware_failure(AirtableSyncError(code, "x")), code)
        for code in ("airtable_changed", "airtable_record_not_found", "record_outside_view", "operation_not_allowed",
                     "field_not_writable", "invalid_value", "outcome_unknown", "write_unconfirmed", "middleware_refused",
                     "program_create_off", "record_id_mismatch", "delete_not_allowed"):
            self.assertFalse(ms.is_general_middleware_failure(AirtableSyncError(code, "x")), code)
        self.assertFalse(ms.is_general_middleware_failure(ValueError("x")))
        # The writer's own list is untouched.
        self.assertEqual(w.GENERAL_FAILURE_CODES, {"airtable_token_refused", "airtable_unreachable", "writeback_not_configured"})

    def test_the_sinks_test_cannot_be_mistaken_for_the_writers(self) -> None:
        self.assertFalse(hasattr(ms, "is_general_failure"))
        self.assertNotIn("is_general_failure", ms.__all__)
        self.assertIn("is_general_middleware_failure", ms.__all__)
        busy = AirtableSyncError("airtable_busy", "x")
        self.assertTrue(ms.is_general_middleware_failure(busy))
        self.assertFalse(w.is_general_failure(busy))  # why the two must not be swapped

    def test_stops_job(self) -> None:
        for code in ms.GENERAL_FAILURE_CODES:
            self.assertTrue(ms.stops_job(AirtableSyncError(code, "x")), code)
        for code in ("outcome_unknown", "write_unconfirmed"):
            for cause in ("timeout", "connection", "status"):
                self.assertTrue(ms.stops_job(AirtableSyncError(code, "x", cause=cause)), (code, cause))
            self.assertFalse(ms.stops_job(AirtableSyncError(code, "x", cause="body")), code)
            self.assertFalse(ms.stops_job(AirtableSyncError(code, "x")), code)
        for code in ("airtable_changed", "airtable_record_not_found", "record_outside_view", "operation_not_allowed",
                     "field_not_writable", "invalid_value", "middleware_refused", "program_create_off", "record_id_mismatch",
                     "delete_not_allowed"):
            self.assertFalse(ms.stops_job(AirtableSyncError(code, "x", cause="timeout")), code)
        self.assertFalse(ms.stops_job(ValueError("x")))


# ---------------------------------------------------------
# A change the Hub can't confirm
# ---------------------------------------------------------


class UnconfirmedTests(CallCase):
    TEXT = "The Hub could not confirm that Airtable saved the change. Run the sync before trying again."

    def unconfirmed(self, call, cause: str, row_id: str) -> AirtableSyncError:
        error = self.fails("write_unconfirmed", call)
        self.assertEqual(error.message, self.TEXT)
        self.assertEqual((error.details["cause"], error.details["row_id"]), (cause, row_id))
        self.assertFalse(ms.is_general_middleware_failure(error))
        self.assertEqual(ms.stops_job(error), cause != "body")
        return error

    def test_a_read_timeout_or_a_cut_answer(self) -> None:
        causes = (
            (requests.exceptions.ReadTimeout("slow"), "timeout"),
            (requests.exceptions.Timeout("slow"), "timeout"),
            (requests.exceptions.ChunkedEncodingError("cut"), "connection"),
            (requests.exceptions.ContentDecodingError("cut"), "connection"),
            (requests.exceptions.TooManyRedirects("x"), "connection"),
        )
        for profile in ("run", "click"):
            for exc, cause in causes:
                sink = self.cluster_sink("PATCH", exc, Reply(200, recs(CLUSTER)), profile=profile)
                self.unconfirmed(self.patch(sink), cause, CL1)
                self.assertEqual((self.writes(), self.sleeps), (["PATCH"], []))  # nothing is retried
                sink = self.role_sink("DELETE", exc, Reply(200, deleted(RO1)), profile=profile)
                self.unconfirmed(self.delete(sink), cause, RO1)
                self.assertEqual((self.writes(), self.sleeps), (["DELETE"], []))

    def test_a_2xx_other_than_200(self) -> None:
        for profile in ("run", "click"):
            for status in (201, 202, 204, 206):
                sink = self.cluster_sink("PATCH", Reply(status, recs(CLUSTER)), Reply(200, recs(CLUSTER)), profile=profile)
                error = self.unconfirmed(self.patch(sink), "status", CL1)
                self.assertEqual(error.details["status"], status)
                self.assertEqual((self.writes(), self.sleeps), (["PATCH"], []))
                sink = self.role_sink("DELETE", Reply(status, deleted(RO1)), Reply(200, deleted(RO1)), profile=profile)
                error = self.unconfirmed(self.delete(sink), "status", RO1)
                self.assertEqual(error.details["status"], status)
                self.assertEqual((self.writes(), self.sleeps), (["DELETE"], []))
        sink = self.sink({"GET /clusters": [Reply(204, raw=b"")]})  # a read keeps its handling
        self.fails("middleware_failed", self.get(sink))

    def test_a_200_that_does_not_name_the_record(self) -> None:
        patch_bodies = (Reply(200, raw=b"ok"), Reply(200, recs()), Reply(200, recs(rec(CL2, name="x"))), Reply(200, {"data": []}),
                        Reply(200, [1]), Reply(200, recs("x", 5)), Reply(200, recs(rec(CL1 + "\n"))))
        for reply in patch_bodies:
            sink = self.cluster_sink("PATCH", reply)
            with self.assertLogs(LOGGER, level="WARNING"):
                self.unconfirmed(self.patch(sink), "body", CL1)
            self.assertEqual(self.writes(), ["PATCH"])
        delete_bodies = [
            Reply(200, {"records": [{"id": RO1}]}),
            Reply(200, {"records": [{"id": RO1, "deleted": "true"}]}),
            Reply(200, {"records": [{"id": RO1, "deleted": None}]}),
            Reply(200, {"records": [{"id": RO1, "deleted": 1}]}),
            Reply(200, deleted(CL2)),
            Reply(200, {"records": [{"id": CL2, "deleted": False}]}),  # says nothing about THIS row
            Reply(200, recs()),
            Reply(200, raw=b"ok"),
            Reply(200, {"deleted": True}),
        ]
        for reply in delete_bodies:
            sink = self.role_sink("DELETE", reply)
            with self.assertLogs(LOGGER, level="WARNING"):
                self.unconfirmed(self.delete(sink), "body", RO1)
            self.assertEqual(self.writes(), ["DELETE"])

    def test_a_delete_answered_with_deleted_false_failed(self) -> None:
        sink = self.role_sink("DELETE", Reply(200, {"records": [{"id": RO1, "deleted": False}]}))
        error = self.fails("middleware_failed", self.delete(sink))
        self.assertEqual(error.message, "The middleware answered that the row in the Airtable Program Roles table was not deleted.")
        self.assertTrue(ms.is_general_middleware_failure(error))
        self.assertEqual(self.writes(), ["DELETE"])

    def may_be_applied(self, code: str, *script, write: str = "PATCH", profile: str = "click") -> dict | None:
        """`may_be_applied` of the error a change or delete ends with, which
        must never show in the answer itself."""
        sink = (self.cluster_sink if write == "PATCH" else self.role_sink)(write, *script, profile=profile)
        error = self.fails(code, (self.patch if write == "PATCH" else self.delete)(sink))
        self.assertEqual(set(error.details) - {"target", "status"}, set())
        return error.may_be_applied

    def test_a_server_error_or_lost_connection_keeps_its_error_and_is_marked(self) -> None:
        reset = requests.exceptions.ConnectionError("reset")
        for profile in ("run", "click"):
            for write, target, row in (("PATCH", "clusters", CL1), ("DELETE", "program_roles", RO1)):
                for status in (500, 502, 503, 504, 520):
                    self.assertEqual(
                        self.may_be_applied("middleware_failed", Reply(status, {}), write=write, profile=profile),
                        {"target": target, "row_id": row, "cause": "status", "status": status},
                    )
                self.assertEqual(
                    self.may_be_applied("airtable_unreachable", reset, write=write, profile=profile),
                    {"target": target, "row_id": row, "cause": "connection"},
                )

    def test_a_lost_attempt_counts_when_the_retry_tells_nothing(self) -> None:
        lost = {"target": "clusters", "row_id": CL1, "cause": "status", "status": 502}
        never_left = requests.exceptions.ConnectTimeout("no route")
        self.assertEqual(self.may_be_applied("airtable_unreachable", Reply(502, {}), never_left), lost)
        self.assertEqual(self.may_be_applied("airtable_busy", Reply(502, {}), Reply(429, {})), lost)

    def test_a_refusal_or_a_request_that_never_left_is_not_marked(self) -> None:
        never_left = requests.exceptions.ConnectTimeout("no route")
        for code, *script in (
            ("airtable_unreachable", never_left),
            ("airtable_busy", Reply(429, {})),
            ("invalid_value", Reply(422, {})),
            ("middleware_key_refused", Reply(401, {})),
            ("operation_not_allowed", Reply(405, {})),
            ("middleware_failed", Reply(400, {})),
            ("invalid_value", Reply(502, {}), Reply(422, {})),  # the retry got a clear no
        ):
            self.assertIsNone(self.may_be_applied(code, *script), (code, script))
        error = self.fails("middleware_failed", self.get(self.sink({"GET /clusters": [Reply(502, {})]})))
        self.assertIsNone(error.may_be_applied)  # a read changes nothing

    def test_a_connection_that_never_opened_is_not_marked(self) -> None:
        # Refused, or the name did not resolve: nothing was sent (as requests
        # raises it, around urllib3's MaxRetryError).
        refused = requests.exceptions.ConnectionError(
            MaxRetryError(None, "/clusters", NewConnectionError(None, "connection refused"))
        )
        for profile in ("run", "click"):
            for write in ("PATCH", "DELETE"):
                self.assertIsNone(self.may_be_applied("airtable_unreachable", refused, write=write, profile=profile))
        # An earlier attempt that may have arrived still counts.
        lost = {"target": "clusters", "row_id": CL1, "cause": "status", "status": 502}
        self.assertEqual(self.may_be_applied("airtable_unreachable", Reply(502, {}), refused), lost)
        # A DELETE's 404 after it is the record gone, not "deleted by that attempt".
        sink = self.role_sink("DELETE", refused, Reply(404, {"detail": "Not Found"}))
        self.fails("airtable_record_not_found", self.delete(sink))

    def test_a_patch_answer_only_needs_to_name_the_record(self) -> None:
        sink = self.cluster_sink("PATCH", Reply(200, {"records": [{"id": CL2}, {"id": CL1}]}))
        self.assertTrue(self.patch(sink)().written)


# ---------------------------------------------------------
# Profiles and retries
# ---------------------------------------------------------


class ProfileTests(CallCase):
    def timeouts(self) -> set:
        return {kwargs["timeout"] for _, kwargs in self.adapter.sent}

    def test_timeouts_as_passed_to_the_transport(self) -> None:
        for profile, timeout in (("run", (10, 120)), ("click", (5, 20))):
            sink = self.cluster_sink("PATCH", Reply(200, recs(CLUSTER)), profile=profile)
            self.patch(sink)()
            sink.read_table("clusters", ["name"])
            self.assertEqual(self.timeouts(), {timeout}, profile)
            sink = self.role_sink("DELETE", Reply(200, deleted(RO1)), profile=profile)
            self.delete(sink)()
            self.assertEqual(self.timeouts(), {timeout}, profile)
            sink = self.cluster_sink("POST", Reply(201, recs(rec(NEW))), profile=profile)
            self.post(sink)()
            self.assertEqual(self.timeouts(), {timeout}, profile)

    def test_run_waits_30s_on_429_up_to_3_times(self) -> None:
        busy = Reply(429, {"detail": "rate limited"})
        sink = self.cluster_sink("PATCH", busy, busy, Reply(200, recs(CLUSTER)))
        self.assertTrue(self.patch(sink)().written)
        self.assertEqual((self.sleeps, self.writes()), ([30, 30], ["PATCH"] * 3))

        sink = self.cluster_sink("PATCH", busy)
        error = self.fails("airtable_busy", self.patch(sink))
        self.assertEqual(error.message, "Airtable is busy. Try again in a minute.")
        self.assertTrue(ms.is_general_middleware_failure(error))
        self.assertEqual((self.sleeps, self.writes()), ([30, 30, 30], ["PATCH"] * 4))

        sink = self.sink({"GET /clusters": [busy, Reply(200, recs(CLUSTER))]})
        self.assertEqual(len(sink.read_table("clusters", ["name"])), 1)
        self.assertEqual(self.sleeps, [30])

    def test_run_backs_off_5_15_45(self) -> None:
        for failure in (Reply(502, {}), Reply(503, {}), Reply(504, {}), requests.exceptions.ConnectionError("reset"),
                        requests.exceptions.ConnectTimeout("no route")):
            sink = self.cluster_sink("PATCH", failure, failure, failure, Reply(200, recs(CLUSTER)))
            self.assertTrue(self.patch(sink)().written)
            self.assertEqual((self.sleeps, self.writes()), ([5, 15, 45], ["PATCH"] * 4))

            sink = self.role_sink("DELETE", failure)
            code = "middleware_failed" if isinstance(failure, Reply) else "airtable_unreachable"
            error = self.fails(code, self.delete(sink))
            self.assertTrue(ms.is_general_middleware_failure(error))
            self.assertEqual((self.sleeps, self.writes()), ([5, 15, 45], ["DELETE"] * 4))

            sink = self.sink({"GET /clusters": [failure, Reply(200, recs(CLUSTER))]})
            sink.read_table("clusters", ["name"])
            self.assertEqual(self.sleeps, [5])

    def test_run_counts_429_and_502_apart(self) -> None:
        busy, down = Reply(429, {}), Reply(502, {})
        sink = self.cluster_sink("PATCH", busy, down, busy, down, Reply(200, recs(CLUSTER)))
        self.assertTrue(self.patch(sink)().written)
        self.assertEqual((self.sleeps, self.writes()), ([30, 5, 30, 15], ["PATCH"] * 5))

        sink = self.role_sink("DELETE", busy, down, busy, down, busy, down, Reply(200, deleted(RO1)))
        self.assertTrue(self.delete(sink)().written)
        self.assertEqual((self.sleeps, self.writes()), ([30, 5, 30, 15, 30, 45], ["DELETE"] * 7))

        sink = self.sink({"GET /clusters": [busy, down, busy, down, busy, down, down]})  # the fourth 502 is the end
        error = self.fails("middleware_failed", self.get(sink))
        self.assertIn("HTTP 502", error.message)
        self.assertEqual((self.sleeps, len(self.methods())), ([30, 5, 30, 15, 30, 45], 7))

        sink = self.sink({"GET /clusters": [down, busy, busy, busy, busy]})  # the fourth 429 is the end
        self.fails("airtable_busy", self.get(sink))
        self.assertEqual((self.sleeps, len(self.methods())), ([5, 30, 30, 30], 5))

    def test_click_retries_only_a_502_503_504_once_after_2s(self) -> None:
        for failure in (Reply(502, {}), Reply(503, {}), Reply(504, {})):
            sink = self.cluster_sink("PATCH", failure, Reply(200, recs(CLUSTER)), profile="click")
            self.assertTrue(self.patch(sink)().written)
            self.assertEqual((self.sleeps, self.writes()), ([2], ["PATCH", "PATCH"]))

            sink = self.cluster_sink("PATCH", failure, profile="click")
            error = self.fails("middleware_failed", self.patch(sink))
            self.assertTrue(ms.is_general_middleware_failure(error))
            self.assertEqual((self.sleeps, self.writes()), ([2], ["PATCH", "PATCH"]))

            sink = self.role_sink("DELETE", failure, Reply(200, deleted(RO1)), profile="click")
            self.assertTrue(self.delete(sink)().written)
            self.assertEqual((self.sleeps, self.writes()), ([2], ["DELETE", "DELETE"]))

            sink = self.sink({"GET /clusters": [failure, Reply(200, recs(CLUSTER))]}, profile="click")
            sink.read_table("clusters", ["name"])
            self.assertEqual((self.sleeps, self.methods()), ([2], ["GET", "GET"]))

    def test_click_never_retries_a_connection_error(self) -> None:
        for failure in (requests.exceptions.ConnectionError("reset"), requests.exceptions.ConnectTimeout("no route"),
                        requests.exceptions.SSLError("handshake"), requests.exceptions.ProxyError("proxy")):
            sink = self.cluster_sink("PATCH", failure, Reply(200, recs(CLUSTER)), profile="click")
            error = self.fails("airtable_unreachable", self.patch(sink))
            self.assertEqual(error.message, "Could not reach the middleware while writing the Airtable Clusters table.")
            self.assertTrue(ms.is_general_middleware_failure(error))
            self.assertEqual((self.sleeps, self.writes()), ([], ["PATCH"]))

            sink = self.role_sink("DELETE", failure, Reply(200, deleted(RO1)), profile="click")
            self.fails("airtable_unreachable", self.delete(sink))
            self.assertEqual((self.sleeps, self.writes()), ([], ["DELETE"]))

            sink = self.sink({"GET /clusters": [failure, Reply(200, recs(CLUSTER))]}, profile="click")
            error = self.fails("airtable_unreachable", self.get(sink))
            self.assertEqual(error.message, "Could not reach the middleware while reading the Airtable Clusters table.")
            self.assertEqual((self.sleeps, self.methods()), ([], ["GET"]))

    def test_click_answers_busy_at_once_on_a_delete(self) -> None:
        sink = self.role_sink("DELETE", Reply(429, {"detail": "rate limited"}), Reply(200, deleted(RO1)), profile="click")
        error = self.fails("airtable_busy", self.delete(sink))
        self.assertEqual(error.message, "Airtable is busy. Try again in a minute.")
        self.assertTrue(ms.stops_job(error))
        self.assertEqual((self.sleeps, self.writes()), ([], ["DELETE"]))

    def test_click_answers_busy_at_once(self) -> None:
        busy = Reply(429, {"detail": "rate limited"})
        for method, call in (("PATCH", self.patch), ("POST", self.post)):
            sink = self.cluster_sink(method, busy, profile="click")
            error = self.fails("airtable_busy", call(sink))
            self.assertTrue(ms.is_general_middleware_failure(error))
            self.assertEqual((self.sleeps, self.writes()), ([], [method]))
        sink = self.sink({"GET /clusters": [busy]}, profile="click")
        self.fails("airtable_busy", self.get(sink))
        self.assertEqual((self.sleeps, self.methods()), ([], ["GET"]))

    def test_500_is_never_retried_in_either_profile(self) -> None:
        for profile in ("run", "click"):
            sink = self.cluster_sink("PATCH", Reply(500, {}), Reply(200, recs(CLUSTER)), profile=profile)
            self.fails("middleware_failed", self.patch(sink))
            self.assertEqual((self.sleeps, self.writes()), ([], ["PATCH"]))


class PostTests(CallCase):
    UNCLEAR = (
        requests.exceptions.ReadTimeout("slow"),
        requests.exceptions.ConnectionError("reset by peer"),
        requests.exceptions.SSLError("handshake"),
        requests.exceptions.ProxyError("proxy"),
        requests.exceptions.ChunkedEncodingError("cut"),
        Reply(500, {}),
        Reply(502, {}),
        Reply(503, {}),
        Reply(504, {}),
        Reply(520, {}),
        Reply(202, recs(rec(NEW))),
        Reply(204, raw=b""),
    )

    def test_a_create_is_never_repeated_when_the_row_may_exist(self) -> None:
        for profile in ("run", "click"):
            for failure in self.UNCLEAR:
                sink = self.cluster_sink("POST", failure, Reply(201, recs(rec(NEW))), profile=profile)
                error = self.fails("outcome_unknown", self.post(sink))
                self.assertEqual(
                    error.message, "The Hub could not confirm that Airtable created the row. Run the sync before trying again."
                )
                self.assertFalse(ms.is_general_middleware_failure(error))
                self.assertEqual((self.writes(), self.sleeps), (["POST"], []), (profile, failure))  # exactly ONE POST

    def test_a_malformed_answer_is_outcome_unknown(self) -> None:
        bodies = [
            Reply(201, raw=b"created"),
            Reply(201, {"ok": True}),
            Reply(201, recs()),
            Reply(201, recs(rec(NEW), rec(CL2))),  # not exactly the one record sent
            Reply(201, recs({"fields": {"name": "New"}})),
            Reply(201, recs(rec("rec123"))),
            Reply(201, recs(rec("../clusters"))),
            Reply(201, recs("recN1e2W3n4E5w6N7")),
            Reply(200, recs(rec(""))),
            Reply(201, [rec(NEW)]),
        ]
        for reply in bodies:
            sink = self.cluster_sink("POST", reply)
            with self.assertLogs(LOGGER, level="WARNING"):
                self.fails("outcome_unknown", self.post(sink))
            self.assertEqual(self.writes(), ["POST"])

    def test_200_and_201_both_create(self) -> None:
        for status in (200, 201):
            result = self.post(self.cluster_sink("POST", Reply(status, recs(rec(NEW, name="New")))))()
            self.assertEqual((result.row_id, result.status), (NEW, "written"))

    def test_retried_on_a_connect_timeout(self) -> None:
        never_left = requests.exceptions.ConnectTimeout("no route")
        sink = self.cluster_sink("POST", never_left, never_left, Reply(201, recs(rec(NEW))))
        self.assertEqual(self.post(sink)().row_id, NEW)
        self.assertEqual((self.sleeps, self.writes()), ([5, 15], ["POST"] * 3))

        sink = self.cluster_sink("POST", never_left)
        error = self.fails("airtable_unreachable", self.post(sink))  # it never left: not outcome_unknown
        self.assertTrue(ms.is_general_middleware_failure(error))
        self.assertEqual((self.sleeps, self.writes()), ([5, 15, 45], ["POST"] * 4))

        # On a click nothing but a 502 / 503 / 504 answer is retried.
        sink = self.cluster_sink("POST", never_left, Reply(201, recs(rec(NEW))), profile="click")
        error = self.fails("airtable_unreachable", self.post(sink))
        self.assertTrue(ms.is_general_middleware_failure(error))
        self.assertEqual((self.sleeps, self.writes()), ([], ["POST"]))

    def test_the_cause_of_an_unknown_outcome(self) -> None:
        causes = (
            (requests.exceptions.ReadTimeout("slow"), "timeout", None),
            (requests.exceptions.ConnectionError("reset by peer"), "connection", None),
            (requests.exceptions.SSLError("handshake"), "connection", None),
            (requests.exceptions.ChunkedEncodingError("cut"), "connection", None),
            (Reply(500, {}), "status", 500),
            (Reply(503, {}), "status", 503),
            (Reply(202, recs(rec(NEW))), "status", 202),
            (Reply(201, raw=b"created"), "body", None),
            (Reply(200, recs()), "body", None),
        )
        for profile in ("run", "click"):
            for failure, cause, status in causes:
                error = self.fails("outcome_unknown", self.post(self.cluster_sink("POST", failure, profile=profile)))
                self.assertEqual(error.details["cause"], cause, failure)
                self.assertEqual(error.details.get("status"), status)
                self.assertFalse(ms.is_general_middleware_failure(error))
                self.assertEqual(ms.stops_job(error), cause != "body")

    def test_retried_on_429_in_a_run(self) -> None:
        busy = Reply(429, {"detail": "rate limited"})
        sink = self.cluster_sink("POST", busy, busy, busy, Reply(201, recs(rec(NEW))))
        self.assertEqual(self.post(sink)().row_id, NEW)
        self.assertEqual((self.sleeps, self.writes()), ([30, 30, 30], ["POST"] * 4))
        sink = self.cluster_sink("POST", busy)
        self.fails("airtable_busy", self.post(sink))
        self.assertEqual(len(self.writes()), 4)

    def test_unclear_after_a_retry_is_still_unknown(self) -> None:
        sink = self.cluster_sink("POST", Reply(429, {}), Reply(502, {}), Reply(201, recs(rec(NEW))))
        self.fails("outcome_unknown", self.post(sink))
        self.assertEqual(self.writes(), ["POST", "POST"])


class DeleteTests(CallCase):
    def test_404_on_the_retry_counts_as_deleted(self) -> None:
        gone = Reply(404, {"detail": "Not Found"})
        for lost in (Reply(502, {}), Reply(504, {}), requests.exceptions.ConnectionError("reset")):
            sink = self.role_sink("DELETE", lost, gone)
            result = self.delete(sink)()
            self.assertEqual((result.status, result.row_id), ("written", RO1))
            self.assertEqual((self.writes(), self.sleeps), (["DELETE", "DELETE"], [5]))
        for lost in (Reply(502, {}), Reply(503, {}), Reply(504, {})):  # all a click retries
            sink = self.role_sink("DELETE", lost, gone, profile="click")
            self.assertTrue(self.delete(sink)().written)
            self.assertEqual(self.sleeps, [2])

    def test_404_after_attempts_that_never_arrived_is_not_found(self) -> None:
        gone = Reply(404, {"detail": "Not Found"})
        never_left = requests.exceptions.ConnectTimeout("no route")
        busy = Reply(429, {})
        for attempts, sleeps in (((never_left,), [5]), ((never_left, never_left), [5, 15]), ((never_left, busy), [5, 30]),
                                 ((busy, never_left, busy), [30, 5, 30])):
            sink = self.role_sink("DELETE", *attempts, gone)
            error = self.fails("airtable_record_not_found", self.delete(sink))
            self.assertEqual(error.message, "This row is no longer in the Airtable Program Roles table. Run the sync, then try again.")
            self.assertEqual((self.sleeps, len(self.writes())), (sleeps, len(attempts) + 1))
        # One attempt that may have arrived is enough, wherever it is in the sequence.
        for attempts in ((never_left, Reply(502, {})), (Reply(503, {}), never_left), (busy, requests.exceptions.ConnectionError("reset"), busy)):
            sink = self.role_sink("DELETE", *attempts, gone)
            self.assertTrue(self.delete(sink)().written, attempts)

    def test_404_on_the_first_attempt_is_not_found(self) -> None:
        sink = self.role_sink("DELETE", Reply(404, {"detail": "Not Found"}))
        self.fails("airtable_record_not_found", self.delete(sink))
        self.assertEqual(self.writes(), ["DELETE"])

    def test_404_after_a_429_is_not_found(self) -> None:
        # A 429 was not processed, so that attempt can't have deleted the row.
        sink = self.role_sink("DELETE", Reply(429, {}), Reply(404, {"detail": "Not Found"}))
        self.fails("airtable_record_not_found", self.delete(sink))
        self.assertEqual(self.sleeps, [30])

    def test_a_patch_404_on_the_retry_is_still_not_found(self) -> None:
        sink = self.cluster_sink("PATCH", Reply(502, {}), Reply(404, {"detail": "Not Found"}))
        self.fails("airtable_record_not_found", self.patch(sink))

    def test_200_without_deleted_true_is_never_written(self) -> None:
        bodies = [
            (Reply(200, {"records": [{"id": RO1, "deleted": False}]}), "middleware_failed"),
            (Reply(200, {"records": [{"id": RO1}]}), "write_unconfirmed"),
            (Reply(200, {"records": [{"id": RO1, "deleted": "true"}]}), "write_unconfirmed"),
            (Reply(200, deleted(CL2)), "write_unconfirmed"),
            (Reply(200, recs()), "write_unconfirmed"),
            (Reply(200, raw=b"ok"), "write_unconfirmed"),
            (Reply(200, {"deleted": True}), "write_unconfirmed"),
        ]
        for reply, code in bodies:
            self.fails(code, self.delete(self.role_sink("DELETE", reply)))
            self.assertEqual(self.writes(), ["DELETE"])


# ---------------------------------------------------------
# The key never leaks
# ---------------------------------------------------------


class SecretTests(CallCase):
    def test_the_key_is_in_no_message_detail_or_log(self) -> None:
        leaky = {"detail": {"error": f"denied for {KEY}", "message": f"key {KEY}", "fields": [KEY], "records": [KEY]}, "message": KEY}
        failures = [
            requests.exceptions.ConnectionError(f"HTTPSConnectionPool: X-API-Key {KEY} refused"),
            requests.exceptions.ConnectTimeout(f"timeout with {KEY}"),
            requests.exceptions.ReadTimeout(f"read {KEY}"),
            requests.exceptions.RequestException(f"odd {KEY}"),
            *(Reply(status, leaky) for status in (302, 400, 401, 403, 404, 405, 422, 429, 500, 502, 503)),
            Reply(403, {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": [KEY, "origin"]}}),
            Reply(200, raw=f"<html>{KEY}</html>".encode()),
            Reply(201, raw=f"<html>{KEY}</html>".encode()),
            Reply(200, {"records": [{"id": KEY}]}),
        ]
        raised = 0
        for profile in ("run", "click"):
            for failure in failures:
                attempts = [
                    (self.get, self.sink({"GET /clusters": [failure]}, profile=profile)),
                    (self.patch, self.cluster_sink("PATCH", failure, profile=profile)),
                    (self.post, self.cluster_sink("POST", failure, profile=profile)),
                    (self.delete, self.role_sink("DELETE", failure, profile=profile)),
                ]
                for call, sink in attempts:
                    with self.assertLogs(LOGGER, level="DEBUG") as logs:
                        logging.getLogger(LOGGER).info("probe")  # so a quiet path doesn't fail assertLogs
                        try:
                            call(sink)()
                        except AirtableSyncError as error:
                            raised += 1
                            self.assert_clean(error)
                            self.assertNotIn(KEY, str(error))
                    for line in logs.output:
                        self.assertNotIn(KEY, line)
                    for record in logs.records:
                        self.assertNotIn(KEY, record.getMessage())
        self.assertGreater(raised, 100)

    def test_failures_are_logged_with_method_and_path_only(self) -> None:
        sink = self.cluster_sink("PATCH", Reply(500, {"detail": "the body text"}))
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.fails("middleware_failed", self.patch(sink))
        self.assertEqual(logs.output, [f"WARNING:{LOGGER}:Airtable sync: middleware PATCH /clusters failed (HTTP 500)"])
        sink = self.sink({"GET /clusters": [requests.exceptions.ReadTimeout(f"slow {KEY}")]})
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.fails("airtable_unreachable", self.get(sink))
        self.assertEqual(logs.output, [f"WARNING:{LOGGER}:Airtable sync: middleware GET /clusters failed (ReadTimeout)"])

    def test_an_exception_text_is_never_logged(self) -> None:
        """requests' texts can repeat a header value (as its repr), the host and the query."""
        texts = (
            f"Invalid header value {KEY.encode()!r}",
            f"HTTPSConnectionPool(host='mw.example.test', port=443): Max retries exceeded with url: /clusters?fields=Name",
            f"key {KEY[:14]} then {KEY[14:]}",
            KEY.upper(),
        )
        kinds = (requests.exceptions.ConnectionError, requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout,
                 requests.exceptions.InvalidHeader, requests.exceptions.RequestException)
        for text in texts:
            for kind in kinds:
                for profile in ("run", "click"):
                    attempts = [
                        (self.get, self.sink({"GET /clusters": [kind(text)]}, profile=profile), "GET /clusters"),
                        (self.patch, self.cluster_sink("PATCH", kind(text), profile=profile), "PATCH /clusters"),
                        (self.post, self.cluster_sink("POST", kind(text), profile=profile), "POST /clusters"),
                        (self.delete, self.role_sink("DELETE", kind(text), profile=profile), "DELETE /program-roles"),
                    ]
                    for call, sink, what in attempts:
                        with self.assertLogs(LOGGER, level="DEBUG") as logs:
                            with self.assertRaises(AirtableSyncError) as ctx:
                                call(sink)()
                        self.assert_clean(ctx.exception)
                        self.assertEqual(
                            set(logs.output), {f"WARNING:{LOGGER}:Airtable sync: middleware {what} failed ({kind.__name__})"}
                        )

    def test_the_module_does_not_format_exceptions(self) -> None:
        import inspect

        source = inspect.getsource(ms)
        self.assertNotIn("_scrub(", source)
        self.assertNotIn("str(exc)", source)
        self.assertNotIn("repr(exc)", source)
        self.assertNotIn("exc_info", source)
        self.assertNotIn("logger.exception", source)

    def test_validation_messages_are_clean(self) -> None:
        sink = self.sink()
        self.fails("invalid_value", sink.create, "clusters", {"name": ""})
        self.fails("delete_not_allowed", sink.delete, "clusters", CL1, expected={"name": "x"})
        self.assertNotIn(KEY, repr(sink.config))


# ---------------------------------------------------------
# Not wired
# ---------------------------------------------------------


class NotWiredTests(unittest.TestCase):
    # (Rewritten for C-3: was "the source guard is unchanged", which pinned
    # the middleware source's refusal. The guard now lets the middleware
    # source through: its writer is the real sink, built without a call.)
    def test_the_middleware_source_builds_the_real_sink_without_a_call(self) -> None:
        from app.services.airtable_sync import two_way

        with mock.patch.object(two_way, "SINK_FACTORY", None), mock.patch(
            "requests.Session.request", side_effect=AssertionError("a request was sent")
        ):
            writer = two_way.make_writer(settings())
        self.assertIsInstance(writer.sink, ms.MiddlewareSink)
        self.assertTrue(writer.sink.config.writes_on)  # settings() has every switch on
        with self.assertRaises(AirtableSyncError) as ctx:
            two_way.make_writer(settings(AIRTABLE_SYNC_SOURCE="copies"))
        self.assertEqual(ctx.exception.code, airtable_reader.TWO_WAY_SOURCE_CODE)


class WiredTests(unittest.TestCase):
    """Since C-2 the 2-way writer goes through the sink. Who names it, and
    where one is built, is pinned on purpose."""

    @staticmethod
    def app_sources() -> dict[str, str]:
        import pathlib

        app = pathlib.Path(ms.__file__).parents[2]
        return {
            path.relative_to(app).as_posix(): path.read_text(encoding="utf-8")
            for path in app.rglob("*.py")
            if path.name != "middleware_sink.py"
        }

    def test_only_these_modules_of_the_app_name_the_sink(self) -> None:
        users = sorted(name for name, source in self.app_sources().items() if "middleware_sink" in source)
        folder = "services/airtable_sync/"
        self.assertEqual(users, [folder + n for n in ("additions.py", "airtable_writer.py", "runner.py", "two_way.py")])

    def test_a_sink_is_built_in_one_place_only(self) -> None:
        builders = sorted(name for name, source in self.app_sources().items() if "MiddlewareSink(" in source)
        self.assertEqual(builders, ["services/airtable_sync/two_way.py"])
        source = self.app_sources()["services/airtable_sync/two_way.py"]
        self.assertEqual(source.count("MiddlewareSink("), 1)
        self.assertEqual(source.count("build_sink_config("), 1)

    def test_the_direct_source_has_no_writer(self) -> None:
        from app.services.airtable_sync import two_way

        self.assertIsNone(two_way.SINK_FACTORY)  # only a test fixture ever sets it
        for source in (None, "", "airtable"):
            with self.assertRaises(AirtableSyncError) as ctx:
                two_way.make_writer(settings(AIRTABLE_SYNC_SOURCE=source))
            self.assertEqual(
                (ctx.exception.code, ctx.exception.message),
                (airtable_reader.TWO_WAY_SOURCE_CODE, two_way.DIRECT_SOURCE_REFUSAL),
            )

    def test_creating_programs_is_on_and_the_designation_options_stay_off_in_the_source(self) -> None:
        # (Rewritten for C-3: creating programs is on, MW40. The options
        # gate stays off in committed code.)
        from app.services.airtable_sync import designations

        self.assertIs(ms.PROGRAM_CREATE_ENABLED, True)
        self.assertIs(designations.DESIGNATION_OPTIONS_READY, False)


# ---------------------------------------------------------
# Field keys on the write side (MW41)
# ---------------------------------------------------------

# Every Airtable field name the Hub knows (the labels), and every key.
_LABELS = frozenset(airtable_reader.MIDDLEWARE_FIELD_LABELS.values())
_KEYS = frozenset(k for keys in airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS.values() for k in keys)


class FieldKeyTests(SinkCase):
    """What leaves the sink names fields by the middleware's KEYS only: the
    query of every GET, the fields of every POST and PATCH. Record-id fields
    are arrays (MW17)."""

    def assert_keys_only(self, entity: str, names) -> None:
        documented = airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS[entity]
        for name in names:
            self.assertIn(name, documented, f"{name!r} is not a key of {entity}")
            self.assertNotIn(name, _LABELS - _KEYS, f"{name!r} is an Airtable field name, not a key")

    def assert_every_get_by_key(self, entity: str) -> None:
        gets = [i for i, (request, _) in enumerate(self.adapter.sent) if request.method == "GET"]
        self.assertTrue(gets)
        for i in gets:
            names = [v for k, v in self.query(i)]
            self.assertEqual({k for k, v in self.query(i)}, {"fields"})
            self.assert_keys_only(entity, names)

    def created_fields(self, entity: str) -> dict:
        (record,) = self.body()["records"]
        self.assertEqual(set(record), {"fields"})
        self.assert_keys_only(entity, record["fields"])
        return record["fields"]

    def updated_fields(self, entity: str, rid: str) -> dict:
        (record,) = self.body()["records"]
        self.assertEqual(record["id"], rid)
        self.assert_keys_only(entity, record["fields"])
        return record["fields"]

    # -- create ----------------------------------------------------------

    def test_a_cluster_is_created_with_name_and_origin_hub(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(200, recs())], "POST /clusters": [Reply(201, recs(rec(NEW, name="Health")))]})
        result = w.AirtableWriter(sink).create_scope("clusters", "Health")
        self.assertEqual(result.row_id, NEW)
        self.assertEqual(self.created_fields("clusters"), {"name": "Health", "origin": "Hub"})
        self.assert_every_get_by_key("clusters")

    def test_a_program_is_created_with_name_clusters_as_an_array_and_origin_hub(self) -> None:
        sink = self.sink(
            {"GET /programs": [Reply(200, recs())], "POST /programs": [Reply(201, recs(rec(NEW, cluster_record_id=[CL1])))]}
        )
        with mock.patch.object(ms, "PROGRAM_CREATE_ENABLED", True):
            w.AirtableWriter(sink).create_scope("programs", "Rural Clinics", [CL1])
        self.assertEqual(
            self.created_fields("programs"), {"name": "Rural Clinics", "cluster_record_id": [CL1], "origin": "Hub"}
        )
        self.assert_every_get_by_key("programs")

    def test_a_user_is_created_with_first_and_last_name_never_name(self) -> None:
        sink = self.sink({"POST /users": [Reply(201, recs(rec(NEW)))]})
        sink.create(
            "users",
            {"first_name": "Jane", "last_name": "Doe", "work_email": "jane@example.org", "alias_email": "jdoe@example.org"},
        )
        fields = self.created_fields("users")
        self.assertEqual(
            fields,
            {"first_name": "Jane", "last_name": "Doe", "work_email": "jane@example.org", "alias_email": "jdoe@example.org"},
        )
        self.assertNotIn("name", fields)

    def test_a_program_roles_row_is_created_with_the_three_keys_ids_as_arrays(self) -> None:
        sink = self.sink(
            {"GET /program-roles": [Reply(200, recs())], "POST /program-roles": [Reply(201, recs(rec(NEW)))]}
        )
        w.AirtableWriter(sink).create_program_role(EM1, PR1, "Program Lead")
        self.assertEqual(
            self.created_fields("program_roles"),
            {"employee_record_id": [EM1], "original_program_record_id": [PR1], "designation": "Program Lead"},
        )
        self.assert_every_get_by_key("program_roles")

    # -- update ----------------------------------------------------------

    def test_a_scope_name_update_sends_only_the_name_key(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(200, recs(CLUSTER))], "PATCH /clusters": [Reply(200, recs(rec(CL1, name="New")))]})
        writer = w.AirtableWriter(sink)
        writer.update_located(writer.locate("clusters", CL1, ["name"]), {"name": "New"})
        self.assertEqual(self.updated_fields("clusters", CL1), {"name": "New"})
        self.assert_every_get_by_key("clusters")

    def test_a_cluster_link_update_sends_the_whole_list_as_an_array(self) -> None:
        program = rec(PR1, record_id=PR1, cluster_record_id=[CL1])
        sink = self.sink({"GET /programs": [Reply(200, recs(program))], "PATCH /programs": [Reply(200, recs(rec(PR1)))]})
        writer = w.AirtableWriter(sink)
        writer.update_located(writer.locate("programs", PR1, ["cluster_record_ids"]), {"cluster_record_ids": [CL1, CL2]})
        self.assertEqual(self.updated_fields("programs", PR1), {"cluster_record_id": [CL1, CL2]})
        self.assert_every_get_by_key("programs")

    def test_a_program_roles_update_sends_the_designation_alone(self) -> None:
        sink = self.sink({"GET /program-roles": [Reply(200, recs(ROLE))], "PATCH /program-roles": [Reply(200, recs(rec(RO1)))]})
        writer = w.AirtableWriter(sink)
        row = writer.locate_pair(EM1, PR1)
        writer.update_located(row, {"designation": "Program Lead"})
        self.assertEqual(self.updated_fields("program_roles", RO1), {"designation": "Program Lead"})
        self.assert_every_get_by_key("program_roles")
        # Any other Program Roles field: refused before any HTTP call (MW15).
        sent = len(self.adapter.sent)
        error = self.fails("field_not_writable", writer.update_located, row, {"employee_record_id": [CL1]})
        self.assertEqual(error.details["fields"], ["employee_record_id"])
        self.assertEqual(len(self.adapter.sent), sent)

    # -- delete ----------------------------------------------------------

    def test_a_program_roles_delete_reads_by_key_and_sends_only_the_id(self) -> None:
        sink = self.sink({"GET /program-roles": [Reply(200, recs(ROLE))], "DELETE /program-roles": [Reply(200, deleted(RO1))]})
        writer = w.AirtableWriter(sink)
        writer.delete_located(writer.locate_pair(EM1, PR1))
        self.assertEqual(self.methods(), ["GET", "GET", "DELETE"])
        self.assertEqual(self.query(), [("ids", RO1)])
        self.assertIsNone(self.request().body)
        self.assert_every_get_by_key("program_roles")
        fresh = [v for k, v in self.query(1)]
        self.assertEqual(
            sorted(fresh), sorted(["employee_record_id", "original_program_record_id", "designation", "record_id"])
        )

    # -- old names -------------------------------------------------------

    def test_an_old_field_name_is_refused_before_any_http_call(self) -> None:
        sink = self.sink({})
        error = self.fails(
            "field_not_writable",
            sink.create,
            "program_roles",
            {"Employee Record ID": [EM1], "Original Program Record ID": [PR1], "Designation": "Lead"},
        )
        self.assertEqual(error.details["fields"], ["Employee Record ID", "Original Program Record ID", "Designation"])
        self.fails("field_not_writable", sink.update, "program_roles", RO1, {"Designation": "Lead"}, expected={"Designation": "Member"})
        self.fails(
            "field_not_writable", sink.update, "programs", PR1, {"Cluster Record ID": [CL1]}, expected={"Cluster Record ID": []}
        )
        self.fails("field_not_writable", sink.create, "clusters", {"Name": "Health", "Origin": "Hub"})
        with self.assertRaises(ValueError):
            sink.read_table("program_roles", ["Designation"])
        with self.assertRaises(ValueError):
            sink.delete(
                "program_roles", RO1,
                expected={"Employee Record ID": [EM1], "Original Program Record ID": [PR1], "Designation": "Member"},
            )
        with self.assertRaises(ValueError):  # the writer knows only logical names
            w.AirtableWriter(sink).cells("program_roles", {"Designation": "Lead"})
        self.assertEqual(self.adapter.sent, [])

    # -- the Record ID safety rule (C-2) ---------------------------------

    def test_a_row_is_located_by_its_record_id_key(self) -> None:
        sink = self.sink({"GET /clusters": [Reply(200, recs(CLUSTER))]})
        row = w.AirtableWriter(sink).locate("clusters", CL1, ["name"])
        self.assertEqual((row.row_id, row.value("name")), (CL1, "Health"))
        self.assertEqual(self.query(), [("fields", "name"), ("fields", "record_id")])

    def test_a_record_id_that_differs_from_the_row_id_writes_nothing(self) -> None:
        other = rec(CL1, record_id=CL2, name="Health", origin="Hub")
        sink = self.sink({"GET /clusters": [Reply(200, recs(other))]})
        self.fails("record_id_mismatch", sink.update, "clusters", CL1, {"name": "New"}, expected={"name": "Health"})
        self.assertEqual(self.writes(), [])
        self.assertIn(("fields", "record_id"), self.query())

    def test_a_created_row_is_linked_only_when_its_record_id_is_its_own_id(self) -> None:
        cases = [
            ("clusters", "GET /clusters", NEW, NEW),
            ("clusters", "GET /clusters", CL2, None),
            ("program_roles", "GET /program-roles", [NEW], NEW),
            ("program_roles", "GET /program-roles", [CL2], None),
        ]
        for entity, path, shown, expected in cases:
            with self.subTest(entity=entity, shown=shown):
                sink = self.sink({path: [Reply(200, recs(rec(NEW, record_id=shown)))]})
                created = w.WriteResult("create", entity, NEW, None, {}, w.WRITTEN)
                self.assertEqual(w.AirtableWriter(sink).linkable_row_id(created), expected)
                self.assertEqual(self.query(), [("fields", "record_id")])

    # -- texts -----------------------------------------------------------

    def assert_label_text(self, error: AirtableSyncError, text: str) -> None:
        self.assertEqual(error.message, text)
        for key in _KEYS - _LABELS:
            self.assertNotIn(f"'{key}'", error.message)

    def test_every_text_that_names_a_field_shows_its_label(self) -> None:
        sink = self.sink({})
        writer = w.AirtableWriter(sink)
        role = {"employee_record_id": [EM1], "original_program_record_id": [PR1], "designation": "Lead"}
        # The sink's value checks.
        error = self.fails("invalid_value", sink.create, "program_roles", {**role, "designation": " "})
        self.assert_label_text(error, "The value for the Airtable field 'Designation' must not be blank.")
        self.assertEqual(error.details["field"], "designation")  # details keep the key
        error = self.fails("invalid_value", sink.create, "program_roles", {**role, "employee_record_id": [EM1, CL1]})
        self.assert_label_text(error, "The value for the Airtable field 'Employee Record ID' must be exactly one record id.")
        error = self.fails("invalid_value", sink.create, "clusters", {"name": 5, "origin": "Hub"})
        self.assert_label_text(error, "The value for the Airtable field 'Name' must be text.")
        error = self.fails("invalid_value", sink.update, "programs", PR1, {"cluster_record_id": 5}, expected={"cluster_record_id": []})
        self.assert_label_text(
            error, "The value for the Airtable field 'Cluster Record ID' must be a record id or a list of record ids."
        )
        # The sink's field check.
        error = self.fails("field_not_writable", sink.create, "users", {"name": "Jane Doe", "work_email": "j@example.org"})
        self.assert_label_text(error, "The middleware does not let the Hub write 'Name' in the Airtable Users table.")
        self.assertEqual(error.details["fields"], ["name"])
        # The writer's own checks.
        error = self.fails("field_not_writable", writer.cells, "users", {"name": "Jane"})
        self.assert_label_text(error, "The middleware does not let the Hub write 'Name' in the Airtable Users table.")
        error = self.fails(
            "invalid_value", writer.cells, "program_roles",
            {"employee_record_id": [], "program_record_id": [PR1], "designation": "Lead"},
        )
        self.assert_label_text(error, "The value for the Airtable field 'Employee Record ID' must be exactly one record id.")
        error = self.fails("invalid_value", writer.cells, "clusters", {"name": " ", w.ORIGIN_FIELD: "Hub"})
        self.assert_label_text(error, "The value for the Airtable field 'Name' must not be blank.")
        self.assertEqual(self.adapter.sent, [])

    def test_a_403_names_the_label_of_the_key_the_middleware_refused(self) -> None:
        refused = {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": ["designation"]}}
        sink = self.sink({"GET /program-roles": [Reply(200, recs(ROLE))], "PATCH /program-roles": [Reply(403, refused)]})
        error = self.fails("field_not_writable", sink.update, "program_roles", RO1, {"designation": "Lead"}, expected={"designation": "Member"})
        self.assert_label_text(error, "The middleware does not let the Hub write 'Designation' in the Airtable Program Roles table.")
        self.assertEqual(error.details["fields"], ["designation"])
        refused = {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": ["record_id"]}}
        sink = self.sink({"GET /clusters": [Reply(403, refused)]})
        error = self.fails("middleware_failed", sink.read_table, "clusters", ["name", "record_id"])
        self.assert_label_text(error, "The middleware does not let the Hub read 'Record ID' in the Airtable Clusters table.")


class KeyConstantTests(unittest.TestCase):
    """Each key is defined once, in airtable_reader (MW41)."""

    def test_the_write_side_takes_its_keys_from_the_reader(self) -> None:
        fields = airtable_reader.MIDDLEWARE_FIELDS
        self.assertEqual(ms.RECORD_ID_FIELD, airtable_reader.MIDDLEWARE_RECORD_ID_KEY)
        self.assertEqual(ms.ORIGIN_FIELD, airtable_reader.MIDDLEWARE_ORIGIN_KEY)
        self.assertEqual(w.ORIGIN_FIELD, airtable_reader.MIDDLEWARE_ORIGIN_KEY)
        self.assertEqual(ms.DESIGNATION_FIELD, fields["program_roles"]["designation"])
        self.assertEqual(
            ms.ENTITIES["programs"].create,
            {fields["programs"]["name"]: ms.TEXT, fields["programs"]["cluster_record_ids"]: ms.RECORD_IDS, ms.ORIGIN_FIELD: ms.SELECT},
        )
        self.assertEqual(
            ms.ENTITIES["program_roles"].delete_expected,
            tuple(fields["program_roles"][n] for n in ("employee_record_id", "program_record_id", "designation")),
        )
        for entity, spec in ms.ENTITIES.items():
            documented = airtable_reader.MIDDLEWARE_DOCUMENTED_FIELDS[entity]
            for name in (*spec.create, *spec.update, *spec.create_required, *spec.delete_expected):
                self.assertIn(name, documented, (entity, name))
                self.assertIn(name, airtable_reader.MIDDLEWARE_FIELD_LABELS, (entity, name))
            self.assertIn(ms.RECORD_ID_FIELD, documented)
        self.assertNotIn(fields["users"]["name"], ms.ENTITIES["users"].create)  # MW3: never the formula
        self.assertEqual(dict(ms.ENTITIES["program_roles"].update), {ms.DESIGNATION_FIELD: ms.SELECT})  # MW15


class SourceScanTests(unittest.TestCase):
    """No Airtable field name, and no middleware key that differs from the
    Hub's own logical name, as a string literal in the write-side modules
    (MW41): they come from airtable_reader's constants. Keys equal to a
    logical name ("name", "designation") can't be told from the logical name
    and are not scanned. ALLOWED lists the literals that are the Hub's own
    record keys, not middleware fields, with how often each appears."""

    # C-3: the modules the click and the run go through to the sink.
    MODULES = ("middleware_sink", "airtable_writer", "two_way", "additions", "sent_markers", "resolutions", "runner")
    ALLOWED = {
        # base["cluster_record_id"] of a program record that is a cluster's alias (scopes_step)
        ("two_way", "cluster_record_id"): 2,
        # latest_airtable["record_id"]: the logical name the 1-way records use
        # (a created scope's record, and a created person's, C-4)
        ("two_way", "record_id"): 2,
        # the click outcome's "origin" (the scope's origin in the Hub), not a field
        ("two_way", "origin"): 1,
        # C-3 scans resolutions too: the name-clash detail's "cluster_record_id"
        # (a Hub key naming the clashing cluster record) ...
        ("resolutions", "cluster_record_id"): 1,
        # ... and the click outcome's "origin", read from and written to the Hub's own dict
        ("resolutions", "origin"): 2,
    }

    def test_no_field_name_or_differing_key_outside_the_constants(self) -> None:
        import ast
        import pathlib

        fields = airtable_reader.MIDDLEWARE_FIELDS
        differing = {key for table in fields.values() for logical, key in table.items() if logical != key}
        differing |= {airtable_reader.MIDDLEWARE_RECORD_ID_KEY, airtable_reader.MIDDLEWARE_ORIGIN_KEY}
        forbidden = differing | set(airtable_reader.MIDDLEWARE_FIELD_LABELS.values())
        folder = pathlib.Path(ms.__file__).parent
        found: dict[tuple[str, str], int] = {}
        for module in self.MODULES:
            tree = ast.parse((folder / f"{module}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in forbidden:
                    found[(module, node.value)] = found.get((module, node.value), 0) + 1
        self.assertEqual(found, self.ALLOWED)

    def test_no_record_fields_read_by_a_literal(self) -> None:
        """C-3: the click's checks compare the last run's read
        (`latest_airtable`, logical names) with the item; they never read a
        middleware or Airtable record's `fields` by a literal name, which
        would tie them to one spelling of a field."""
        import ast
        import pathlib

        folder = pathlib.Path(ms.__file__).parent
        found = []
        for module in self.MODULES:
            tree = ast.parse((folder / f"{module}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Subscript):
                    target, key = node.value, node.slice
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
                    target, key = node.func.value, node.args[0]
                else:
                    continue
                if isinstance(target, ast.Attribute) and target.attr == "fields" and isinstance(key, ast.Constant) and isinstance(key.value, str):
                    found.append((module, node.lineno, key.value))
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
