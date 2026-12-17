"""Airtable sync through the middleware, phase A-2
(AI Docs/plan_airtable_middleware_2026-12-10.md §3.1 to §3.5, §3.9).

The middleware is never called. The HTTP client runs through a REAL
`requests.Session` with a fake transport adapter mounted (owner, 2026-12-11:
option b), so `requests`' own redirect handling, headers and timeouts are
exercised and only the network is faked. Waits go through a recording
`sleep`. Run-level tests reuse the phase 2 fixture (in-memory SQLite, fake
settings, an inline executor).
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs
from types import SimpleNamespace
from unittest import mock

import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from tests.test_airtable_sync_phase2 import (  # noqa: E402  (sets the placeholder DB env first)
    PAT,
    SETTINGS,
    T_ROLES,
    FakeSource,
    SyncFixture,
    airtable_tables,
)

from app.db_v2.models.airtable_sync import AirtableDesignationMappingV2, AirtableSyncLogV2, AirtableSyncRunV2  # noqa: E402
from app.services.airtable_sync import airtable_reader, runs_service  # noqa: E402
from app.services.airtable_sync import middleware_source as mw  # noqa: E402
from app.services.airtable_sync.runner import last_succeeded_summary, row_count_reference  # noqa: E402
from app.services.airtable_sync.airtable_reader import (  # noqa: E402
    MIDDLEWARE_DOCUMENTED_FIELDS,
    MIDDLEWARE_FIELD_LABELS,
    MIDDLEWARE_FIELDS,
    AirtableReadError,
    AirtableSyncConfigError,
    FieldsNotAllowedError,
    RowDropError,
    Snapshot,
    SnapshotRecord,
    build_config,
    check_row_counts,
    read_snapshot,
)

MW_KEY = "mwKEY-0123456789-VERY-SECRET"
MW_URL = "https://mw.example.test"
MW_SETTINGS = {
    "AIRTABLE_SYNC_SOURCE": "middleware",
    "AIRTABLE_MIDDLEWARE_URL": MW_URL,
    "AIRTABLE_MIDDLEWARE_API_KEY": MW_KEY,
}
# What the run needs in middleware mode, plus the direct settings (still set
# in every environment for the widgets): they must not be used.
MW_FULL_SETTINGS = {**SETTINGS, **MW_SETTINGS}


# ---------------------------------------------------------
# The fake transport
# ---------------------------------------------------------


class Reply:
    def __init__(self, status: int = 200, body=None, *, raw: bytes | None = None, headers: dict | None = None):
        self.status = status
        self.raw = raw if raw is not None else json.dumps(body if body is not None else {"records": []}).encode()
        self.headers = headers or {"Content-Type": "application/json"}


class FakeAdapter(BaseAdapter):
    """Answers with scripted replies (a Reply or an exception) per path, in
    order; the last one repeats. Records every request that reaches it."""

    def __init__(self, script: dict[str, list]):
        super().__init__()
        self.script = {k: list(v) for k, v in script.items()}
        self.sent: list[tuple[requests.PreparedRequest, dict]] = []

    def send(self, request, **kwargs):
        self.sent.append((request, kwargs))
        path = requests.utils.urlparse(request.url).path
        queue = self.script[path]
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

    def close(self):
        pass


def session_with(adapter: FakeAdapter) -> requests.Session:
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def records(*recs) -> dict:
    return {"records": [{"id": r[0], "createdTime": "2026-12-07T10:00:00.000Z", "fields": r[1]} for r in recs]}


# The required-field guard's cause, as the run error shows it.
GONE = "It may have been deleted in Airtable, or the middleware no longer returns it."


def mw_tables() -> dict:
    """The four endpoints, in the middleware's field keys. Record id fields
    come as arrays (MW17)."""
    return {
        "clusters": [
            ("recCL1", {"record_id": "recCL1", "name": "Space", "origin": "Airtable"}),
            ("recCL2", {"record_id": "recCL2", "name": "AI for Science"}),
        ],
        "programs": [
            ("recP1", {"record_id": "recP1", "name": "Space Science", "cluster_record_id": ["recCL1"], "program_cluster": ["recCL1"]}),
            # The link disagrees with the ids: a cluster_mismatch log row.
            ("recP2", {"record_id": "recP2", "name": "AI for Math", "cluster_record_id": ["recCL2", "recCL1"], "program_cluster": ["recCL2"]}),
        ],
        "users": [
            ("recU1", {"record_id": "recU1", "name": "Ada Lovelace", "work_email": "ada@renphil.org", "alias_email": "ada.l@renphil.org", "bio": "Hi"}),
            ("recU2", {"record_id": "recU2", "name": "Bob", "work_email": "bob@renphil.org", "department": "Studio Team"}),
        ],
        "program_roles": [
            ("recR1", {"employee_record_id": ["recU1"], "original_program_record_id": ["recP1"], "designation": "Member"}),
            ("recR2", {"employee_record_id": ["recU2"], "original_program_record_id": ["recP2"], "designation": "Program Lead"}),
        ],
    }


def entity_source(tables: dict | None = None) -> FakeSource:
    """A phase 2 FakeSource keyed by entity, the way MiddlewareSource is."""
    tables = tables or mw_tables()
    return FakeSource(
        {
            entity: {
                "fields": set(MIDDLEWARE_DOCUMENTED_FIELDS[entity]),
                "records": [{"id": rid, "fields": dict(fields)} for rid, fields in recs],
            }
            for entity, recs in tables.items()
        }
    )


def mw_config(**overrides) -> airtable_reader.SyncConfig:
    return build_config(SimpleNamespace(**{**MW_SETTINGS, **overrides}))


# ---------------------------------------------------------
# Settings
# ---------------------------------------------------------


class TestSettings(unittest.TestCase):
    def test_blank_or_unset_source_is_airtable(self) -> None:
        for value in (None, "", "  "):
            settings = SimpleNamespace(**{**SETTINGS, "AIRTABLE_SYNC_SOURCE": value})
            self.assertEqual(airtable_reader.sync_source(settings), "airtable")
            self.assertEqual(build_config(settings).source, "airtable")
        self.assertEqual(airtable_reader.sync_source(SimpleNamespace(**SETTINGS)), "airtable")

    def test_source_is_trimmed_and_case_insensitive(self) -> None:
        self.assertEqual(airtable_reader.sync_source(SimpleNamespace(AIRTABLE_SYNC_SOURCE=" Middleware ")), "middleware")

    def test_unknown_source_is_a_config_error(self) -> None:
        with self.assertRaises(AirtableSyncConfigError) as ctx:
            build_config(SimpleNamespace(**{**SETTINGS, "AIRTABLE_SYNC_SOURCE": "copies"}))
        self.assertEqual(str(ctx.exception), "AIRTABLE_SYNC_SOURCE must be 'airtable' or 'middleware' (got 'copies').")

    def test_direct_mode_still_needs_its_settings(self) -> None:
        settings = SimpleNamespace(**{**MW_FULL_SETTINGS, "AIRTABLE_SYNC_SOURCE": "airtable", "RENPHIL_HUB_BASE_ID": None})
        with self.assertRaises(AirtableSyncConfigError) as ctx:
            build_config(settings)
        self.assertIn("RENPHIL_HUB_BASE_ID", str(ctx.exception))

    def test_middleware_mode_needs_only_url_and_key(self) -> None:
        config = build_config(SimpleNamespace(**MW_SETTINGS))  # no base, no Airtable key, no table or field setting
        self.assertEqual(config.source, "middleware")
        self.assertEqual(config.base_id, "")
        self.assertEqual(config.api_key, MW_KEY)  # the runner's scrub uses this key (R7)
        self.assertEqual(config.middleware_url, MW_URL)
        self.assertEqual([t.table_id for t in config.tables], ["clusters", "programs", "users", "program_roles"])
        self.assertNotIn(MW_KEY, repr(config))

    def test_middleware_mode_ignores_the_airtable_key(self) -> None:
        config = build_config(SimpleNamespace(**MW_FULL_SETTINGS))
        self.assertEqual(config.api_key, MW_KEY)
        self.assertEqual(config.base_id, "")

    def test_middleware_mode_names_every_missing_setting(self) -> None:
        with self.assertRaises(AirtableSyncConfigError) as ctx:
            build_config(SimpleNamespace(AIRTABLE_SYNC_SOURCE="middleware", AIRTABLE_MIDDLEWARE_URL=" ", AIRTABLE_MIDDLEWARE_API_KEY=None))
        self.assertEqual(str(ctx.exception), "Missing setting(s): AIRTABLE_MIDDLEWARE_URL, AIRTABLE_MIDDLEWARE_API_KEY")

    def test_https_rule(self) -> None:
        ok = {
            "https://mw.example.test/": "https://mw.example.test",
            "https://mw.example.test/api": "https://mw.example.test/api",
            "http://localhost:8099": "http://localhost:8099",
            "http://127.0.0.1:8099/": "http://127.0.0.1:8099",
        }
        for raw, expected in ok.items():
            self.assertEqual(mw_config(AIRTABLE_MIDDLEWARE_URL=raw).middleware_url, expected, raw)
        for raw in ("http://mw.example.test", "ftp://mw.example.test", "mw.example.test", "https://", "http://localhost.evil.test"):
            with self.assertRaises(AirtableSyncConfigError, msg=raw) as ctx:
                mw_config(AIRTABLE_MIDDLEWARE_URL=raw)
            self.assertEqual(
                str(ctx.exception),
                "AIRTABLE_MIDDLEWARE_URL must start with https:// (http:// is allowed only for localhost).",
            )

    def test_the_url_is_an_address_only(self) -> None:
        secret = "s3cretTOKEN"
        for raw in (
            f"https://mw.example.test/api?token={secret}",
            f"https://user:{secret}@mw.example.test",
            f"https://{secret}@mw.example.test/api",
            f"https://mw.example.test/api#{secret}",
            "https://mw.example.test/api?",
            "https://mw.example.test/#",
            "https://@mw.example.test",
            f"http://user:{secret}@localhost:8099",
        ):
            with self.assertRaises(AirtableSyncConfigError, msg=raw) as ctx:
                mw_config(AIRTABLE_MIDDLEWARE_URL=raw)
            self.assertEqual(
                str(ctx.exception),
                "AIRTABLE_MIDDLEWARE_URL must be the address only: no user name or password, no query (?...) and no "
                "fragment (#...). The key goes in AIRTABLE_MIDDLEWARE_API_KEY.",
            )
            self.assertNotIn(secret, str(ctx.exception))
            self.assertEqual(runs_service._config_error(SimpleNamespace(**{**MW_SETTINGS, "AIRTABLE_MIDDLEWARE_URL": raw})), str(ctx.exception))

    def test_config_error_follows_the_source(self) -> None:
        self.assertIsNone(runs_service._config_error(SimpleNamespace(**MW_SETTINGS)))
        self.assertEqual(
            runs_service._config_error(SimpleNamespace(AIRTABLE_SYNC_SOURCE="middleware", AIRTABLE_MIDDLEWARE_URL=MW_URL)),
            "Missing setting(s): AIRTABLE_MIDDLEWARE_API_KEY",
        )
        self.assertIsNone(runs_service._config_error(SimpleNamespace(**SETTINGS)))
        self.assertIn(
            "AIRTABLE_SYNC_CLUSTERS_TABLE",
            runs_service._config_error(SimpleNamespace(**{**SETTINGS, "AIRTABLE_SYNC_CLUSTERS_TABLE": None})),
        )

    def test_constant_matches_the_documented_lists(self) -> None:
        for entity, names in MIDDLEWARE_FIELDS.items():
            self.assertLessEqual(set(names.values()), MIDDLEWARE_DOCUMENTED_FIELDS[entity], entity)
        # The reader's 26 Users fields are the 26 the middleware lists.
        self.assertEqual(set(MIDDLEWARE_FIELDS["users"].values()), MIDDLEWARE_DOCUMENTED_FIELDS["users"])
        # Every TableSpec field but the derived is_fellow has a middleware name.
        for spec in airtable_reader.TABLE_SPECS:
            for f in (*spec.required, *spec.optional):
                if f.name != "is_fellow":
                    self.assertIn(f.name, MIDDLEWARE_FIELDS[spec.entity], (spec.entity, f.name))

    def test_fields_are_keys_and_every_key_has_a_label(self) -> None:
        # Keys, never Airtable field names (owner, 2026-12-17): lower-case
        # snake_case, and none is a label (an Airtable name).
        labels = set(MIDDLEWARE_FIELD_LABELS.values())
        for entity, documented in MIDDLEWARE_DOCUMENTED_FIELDS.items():
            for key in documented:
                self.assertRegex(key, r"^[a-z][a-z0-9_]*$", (entity, key))
                self.assertNotIn(key, labels, (entity, key))
                self.assertIn(key, MIDDLEWARE_FIELD_LABELS, (entity, key))
        # Exactly the four keys that differ from the Hub's own names.
        differ = {
            (entity, logical, key)
            for entity, fields in MIDDLEWARE_FIELDS.items()
            for logical, key in fields.items()
            if logical != key
        }
        self.assertEqual(differ, {
            ("programs", "cluster_record_ids", "cluster_record_id"),
            ("programs", "cluster_links", "program_cluster"),
            ("users", "birthday_shoutout_opt_out", "birthday_shout_out_opt_out"),
            ("program_roles", "program_record_id", "original_program_record_id"),
        })
        self.assertEqual(airtable_reader.middleware_field_label("work_email"), "Work Email")
        self.assertEqual(airtable_reader.middleware_field_label("unknown_key"), "unknown_key")

    def test_cluster_links_is_optional_only_in_middleware_mode(self) -> None:
        programs = mw_config().table("programs")
        self.assertNotIn("cluster_links", programs.required)
        self.assertEqual(programs.optional["cluster_links"], "program_cluster")
        direct = build_config(SimpleNamespace(**SETTINGS)).table("programs")
        self.assertIn("cluster_links", direct.required)


# ---------------------------------------------------------
# The HTTP client
# ---------------------------------------------------------


class ClientCase(unittest.TestCase):
    path = "/users"

    def client(self, *replies):
        self.adapter = FakeAdapter({self.path: list(replies)})
        self.sleeps: list[float] = []
        return mw.MiddlewareClient(MW_URL, MW_KEY, session=session_with(self.adapter), sleep=self.sleeps.append)

    def fails(self, *replies, fields=("name", "work_email")) -> str:
        client = self.client(*replies)
        with self.assertLogs("app.services.airtable_sync.middleware_source", "WARNING") as logs:
            with self.assertRaises(AirtableReadError) as ctx:
                client.get_records(self.path, list(fields), "Users")
        message = str(ctx.exception)
        self.assertNotIn(MW_KEY, message)
        self.assertNotIn(MW_URL, message)
        self.assertNotIn(MW_KEY, "\n".join(logs.output))
        return message


class TestHttpClient(ClientCase):
    def test_200_returns_the_records(self) -> None:
        client = self.client(Reply(200, records(("recU1", {"name": "Ada"}), ("recU2", {}))))
        got = client.get_records("/users", ["name", "work_email"], "Users")
        self.assertEqual(got, [{"id": "recU1", "fields": {"name": "Ada"}}, {"id": "recU2", "fields": {}}])
        request, kwargs = self.adapter.sent[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url, "https://mw.example.test/users?fields=name&fields=work_email")
        self.assertEqual(request.headers["X-API-Key"], MW_KEY)
        self.assertEqual(kwargs["timeout"], (10, 120))
        self.assertEqual(self.sleeps, [])

    def test_429_then_200_waits_30_seconds(self) -> None:
        client = self.client(Reply(429), Reply(200, records(("recU1", {}))))
        self.assertEqual(len(client.get_records("/users", ["name"], "Users")), 1)
        self.assertEqual(self.sleeps, [30])
        self.assertEqual(len(self.adapter.sent), 2)

    def test_429_four_times_fails_after_three_retries(self) -> None:
        message = self.fails(Reply(429))
        self.assertEqual(message, "The middleware was still rate limited (HTTP 429) after 3 retries while reading /users.")
        self.assertEqual(self.sleeps, [30, 30, 30])
        self.assertEqual(len(self.adapter.sent), 4)

    def test_502_503_504_then_200(self) -> None:
        for status in (502, 503, 504):
            client = self.client(Reply(status), Reply(200, records(("recU1", {}))))
            self.assertEqual(len(client.get_records("/users", ["name"], "Users")), 1, status)
            self.assertEqual(self.sleeps, [5], status)

    def test_5xx_four_times_fails_with_backoff(self) -> None:
        for status in (502, 503, 504):
            message = self.fails(Reply(status))
            self.assertEqual(message, f"The middleware answered HTTP {status} while reading /users, still after 3 retries.")
            self.assertEqual(self.sleeps, [5, 15, 45])
            self.assertEqual(len(self.adapter.sent), 4)

    def test_connection_error_then_200(self) -> None:
        client = self.client(requests.exceptions.ConnectionError("refused"), Reply(200, records(("recU1", {}))))
        self.assertEqual(len(client.get_records("/users", ["name"], "Users")), 1)
        self.assertEqual(self.sleeps, [5])

    def test_connection_error_four_times_fails_and_never_logs_the_key(self) -> None:
        # An exception whose text carries the key: the log line is scrubbed.
        message = self.fails(requests.exceptions.ConnectionError(f"boom X-API-Key={MW_KEY}"))
        self.assertEqual(message, "Could not reach the middleware (ConnectionError) while reading /users, after 3 retries.")
        self.assertEqual(self.sleeps, [5, 15, 45])

    def test_connect_timeout_is_retried(self) -> None:
        client = self.client(requests.exceptions.ConnectTimeout("slow"), Reply(200, records(("recU1", {}))))
        client.get_records("/users", ["name"], "Users")
        self.assertEqual(self.sleeps, [5])

    def test_read_timeout_fails_at_once(self) -> None:
        message = self.fails(requests.exceptions.ReadTimeout("120 s"))
        self.assertEqual(message, "Could not reach the middleware (ReadTimeout) while reading /users.")
        self.assertEqual((self.sleeps, len(self.adapter.sent)), ([], 1))

    def test_401_fails_at_once(self) -> None:
        self.assertEqual(self.fails(Reply(401)), "The middleware refused the Hub's API key (HTTP 401) while reading /users.")
        self.assertEqual((self.sleeps, len(self.adapter.sent)), ([], 1))

    def test_403_fields_not_allowed_names_the_asked_fields(self) -> None:
        body = {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": ["work_email", "Budget", MW_KEY]}}
        message = self.fails(Reply(403, body))
        self.assertEqual(
            message,
            "Middleware field(s) not allowed: 'Work Email' in Users (/users answered 403). The field may have been "
            "deleted in Airtable or removed from the middleware's list.",
        )
        self.assertNotIn("Budget", message)  # only names the Hub asked for reach the message

    def test_403_fields_not_allowed_carries_the_refused_fields(self) -> None:
        body = {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": ["work_email", "Budget"]}}
        client = self.client(Reply(403, body))
        with self.assertRaises(FieldsNotAllowedError) as ctx:
            client.get_records("/users", ["name", "work_email"], "Users")
        self.assertEqual(ctx.exception.fields, ["work_email"])
        # Any other 403 is a plain read error: nothing to retry without.
        client = self.client(Reply(403, {"detail": {"records": ["recX"]}}))
        with self.assertRaises(AirtableReadError) as ctx:
            client.get_records("/users", ["name"], "Users")
        self.assertNotIsInstance(ctx.exception, FieldsNotAllowedError)

    def test_other_403_is_generic(self) -> None:
        for body in ({"detail": {"records": ["recX"]}}, {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": ["Budget"]}}):
            self.assertEqual(self.fails(Reply(403, body)), "The middleware answered HTTP 403 while reading /users.")
        self.assertEqual(self.fails(Reply(403, raw=b"<html>no</html>")), "The middleware answered HTTP 403 while reading /users.")

    def test_404_and_405_fail_at_once(self) -> None:
        self.assertEqual(
            self.fails(Reply(404)),
            "The middleware answered HTTP 404 for /users. Check AIRTABLE_MIDDLEWARE_URL, or the middleware's paths may have changed.",
        )
        self.assertEqual(self.fails(Reply(405)), "The middleware does not allow GET on /users (HTTP 405). Its contract may have changed.")
        self.assertEqual(len(self.adapter.sent), 1)

    def test_other_statuses_fail_at_once(self) -> None:
        for status in (422, 500, 201, 418):
            self.assertEqual(self.fails(Reply(status)), f"The middleware answered HTTP {status} while reading /users.")
            self.assertEqual((self.sleeps, len(self.adapter.sent)), ([], 1), status)

    def test_redirects_are_not_followed(self) -> None:
        for status in (301, 302, 307, 308):
            message = self.fails(Reply(status, headers={"Location": "https://evil.example.test/steal"}))
            self.assertEqual(
                message,
                f"The middleware answered with a redirect (HTTP {status}) for /users. Redirects are not followed. "
                "Check AIRTABLE_MIDDLEWARE_URL.",
            )
            # requests' own redirect logic ran and sent nothing on: the key
            # never left for the other host.
            self.assertEqual([r.url for r, _ in self.adapter.sent], ["https://mw.example.test/users?fields=name&fields=work_email"])

    def test_malformed_200_bodies(self) -> None:
        cases = {
            b"not json": "The middleware's answer for /users was not valid JSON.",
            b"{}": "The middleware's answer for /users had no records list.",
            b"[]": "The middleware's answer for /users had no records list.",
            b'{"records": {"id": "recA"}}': "The middleware's answer for /users had no records list.",
            b'{"records": [{"fields": {}}]}': "The middleware's answer for /users held a record without an id or fields.",
            b'{"records": [{"id": "recA"}]}': "The middleware's answer for /users held a record without an id or fields.",
            b'{"records": [{"id": "", "fields": {}}]}': "The middleware's answer for /users held a record without an id or fields.",
            b'{"records": [{"id": "recA", "fields": []}]}': "The middleware's answer for /users held a record without an id or fields.",
            b'{"records": ["recA"]}': "The middleware's answer for /users held a record without an id or fields.",
        }
        for raw, expected in cases.items():
            client = self.client(Reply(200, raw=raw))
            with self.assertRaises(AirtableReadError, msg=raw) as ctx:
                client.get_records("/users", ["name"], "Users")
            self.assertEqual(str(ctx.exception), expected, raw)


# ---------------------------------------------------------
# MiddlewareSource + read_snapshot
# ---------------------------------------------------------


def mw_script(tables: dict | None = None) -> dict:
    tables = tables or mw_tables()
    return {airtable_reader.MIDDLEWARE_PATHS[e]: [Reply(200, records(*recs))] for e, recs in tables.items()}


class TestMiddlewareSource(unittest.TestCase):
    def read(self, tables: dict | None = None):
        self.adapter = FakeAdapter(mw_script(tables))
        config = mw_config()
        source = mw.MiddlewareSource(config, session=session_with(self.adapter), sleep=lambda _s: None)
        return read_snapshot(source, config)

    def test_paths_and_only_the_configured_fields(self) -> None:
        self.read()
        asked = {}
        for request, _ in self.adapter.sent:
            parts = requests.utils.urlparse(request.url)
            asked[parts.path] = parse_qs(parts.query)["fields"]
        self.assertEqual(list(asked), ["/clusters", "/programs", "/users", "/program-roles"])
        for entity, path in airtable_reader.MIDDLEWARE_PATHS.items():
            self.assertEqual(sorted(asked[path]), sorted(MIDDLEWARE_FIELDS[entity].values()), entity)
        # Never a field outside the Hub's list (e.g. "origin", "program", the Program Roles "record_id").
        self.assertNotIn("origin", asked["/clusters"])
        self.assertNotIn("program", asked["/program-roles"])
        self.assertNotIn("record_id", asked["/program-roles"])

    def test_field_names_is_the_documented_list(self) -> None:
        source = mw.MiddlewareSource(mw_config())
        self.assertEqual(source.field_names("users"), set(MIDDLEWARE_DOCUMENTED_FIELDS["users"]))

    def test_the_record_shape_the_reader_expects_with_array_ids(self) -> None:
        snap = self.read()
        self.assertEqual(snap.summary()["users"], 2)
        self.assertEqual([c.record_id for c in snap.clusters], ["recCL1", "recCL2"])
        p2 = snap.programs[1]
        self.assertEqual(p2.api_id, "recP2")
        # Arrays (MW17), for each of the three record-id fields (plan §3.4).
        self.assertEqual(p2.fields["cluster_record_ids"], ["recCL2", "recCL1"])
        self.assertEqual(snap.programs[0].fields["cluster_record_ids"], ["recCL1"])
        self.assertEqual(snap.program_roles[0].fields["employee_record_id"], "recU1")
        self.assertEqual(snap.program_roles[0].fields["program_record_id"], "recP1")
        self.assertEqual(p2.fields["cluster_links"], ["recCL2"])
        ada = snap.users[0]
        self.assertEqual((ada.fields["work_email"], ada.fields["alias_email"], ada.fields["bio"]), ("ada@renphil.org", "ada.l@renphil.org", "Hi"))
        self.assertIsNone(ada.fields["department"])  # absent cell, read: blank
        self.assertNotIn("is_fellow", ada.fields)  # derived from Employment Type, never asked

    # A field the middleware refuses (403 FIELDS_NOT_ALLOWED), e.g. one
    # no longer mapped by the middleware: optional ones are left out and the table read again.

    def refusing(self, *replies):
        script = mw_script()
        script["/users"] = [*replies, *script["/users"]]
        self.adapter = FakeAdapter(script)
        config = mw_config()
        return mw.MiddlewareSource(config, session=session_with(self.adapter), sleep=lambda _s: None), config

    def asked(self, path: str) -> list[list[str]]:
        return [
            parse_qs(requests.utils.urlparse(r.url).query)["fields"]
            for r, _ in self.adapter.sent
            if requests.utils.urlparse(r.url).path == path
        ]

    @staticmethod
    def refusal(*fields) -> Reply:
        return Reply(403, {"detail": {"error": "FIELDS_NOT_ALLOWED", "fields": list(fields)}})

    def test_refused_optional_fields_are_left_out_and_reported(self) -> None:
        source, config = self.refusing(self.refusal("bio", "dob"))
        with self.assertLogs("app.services.airtable_sync.middleware_source", "WARNING"):
            snap = read_snapshot(source, config)
        first, second = self.asked("/users")
        self.assertIn("bio", first)
        self.assertEqual(sorted(second), sorted(set(first) - {"bio", "dob"}))
        self.assertEqual(len(snap.users), 2)
        self.assertNotIn("bio", snap.users[0].fields)  # the HR merge sees MISSING, never "blanked"
        self.assertNotIn("dob", snap.users[0].fields)
        self.assertEqual(snap.users[0].fields["work_email"], "ada@renphil.org")
        self.assertIn("'Bio' in Users (not allowed by the middleware)", snap.optional_fields_missing)
        self.assertIn("'DOB' in Users (not allowed by the middleware)", snap.optional_fields_missing)
        # Reported once: not also as "empty in every record".
        self.assertNotIn("'Bio' in Users (empty in every record)", snap.optional_fields_missing)
        self.assertEqual(len(self.asked("/program-roles")), 1)  # the run went on

    def test_a_refused_required_field_fails_without_a_second_read(self) -> None:
        for refused in (("work_email",), ("bio", "work_email")):
            source, config = self.refusing(self.refusal(*refused))
            with self.assertLogs("app.services.airtable_sync.middleware_source", "WARNING"):
                with self.assertRaises(FieldsNotAllowedError) as ctx:
                    read_snapshot(source, config)
            self.assertIn("'Work Email'", str(ctx.exception))
            self.assertIn("in Users (/users answered 403)", str(ctx.exception))
            self.assertEqual(len(self.asked("/users")), 1, refused)
            self.assertEqual(self.asked("/program-roles"), [], refused)

    def test_a_second_refusal_fails(self) -> None:
        source, config = self.refusing(self.refusal("bio"), self.refusal("dob"))
        with self.assertLogs("app.services.airtable_sync.middleware_source", "WARNING"):
            with self.assertRaises(FieldsNotAllowedError):
                read_snapshot(source, config)
        self.assertEqual(len(self.asked("/users")), 2)

    def test_a_single_id_as_text_reads_the_same(self) -> None:
        tables = mw_tables()
        tables["program_roles"][0] = ("recR1", {"employee_record_id": "recU1", "original_program_record_id": "recP1", "designation": "Member"})
        tables["programs"][0][1]["cluster_record_id"] = "recCL1"
        snap = self.read(tables)
        self.assertEqual(snap.program_roles[0].fields["employee_record_id"], "recU1")
        self.assertEqual(snap.programs[0].fields["cluster_record_ids"], ["recCL1"])


# ---------------------------------------------------------
# Snapshot guards (plan §3.9)
# ---------------------------------------------------------


class TestGuards(unittest.TestCase):
    def test_required_field_empty_in_every_record_fails(self) -> None:
        tables = mw_tables()
        for _, fields in tables["users"]:
            fields.pop("work_email")
        tables["users"][0][1]["name"] = None  # null and blank count as empty too
        tables["users"][1][1]["name"] = "  "
        with self.assertRaises(AirtableReadError) as ctx:
            read_snapshot(entity_source(tables), mw_config())
        self.assertEqual(
            str(ctx.exception),
            "'Name' came back empty in all 2 Users records. " + GONE + " "
            "'Work Email' came back empty in all 2 Users records. " + GONE,
        )

    def test_alias_email_empty_everywhere_is_not_read_not_a_failure(self) -> None:
        # Owner, 2026-12-17 (F2): most people have no alias, so nobody having
        # one is real. The run goes on; the HR merge skips the field, so no
        # Hub alias is cleared.
        tables = mw_tables()
        tables["users"][0][1]["alias_email"] = None
        tables["users"][1][1]["alias_email"] = "  "
        snap = read_snapshot(entity_source(tables), mw_config())
        self.assertNotIn("alias_email", snap.users[0].fields)
        self.assertIn("'Alias Email' in Users (empty in every record)", snap.optional_fields_missing)
        from app.services.airtable_sync import hr_fields

        alias = next(f for f in hr_fields.HR_FIELDS if f.name == "alias_email")
        self.assertIs(hr_fields.airtable_value(alias, snap.users[0].fields), hr_fields.MISSING)

    def test_alias_email_is_optional_only_in_middleware_mode(self) -> None:
        users = mw_config().table("users")
        self.assertNotIn("alias_email", users.required)
        self.assertEqual(users.optional["alias_email"], "alias_email")
        self.assertIn("alias_email", build_config(SimpleNamespace(**SETTINGS)).table("users").required)

    def test_an_empty_list_counts_as_empty(self) -> None:
        tables = mw_tables()
        for _, fields in tables["program_roles"]:
            fields["employee_record_id"] = []
        with self.assertRaises(AirtableReadError) as ctx:
            read_snapshot(entity_source(tables), mw_config())
        self.assertEqual(
            str(ctx.exception),
            "'Employee Record ID' came back empty in all 2 Program Roles records. " + GONE,
        )

    def test_a_field_the_middleware_does_not_list_fails_before_any_read(self) -> None:
        source = entity_source()
        listed = source.field_names
        source.field_names = lambda entity: listed(entity) - ({"work_email"} if entity == "users" else set())
        with self.assertRaises(AirtableReadError) as ctx:
            read_snapshot(source, mw_config())
        self.assertEqual(
            str(ctx.exception), "MIDDLEWARE_FIELDS names key(s) the middleware does not list: 'work_email' in Users."
        )
        self.assertNotIn("records", [what for what, _ in source.calls])

    def test_required_field_held_by_one_record_is_fine(self) -> None:
        tables = mw_tables()
        tables["users"][0][1].pop("work_email")
        snap = read_snapshot(entity_source(tables), mw_config())
        self.assertIsNone(snap.users[0].fields["work_email"])

    def test_optional_field_empty_everywhere_is_not_read(self) -> None:
        tables = mw_tables()
        tables["users"][0][1].pop("bio")
        snap = read_snapshot(entity_source(tables), mw_config())
        self.assertNotIn("bio", snap.users[0].fields)  # the HR merge sees MISSING, never "blanked"
        self.assertIn("department", snap.users[0].fields)  # held by Bob: read
        self.assertIn("'Bio' in Users (empty in every record)", snap.optional_fields_missing)
        self.assertIn("'DOB' in Users (empty in every record)", snap.optional_fields_missing)
        from app.services.airtable_sync import hr_fields

        bio = next(f for f in hr_fields.HR_FIELDS if f.name == "bio")
        self.assertIs(hr_fields.airtable_value(bio, snap.users[0].fields), hr_fields.MISSING)

    def test_cluster_links_empty_everywhere_is_not_read(self) -> None:
        tables = mw_tables()
        for _, fields in tables["programs"]:
            fields.pop("program_cluster")
        snap = read_snapshot(entity_source(tables), mw_config())
        self.assertNotIn("cluster_links", snap.programs[0].fields)
        self.assertIn("'Program Cluster' in Public incl. Finance Dashboard (empty in every record)", snap.optional_fields_missing)

    def test_an_empty_table_is_left_to_the_row_count_guard(self) -> None:
        tables = mw_tables()
        tables["clusters"] = []
        snap = read_snapshot(entity_source(tables), mw_config())
        self.assertEqual(snap.clusters, [])

    def test_direct_mode_has_no_record_guards(self) -> None:
        # phase 2's tables: "Alias Email" is absent from every Users record.
        snap = read_snapshot(FakeSource(airtable_tables()), build_config(SimpleNamespace(**SETTINGS)))
        self.assertIsNone(snap.users[0].fields["alias_email"])
        self.assertIn("department", snap.users[0].fields)

    def test_designations_are_deduped_ignoring_case(self) -> None:
        roles = [SnapshotRecord(f"recR{i}", {"designation": d}) for i, d in enumerate(["Member", " member ", "Advisor", None, "  "])]
        snap = Snapshot(clusters=[], programs=[], users=[], program_roles=roles)
        self.assertEqual(snap.designations(), ["Advisor", "Member"])

    def test_row_counts(self) -> None:
        def snap(**counts):
            rec = SnapshotRecord("recX", {})
            return Snapshot(**{e: [rec] * counts.get(e, 4) for e in ("clusters", "programs", "users", "program_roles")})

        last = {"clusters": 4, "programs": 4, "users": 412, "program_roles": 4, "optional_fields_missing": []}
        self.assertEqual(check_row_counts(snap(users=206), last), {})  # exactly half passes
        with self.assertRaises(RowDropError):
            check_row_counts(snap(users=205), last)  # one under half fails
        with self.assertRaises(RowDropError) as ctx:
            check_row_counts(snap(users=3), last)
        self.assertEqual(str(ctx.exception), "Users returned 3 records, the last successful run read 412.")
        self.assertEqual(ctx.exception.drops, {"users": {"read": 3, "last": 412}})
        with self.assertRaises(RowDropError) as ctx:
            check_row_counts(snap(users=0, clusters=1), last)
        self.assertEqual(
            str(ctx.exception),
            "Cluster returned 1 records, the last successful run read 4. The Users table came back with no records.",
        )
        # No earlier run: only an empty table fails.
        self.assertEqual(check_row_counts(snap(users=1), None), {})
        with self.assertRaises(RowDropError):
            check_row_counts(snap(program_roles=0), None)
        # The admin's override: the drop the failed run showed is reported,
        # not raised; so is a smaller drop of the same table.
        shown = {"users": {"read": 3, "last": 412}}
        self.assertEqual(check_row_counts(snap(users=3), last, accepted=shown), shown)
        self.assertEqual(check_row_counts(snap(users=5), last, accepted=shown), {"users": {"read": 5, "last": 412}})
        # Nothing wider: fewer rows than shown, or another table, still fails.
        with self.assertRaises(RowDropError) as ctx:
            check_row_counts(snap(users=2), last, accepted=shown)
        self.assertEqual(ctx.exception.drops, {"users": {"read": 2, "last": 412}})
        with self.assertRaises(RowDropError):
            check_row_counts(snap(users=3, clusters=1), last, accepted=shown)
        for junk in ({}, {"users": None}, {"users": {"read": "3"}}, {"users": {"read": True}}):
            with self.assertRaises(RowDropError, msg=junk):
                check_row_counts(snap(users=3), last, accepted=junk)


# ---------------------------------------------------------
# Runs
# ---------------------------------------------------------


class MiddlewareRunCase(SyncFixture):
    def setUp(self) -> None:
        super().setUp()
        self.settings = SimpleNamespace(**MW_FULL_SETTINGS)
        self.source = entity_source()

    def run_once(self, **kw) -> object:
        response = self.start(**kw)
        self.assertEqual(response.status_code, 202, response.text)
        return self.run_row(response.json()["data"]["run_id"])

    def logs(self, run_id: int, action: str) -> list[AirtableSyncLogV2]:
        self.db.expire_all()
        return self.db.query(AirtableSyncLogV2).filter_by(run_id=run_id, action=action).all()


class TestRuns(MiddlewareRunCase):
    def test_source_is_recorded_on_success(self) -> None:
        run = self.run_once()
        self.assertEqual(run.status, "succeeded", run.error)
        self.assertEqual(run.summary["source"], "middleware")
        self.assertEqual(run.summary["designations"], ["Member", "Program Lead"])
        self.settings = SimpleNamespace(**SETTINGS)
        self.source = FakeSource(airtable_tables())
        run = self.run_once(preview=True)
        self.assertEqual((run.status, run.summary["source"]), ("succeeded", "airtable"))

    def test_source_is_recorded_on_failure_and_the_middleware_key_is_scrubbed(self) -> None:
        class Failing:
            def field_names(self, table_id):
                return set(MIDDLEWARE_DOCUMENTED_FIELDS[table_id])

            def records(self, table_id, field_names):
                raise AirtableReadError(f"boom {MW_KEY}")

        self.source = Failing()
        run = self.run_once()
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.summary["source"], "middleware")
        self.assertEqual(run.error, "boom ***")

    def test_runs_read_through_make_source_by_default(self) -> None:
        self.assertIsInstance(airtable_reader.make_source(mw_config()), mw.MiddlewareSource)
        self.assertIsInstance(
            airtable_reader.make_source(build_config(SimpleNamespace(**SETTINGS))), airtable_reader.PyairtableSource
        )

    def test_invalid_source_records_no_source(self) -> None:
        self.settings = SimpleNamespace(**{**MW_FULL_SETTINGS, "AIRTABLE_SYNC_SOURCE": "copies"})
        run = self.run_once()
        self.assertEqual(run.status, "failed")
        self.assertNotIn("source", run.summary)
        self.assertEqual(run.error, "AIRTABLE_SYNC_SOURCE must be 'airtable' or 'middleware' (got 'copies').")

    def test_required_field_guard_fails_before_any_write(self) -> None:
        tables = mw_tables()
        for _, fields in tables["program_roles"]:
            fields.pop("designation")
        self.source = entity_source(tables)
        before = self.hub_counts()
        run = self.run_once()
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error, "'Designation' came back empty in all 2 Program Roles records. " + GONE)
        self.assertEqual(run.summary["steps"], {})
        self.assertEqual(self.hub_counts(), before)

    def test_mismatch_log_runs_when_the_link_is_read(self) -> None:
        run = self.run_once(steps=("clusters", "programs"))
        self.assertEqual(run.status, "succeeded", run.error)
        rows = self.logs(run.id, "cluster_mismatch")
        self.assertEqual([r.airtable_record_id for r in rows], ["recP2"])

    def test_mismatch_log_is_skipped_when_the_link_is_not_read(self) -> None:
        tables = mw_tables()
        for _, fields in tables["programs"]:
            fields.pop("program_cluster")
        self.source = entity_source(tables)
        run = self.run_once(steps=("clusters", "programs"))
        self.assertEqual(run.status, "succeeded", run.error)
        self.assertEqual(self.logs(run.id, "cluster_mismatch"), [])
        self.assertIn("'Program Cluster' in Public incl. Finance Dashboard (empty in every record)", run.summary["read"]["optional_fields_missing"])

    def test_a_row_with_several_record_ids_is_skipped_and_logged(self) -> None:
        tables = mw_tables()
        tables["program_roles"].append(
            ("recR3", {"employee_record_id": ["recU1", "recU2"], "original_program_record_id": ["recP1"], "designation": "Member"})
        )
        tables["program_roles"].append(
            ("recR4", {"employee_record_id": ["recU2"], "original_program_record_id": ["recP1", "recP2"], "designation": "Member"})
        )
        self.source = entity_source(tables)
        run = self.run_once(preview=True)
        self.assertEqual(run.status, "succeeded", run.error)
        self.assertEqual(run.summary["steps"]["program_roles"]["skipped_multiple_record_ids"], 2)
        rows = sorted(self.logs(run.id, "skipped_multiple_record_ids"), key=lambda r: r.new_value)
        self.assertEqual([(r.field, r.new_value, r.airtable_record_id) for r in rows], [
            ("employee_record_id", "recR3", None),
            ("program_record_id", "recR4", None),
        ])

    def test_several_record_ids_in_direct_mode_too(self) -> None:
        self.settings = SimpleNamespace(**SETTINGS)
        tables = airtable_tables()
        tables[T_ROLES]["records"].append(
            {"id": "recAPIr9", "fields": {"Employee Record ID": "recU1, recU2", "Original Program Record ID": "recP1", "Designation": "Member"}}
        )
        self.source = FakeSource(tables)
        run = self.run_once(preview=True)
        self.assertEqual(run.summary["steps"]["program_roles"]["skipped_multiple_record_ids"], 1)


class TestRowDropRuns(MiddlewareRunCase):
    def test_a_drop_fails_then_the_admin_accepts_it(self) -> None:
        first = self.run_once(preview=True)  # a succeeded preview counts as the last read
        self.assertEqual(first.status, "succeeded", first.error)
        tables = mw_tables()
        tables["users"] = tables["users"][:0]
        self.source = entity_source(tables)
        before = self.hub_counts()
        failed = self.run_once()
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.error, "The Users table came back with no records.")
        self.assertEqual(failed.summary["row_drop"], {"users": {"read": 0, "last": 2}})
        self.assertEqual(failed.summary["steps"], {})
        self.assertEqual(self.hub_counts(), before)

        tables = mw_tables()
        tables["users"] = tables["users"][:1]  # 1 of the last 2: exactly half passes
        self.source = entity_source(tables)
        self.assertEqual(self.run_once(preview=True).status, "succeeded")

        tables["program_roles"] = []
        self.source = entity_source(tables)
        failed = self.run_once(preview=True)
        self.assertEqual(failed.summary["row_drop"], {"program_roles": {"read": 0, "last": 2}})
        run = self.accept(failed.id)
        self.assertEqual(run.status, "succeeded", run.error)
        self.assertEqual(run.summary["row_drop_accepted"], {"program_roles": {"read": 0, "last": 2}})

    def accept(self, run_id, *, preview: bool = True, expect: int = 202):
        response = self.client.post(
            "/v2/airtable-sync/runs",
            json={"steps": ["clusters", "programs", "users", "program_roles"], "preview": preview, "accept_row_drop_run_id": run_id},
            headers=self.admin,
        )
        self.assertEqual(response.status_code, expect, response.text)
        if expect != 202:
            return response.json()["detail"]
        return self.run_row(response.json()["data"]["run_id"])

    def dropped(self, **keep) -> None:
        """Point the source at tables cut down to `keep[entity]` rows."""
        tables = mw_tables()
        for entity, n in keep.items():
            tables[entity] = tables[entity][:n]
        self.source = entity_source(tables)

    def test_an_accepted_preview_does_not_disarm_the_guard(self) -> None:
        self.assertEqual(self.run_once(preview=True).status, "succeeded")
        self.dropped(users=0)
        failed = self.run_once(preview=True)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(self.accept(failed.id).status, "succeeded")
        # The accepted preview is not the reference: the next run (an import,
        # the schedule's included) is still stopped, against the 2 users.
        again = self.run_once(preview=True)
        self.assertEqual(again.status, "failed")
        self.assertEqual(again.summary["row_drop"], {"users": {"read": 0, "last": 2}})

    def test_an_accepted_import_becomes_the_reference(self) -> None:
        t = datetime.now(timezone.utc)
        self.add_run(status="succeeded", summary={"read": {"users": 412}}, started=t - timedelta(hours=3))
        self.add_run(
            status="succeeded",
            trigger="manual",
            summary={"read": {"users": 3}, "row_drop_accepted": {"users": {"read": 3, "last": 412}}},
            started=t - timedelta(hours=2),
        )
        self.assertEqual(row_count_reference(self.db), {"users": 3})
        self.add_run(
            status="succeeded",
            trigger="preview",
            summary={"read": {"users": 1}, "row_drop_accepted": {"users": {"read": 1, "last": 3}}},
            started=t - timedelta(hours=1),
        )
        self.assertEqual(row_count_reference(self.db), {"users": 3})  # the accepted preview is skipped
        self.assertEqual(last_succeeded_summary(self.db, "read"), {"users": 1})  # only the guard skips it

    def test_the_override_accepts_only_what_the_failed_run_showed(self) -> None:
        t = datetime.now(timezone.utc)
        self.add_run(status="succeeded", summary={"read": {"users": 412, "clusters": 2}}, started=t - timedelta(hours=2))
        # The admin saw 1 of 412 users...
        shown = self.add_run(
            status="failed", summary={"row_drop": {"users": {"read": 1, "last": 412}}}, started=t - timedelta(hours=1)
        )
        # ...but the table is empty now: not what they accepted.
        self.dropped(users=0)
        worse = self.accept(shown.id)
        self.assertEqual(worse.status, "failed")
        self.assertEqual(worse.summary["row_drop"], {"users": {"read": 0, "last": 412}})
        self.assertNotIn("row_drop_accepted", worse.summary)
        # Another table dropping too is not covered either.
        shown = self.add_run(status="failed", summary={"row_drop": {"users": {"read": 0, "last": 412}}})
        self.dropped(users=0, clusters=0)
        self.assertEqual(self.accept(shown.id).status, "failed")
        # The drop as shown (or a smaller one) goes through.
        shown = self.add_run(status="failed", summary={"row_drop": {"users": {"read": 0, "last": 412}}})
        self.dropped(users=1)
        run = self.accept(shown.id)
        self.assertEqual(run.status, "succeeded", run.error)
        self.assertEqual(run.summary["row_drop_accepted"], {"users": {"read": 1, "last": 412}})

    def test_only_the_latest_run_can_be_accepted(self) -> None:
        t = datetime.now(timezone.utc)
        old = self.add_run(
            status="failed", summary={"row_drop": {"users": {"read": 0, "last": 2}}}, started=t - timedelta(hours=2)
        )
        newer = self.add_run(status="succeeded", summary={"read": {"users": 2}}, started=t - timedelta(hours=1))
        before = self.db.query(AirtableSyncRunV2).count()
        detail = self.accept(old.id, expect=409)
        self.assertEqual((detail["code"], detail["latest_run_id"]), ("row_drop_not_latest", newer.id))
        self.assertEqual(
            detail["message"], f"Run {old.id} is no longer the latest run. Open the latest run and decide from what it read."
        )
        # Not a run the guard failed, or no such run.
        for run_id in (newer.id, 999999):
            detail = self.accept(run_id, expect=409)
            self.assertEqual(detail["code"], "row_drop_not_found")
            self.assertEqual(
                detail["message"], f"Run {run_id} was not stopped by the row count check, so it has no drop to accept."
            )
        other = self.add_run(status="failed", summary={"steps": {}, "row_drop": {}})
        self.assertEqual(self.accept(other.id, expect=409)["code"], "row_drop_not_found")
        self.db.expire_all()
        self.assertEqual(self.db.query(AirtableSyncRunV2).count(), before + 1)  # no run row was started

    def test_failed_runs_are_not_the_reference(self) -> None:
        self.assertEqual(self.run_once(preview=True).status, "succeeded")
        tables = mw_tables()
        tables["clusters"] = tables["clusters"][:0]
        self.source = entity_source(tables)
        self.assertEqual(self.run_once(preview=True).status, "failed")
        self.source = entity_source()
        self.assertEqual(self.run_once(preview=True).status, "succeeded")

    def test_the_reference_is_the_newest_succeeded_run_that_read(self) -> None:
        t = datetime.now(timezone.utc)
        self.add_run(status="succeeded", summary={"read": {"users": 2}}, started=t - timedelta(hours=3))
        self.add_run(status="succeeded", summary={"preview": True}, started=t - timedelta(hours=2))  # no read
        self.add_run(status="failed", summary={"read": {"users": 400}}, started=t - timedelta(hours=1))
        self.assertEqual(last_succeeded_summary(self.db, "read"), {"users": 2})
        self.assertEqual(self.run_once(preview=True).status, "succeeded")  # 2 users: no drop against 2

    def test_the_flag_is_strict(self) -> None:
        # A text id, zero, and the earlier boolean flag are all refused.
        for body in ({"accept_row_drop_run_id": "7"}, {"accept_row_drop_run_id": 0}, {"accept_row_drop": True}):
            response = self.client.post("/v2/airtable-sync/runs", json={"steps": ["users"], **body}, headers=self.admin)
            self.assertEqual(response.status_code, 422, body)

    def test_scheduled_runs_never_accept(self) -> None:
        started = self.make_runner().start(self.db, steps=["users"], preview=False, trigger="scheduled")
        self.db.rollback()
        self.assertIsNone(started.accepted_row_drop)


# ---------------------------------------------------------
# The mapping screen's Designations (plan §3.5, A-c)
# ---------------------------------------------------------


class TestMappingsPayload(MiddlewareRunCase):
    def mappings(self, source: str = "middleware"):
        with mock.patch.object(airtable_reader, "configured_source", return_value=source), mock.patch.object(
            airtable_reader, "designation_choices", return_value=["Member", "Advisor"]
        ) as direct:
            response = self.client.get("/v2/airtable-sync/mappings", headers=self.admin)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"], direct

    def test_middleware_lists_mapped_and_last_run_designations(self) -> None:
        self.db.add(AirtableDesignationMappingV2(designation="Studio Designate", action="dont_sync", updated_at=datetime.now(timezone.utc)))
        self.db.add(AirtableDesignationMappingV2(designation="member", action="dont_sync", updated_at=datetime.now(timezone.utc)))
        self.db.commit()
        data, direct = self.mappings()
        self.assertEqual(data["designation_choices"], ["member", "Studio Designate"])  # no run yet
        self.assertFalse(data["choices_complete"])
        self.assertIsNone(data["choices_error"])
        direct.assert_not_called()  # never Airtable in middleware mode

        self.assertEqual(self.run_once(preview=True).status, "succeeded")
        data, _ = self.mappings()
        self.assertEqual(data["designation_choices"], ["member", "Program Lead", "Studio Designate"])
        self.assertEqual(data["unmapped_choices"], ["Program Lead"])
        self.assertFalse(data["choices_complete"])

    def test_direct_mode_is_complete(self) -> None:
        data, direct = self.mappings("airtable")
        direct.assert_called_once()
        self.assertEqual(data["designation_choices"], ["Member", "Advisor"])
        self.assertTrue(data["choices_complete"])

    def test_invalid_source_is_a_choices_error(self) -> None:
        with mock.patch.object(
            airtable_reader, "configured_source", side_effect=AirtableSyncConfigError("AIRTABLE_SYNC_SOURCE must be 'airtable' or 'middleware' (got 'x').")
        ):
            data = self.client.get("/v2/airtable-sync/mappings", headers=self.admin).json()["data"]
        self.assertEqual(
            data["choices_error"],
            "Airtable is not configured for the sync: AIRTABLE_SYNC_SOURCE must be 'airtable' or 'middleware' (got 'x').",
        )
        self.assertEqual(data["designation_choices"], [])

    def test_designations_in_use_ignores_failed_runs(self) -> None:
        t = datetime.now(timezone.utc)
        self.add_run(status="succeeded", summary={"designations": ["Advisor", " "]}, started=t - timedelta(hours=2))
        self.add_run(status="failed", summary={"designations": ["Ghost"]}, started=t - timedelta(hours=1))
        self.assertEqual(runs_service.designations_in_use(self.db, ["advisor", "Member"]), ["advisor", "Member"])


if __name__ == "__main__":
    unittest.main()
