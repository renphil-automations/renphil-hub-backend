"""External MCP session visibility: fingerprint, alerts, admin list/revoke.

* Refresh families record a session fingerprint (strict caller address,
  User-Agent, start and last use) on code exchange and on every refresh.
* ``session_fingerprint_changed`` and ``session_replaced`` audit lines.
* ``GET /v2/bot-management/mcp/sessions`` and
  ``POST /v2/bot-management/mcp/sessions/{session_id}/revoke``.
"""

from __future__ import annotations

import json
import logging
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import tests.test_mcp_oauth_hardening as hardening_tests
import tests.test_mcp_oauth_refresh_tokens as refresh_tests
from app.db_v2.database import BaseV2, get_db_v2
from app.db_v2.models.mcp_oauth import McpOAuthRefreshTokenV2
from app.db_v2.models.user import UserV2
from app.dependencies import get_current_hub_user
from app.routers import bot_management
from app.services import mcp_oauth_hardening as hardening
from app.services.mcp_oauth_service import session_is_live
from tests.test_mcp_oauth_rate_limit import CLAUDE_CLIENT, GPT_CLIENT, JWT_SECRET, mcp_settings

AUDIT_LOGGER = hardening_tests.AUDIT_LOGGER
CLAUDE_UA = "Claude-User/1.0 (+https://support.anthropic.com/)"
PEER = "203.0.113.77"
SAME_NETWORK_PEER = "203.0.200.9"  # same /16 as PEER
OTHER_NETWORK_PEER = "198.51.100.23"


class _Harness(hardening_tests._Harness):
    peer = PEER

    def login(self, http, user_agent: str = CLAUDE_UA) -> dict:
        return self._login(http, headers={"User-Agent": user_agent})

    def refresh(self, token: str, *, peer: str | None = None, user_agent: str = CLAUDE_UA):
        if peer is not None:
            self.peer = peer
        response = self.client().post("/mcp/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": token, "client_id": CLAUDE_CLIENT,
        }, headers={"DPoP": self.signer.proof(), "User-Agent": user_agent})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


def _aware(value: datetime | None) -> datetime | None:
    return None if value is None else (value if value.tzinfo else value.replace(tzinfo=timezone.utc))


class FingerprintRecordingTests(_Harness):
    def test_code_exchange_records_the_fingerprint(self):
        self.login(self.client())
        row = self._rows()[0]
        self.assertEqual((row.first_ip, row.last_ip), (PEER, PEER))
        self.assertEqual(row.last_user_agent, CLAUDE_UA)
        self.assertEqual(_aware(row.session_started_at), _aware(row.created_at))
        self.assertEqual(_aware(row.last_used_at), _aware(row.created_at))

    def test_refresh_updates_last_use_and_carries_the_start_forward(self):
        token = self.login(self.client())["refresh_token"]
        with self.assertLogs(AUDIT_LOGGER, level="INFO") as logs:
            self.refresh(token, peer=SAME_NETWORK_PEER)
        old, new = self._rows()
        self.assertEqual(new.family_id, old.family_id)
        self.assertEqual(new.first_ip, PEER)
        self.assertEqual(new.last_ip, SAME_NETWORK_PEER)
        self.assertEqual(new.last_user_agent, CLAUDE_UA)
        self.assertEqual(_aware(new.session_started_at), _aware(old.session_started_at))
        self.assertEqual(_aware(new.last_used_at), _aware(new.created_at))
        self.assertGreaterEqual(_aware(new.last_used_at), _aware(old.last_used_at))
        # Same product, same /16: not a change.
        self.assertNotIn("session_fingerprint_changed", "\n".join(logs.output))

    def test_user_agent_is_cleaned_and_truncated(self):
        token = self.login(self.client(), user_agent="X" * 400)["refresh_token"]
        self.assertEqual(self._rows()[0].last_user_agent, "X" * hardening.MAX_USER_AGENT_CHARS)
        self.refresh(token, user_agent="  Claude-User/2.0\t(beta)  ")
        self.assertEqual(self._rows()[-1].last_user_agent, "Claude-User/2.0(beta)")

    def test_a_family_without_a_fingerprint_is_not_invented_or_reported(self):
        token = self.login(self.client())["refresh_token"]
        row = self._rows()[0]
        row.session_started_at = row.first_ip = row.last_ip = row.last_user_agent = row.last_used_at = None
        self.db.commit()
        with self.assertLogs(AUDIT_LOGGER, level="INFO") as logs:
            self.refresh(token, peer=OTHER_NETWORK_PEER, user_agent="curl/8.0")
        new = self._rows()[-1]
        self.assertIsNone(new.first_ip)
        self.assertIsNone(new.session_started_at)
        self.assertEqual((new.last_ip, new.last_user_agent), (OTHER_NETWORK_PEER, "curl/8.0"))
        self.assertIsNotNone(new.last_used_at)
        self.assertNotIn("session_fingerprint_changed", "\n".join(logs.output))


class FingerprintChangedAuditTests(_Harness):
    def _changed(self, logs) -> list[str]:
        return [record.getMessage() for record in logs.records if "event=session_fingerprint_changed" in record.getMessage()]

    def test_user_agent_product_change_is_a_warning_without_raw_values(self):
        issued = self.login(self.client())
        with self.assertLogs(AUDIT_LOGGER, level="INFO") as logs:
            self.refresh(issued["refresh_token"], user_agent="python-requests/2.31")
        changed = self._changed(logs)
        self.assertEqual(len(changed), 1, logs.output)
        line = changed[0]
        self.assertIn("category=session", line)
        self.assertIn("reason=user_agent ", line)
        self.assertIn("previous_agent=claude-user current_agent=python-requests", line)
        self.assertEqual([r.levelno for r in logs.records if "session_fingerprint_changed" in r.getMessage()], [logging.WARNING])
        for secret in (PEER, refresh_tests.USER_EMAIL, CLAUDE_CLIENT, self._rows()[0].family_id, "+https://support"):
            self.assertNotIn(secret, line)

    def test_moving_to_another_network_is_reported_by_class_not_address(self):
        issued = self.login(self.client())
        with self.assertLogs(AUDIT_LOGGER, level="INFO") as logs:
            self.refresh(issued["refresh_token"], peer=OTHER_NETWORK_PEER)
        changed = self._changed(logs)
        self.assertEqual(len(changed), 1, logs.output)
        self.assertIn("reason=network ", changed[0])
        self.assertRegex(changed[0], r"previous_network=net-[0-9a-f]{16} current_network=net-[0-9a-f]{16}")
        self.assertNotIn(PEER, changed[0])
        self.assertNotIn(OTHER_NETWORK_PEER, changed[0])

    def test_provider_networks_classify_by_provider_or_outside(self):
        anthropic = hardening_tests.ANTHROPIC
        self.configure(MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON=json.dumps({"claude": anthropic, "chatgpt": ["198.51.100.0/24"]}))
        self.peer = "160.79.104.10"
        issued = self.login(self.client())
        # Another Anthropic range: same provider network, no alert.
        with self.assertLogs(AUDIT_LOGGER, level="INFO") as logs:
            rotated = self.refresh(issued["refresh_token"], peer="153.61.208.10")
        self.assertEqual(self._changed(logs), [])
        settings = self.settings
        self.assertEqual(hardening.network_label(settings, "160.79.104.10"), "claude")
        self.assertEqual(hardening.network_label(settings, "198.51.100.23"), "chatgpt")
        self.assertEqual(hardening.network_label(settings, "192.0.2.1"), "outside")
        self.assertIsNone(hardening.network_label(settings, "not-an-ip"))
        current = hardening.session_fingerprint(address="192.0.2.1", user_agent=CLAUDE_UA, settings=settings)
        self.assertEqual(hardening.fingerprint_changes(settings, previous_ip="153.61.208.10", previous_user_agent=CLAUDE_UA, current=current), ("network",))
        self.assertTrue(rotated["refresh_token"])


class FingerprintHelperTests(unittest.TestCase):
    def test_helpers_are_total(self):
        self.assertEqual(hardening.clean_user_agent("a\x00b\x1fc\x7fd\x85e"), "abcde")
        self.assertIsNone(hardening.clean_user_agent("\x00\x01 "))
        self.assertIsNone(hardening.clean_user_agent(b"bytes"))
        self.assertEqual(hardening.user_agent_product("Claude-User/1.0 (x)"), "claude-user")
        self.assertIsNone(hardening.user_agent_product(None))
        fingerprint = hardening.session_fingerprint(address=object(), user_agent=12, settings=None)
        self.assertEqual((fingerprint.ip, fingerprint.user_agent), (None, None))
        self.assertEqual(hardening.session_fingerprint(address="::ffff:203.0.113.77", user_agent=None).ip, PEER)
        broken = SimpleNamespace(MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON="{not json")
        self.assertTrue(hardening.network_label(broken, PEER).startswith("net-"))
        self.assertEqual(hardening.fingerprint_changes(broken, previous_ip=None, previous_user_agent=None, current=fingerprint), ())


class SessionReplacedAuditTests(_Harness):
    def test_single_family_login_logs_session_replaced(self):
        self.configure(MCP_OAUTH_SINGLE_FAMILY_PROVIDERS="claude")
        http = self.client()
        self.login(http)
        with self.assertLogs(AUDIT_LOGGER, level="INFO") as logs:
            self.login(http)
        replaced = [record for record in logs.records if "event=session_replaced" in record.getMessage()]
        self.assertEqual(len(replaced), 1, logs.output)
        self.assertEqual(replaced[0].levelno, logging.WARNING)
        line = replaced[0].getMessage()
        self.assertIn("category=session client_kind=claude", line)
        self.assertIn(f"user={hardening.user_ref('42')}", line)
        self.assertIn("revoked=1", line)
        self.assertNotIn(refresh_tests.USER_EMAIL, line)
        self.assertNotIn(CLAUDE_CLIENT, line)

    def test_parallel_families_by_default_log_nothing(self):
        http = self.client()
        self.login(http)
        with self.assertLogs(AUDIT_LOGGER, level="INFO") as logs:
            self.login(http)
        self.assertNotIn("session_replaced", "\n".join(logs.output))


# ── Admin API ─────────────────────────────────────────────────────────────


ADMIN = hardening_tests.ADMIN
MEMBER = "member.person@renphil.org"
OTHER = "other.person@renphil.org"


class AdminSessionsTests(unittest.TestCase):
    LIST = "/v2/bot-management/mcp/sessions"

    def setUp(self) -> None:
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        BaseV2.metadata.create_all(self.engine, tables=[McpOAuthRefreshTokenV2.__table__, UserV2.__table__])
        with self.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE bot_telemetry_runs (id INTEGER PRIMARY KEY, actor_email TEXT, actor_kind TEXT, kind TEXT, started_at TIMESTAMP)"
            ))
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        self.addCleanup(self.db.close)
        self.db.add_all([UserV2(id=42, name="Member Person", work_email=MEMBER), UserV2(id=43, name="Other Person", work_email=OTHER)])
        self.db.commit()
        self.is_admin = True
        self.app_settings = mcp_settings(MCP_OAUTH_REFRESH_TOKENS_ENABLED=True)
        for item in (
            patch.object(bot_management, "get_app_settings", lambda: self.app_settings),
            patch.object(bot_management, "hub_admin_target_ids", lambda db: (1, [10])),
            patch.object(bot_management, "effective_pairs", lambda db, user_id: {(1, 10)} if self.is_admin else {(1, 22)}),
            patch("app.config.get_settings", lambda: SimpleNamespace(JWT_SECRET_KEY=JWT_SECRET)),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.now = datetime.now(timezone.utc)
        self._seed()

    def _row(self, family_id: str, *, client_id=CLAUDE_CLIENT, subject="42", email=MEMBER, token_suffix="", **fields) -> None:
        now = self.now
        values = dict(
            family_id=family_id, token_hash=(family_id + token_suffix).ljust(64, "0"), client_id=client_id,
            user_email=email, user_subject=subject, jkt=None, scope="renphil.mcp.read",
            created_at=now - timedelta(hours=2), expires_at=now + timedelta(days=1), family_expires_at=now + timedelta(days=30),
        )
        values.update(fields)
        self.db.add(McpOAuthRefreshTokenV2(**values))
        self.db.commit()

    def _seed(self) -> None:
        now = self.now
        fingerprint = dict(session_started_at=now - timedelta(days=3), first_ip="160.79.104.10")
        # claude-a: one rotated (used) row plus the current row.
        self._row("claude-a", token_suffix="old", used_at=now - timedelta(hours=1), created_at=now - timedelta(days=3),
                  last_used_at=now - timedelta(days=3), last_ip="160.79.104.10", last_user_agent="Claude-User/0.9", **fingerprint)
        self._row("claude-a", last_used_at=now - timedelta(minutes=1), last_ip="160.79.104.11", last_user_agent=CLAUDE_UA,
                  created_at=now - timedelta(minutes=1), **fingerprint)
        self._row("claude-b", last_used_at=now - timedelta(hours=1), last_ip="160.79.104.12", last_user_agent=CLAUDE_UA,
                  session_started_at=now - timedelta(hours=5), first_ip="160.79.104.12")
        # Issued before the fingerprint columns existed: no start, no last use.
        self._row("gpt-legacy", client_id=GPT_CLIENT, created_at=now - timedelta(days=2))
        self._row("other-user", subject="43", email=OTHER, last_used_at=now - timedelta(minutes=5),
                  session_started_at=now - timedelta(hours=1))
        # Not live: revoked, idle-expired, family-expired; the Hub Agent's client.
        self._row("revoked", revoked_at=now, last_used_at=now)
        self._row("idle-expired", expires_at=now - timedelta(seconds=1), last_used_at=now)
        self._row("family-expired", family_expires_at=now - timedelta(seconds=1), last_used_at=now)
        self._row("agent", client_id="renphil-agent", last_used_at=now)
        from app.services import mcp_day

        start = mcp_day.day_start(now)
        runs = (
            [(MEMBER, "mcp_claude", "mcp", start + timedelta(minutes=1))] * 2
            + [("Member.Person@renphil.org", "mcp_claude", "mcp", start + timedelta(minutes=2))]
            + [
                (MEMBER, "mcp_claude", "mcp", start - timedelta(minutes=1)),  # yesterday in Beirut
                (MEMBER, "mcp_chatgpt", "mcp", start + timedelta(minutes=1)),
                (MEMBER, "mcp_hub_agent", "mcp", start + timedelta(minutes=1)),
                (MEMBER, "user", "request", start + timedelta(minutes=1)),
            ]
        )
        with self.engine.begin() as connection:
            for email, actor_kind, kind, started in runs:
                connection.execute(text(
                    "INSERT INTO bot_telemetry_runs (actor_email, actor_kind, kind, started_at) VALUES (:e, :a, :k, :s)"
                ), {"e": email, "a": actor_kind, "k": kind, "s": started})

    def http(self) -> TestClient:
        application = FastAPI()
        application.include_router(bot_management.router)

        def db_override():
            session = self.Session()
            try:
                yield session
            finally:
                session.close()

        application.dependency_overrides[get_db_v2] = db_override
        application.dependency_overrides[get_current_hub_user] = lambda: SimpleNamespace(hub_user_id=7, info=ADMIN, email=ADMIN.email)
        return TestClient(application)

    def revoke_path(self, session_id: str) -> str:
        return f"/v2/bot-management/mcp/sessions/{session_id}/revoke"

    def _live(self, family_id: str, email: str = MEMBER, client_id: str = CLAUDE_CLIENT) -> bool:
        session = self.Session()
        try:
            return session_is_live(session, sid=family_id, client_id=client_id, email=email)
        finally:
            session.close()

    # -- list ----------------------------------------------------------------
    def test_lists_only_live_external_sessions_most_recent_first(self):
        response = self.http().get(self.LIST)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        body = response.json()
        self.assertEqual(set(body), {"sessions", "generated_at", "limit", "truncated"})
        self.assertEqual((body["limit"], body["truncated"]), (500, False))
        self.assertTrue(datetime.fromisoformat(body["generated_at"]).tzinfo)
        ids = [item["session_id"] for item in body["sessions"]]
        self.assertEqual(ids, ["claude-a", "other-user", "claude-b", "gpt-legacy"])
        first = body["sessions"][0]
        self.assertEqual(set(first), {
            "session_id", "user_id", "user_email", "user_name", "provider", "client_id", "started_at",
            "last_used_at", "expires_at", "calls_today", "last_ip", "user_agent",
        })
        self.assertEqual(first["user_id"], 42)
        self.assertEqual((first["user_email"], first["user_name"]), (MEMBER, "Member Person"))
        self.assertEqual((first["provider"], first["client_id"]), ("claude", CLAUDE_CLIENT))
        self.assertEqual((first["last_ip"], first["user_agent"]), ("160.79.104.11", CLAUDE_UA))
        self.assertEqual(datetime.fromisoformat(first["started_at"]), self.now - timedelta(days=3))
        self.assertEqual(datetime.fromisoformat(first["last_used_at"]), self.now - timedelta(minutes=1))
        self.assertEqual(datetime.fromisoformat(first["expires_at"]), self.now + timedelta(days=1))
        # Today's claude calls of this user (case-insensitive email), not
        # yesterday's, not other providers', the Hub Agent's or requests.
        self.assertEqual(first["calls_today"], 3)
        by_id = {item["session_id"]: item for item in body["sessions"]}
        self.assertEqual(by_id["claude-b"]["calls_today"], 3)  # per user and provider, not per session
        legacy = by_id["gpt-legacy"]
        self.assertEqual((legacy["provider"], legacy["calls_today"]), ("chatgpt", 1))
        self.assertIsNone(legacy["last_used_at"])
        self.assertIsNone(legacy["last_ip"])
        self.assertIsNone(legacy["user_agent"])
        self.assertEqual(datetime.fromisoformat(legacy["started_at"]), self.now - timedelta(days=2))
        other = by_id["other-user"]
        self.assertEqual((other["user_id"], other["user_name"], other["calls_today"]), (43, "Other Person", 0))

    def test_calls_today_is_null_when_telemetry_is_unavailable(self):
        with self.engine.begin() as connection:
            connection.execute(text("DROP TABLE bot_telemetry_runs"))
        response = self.http().get(self.LIST)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({item["calls_today"] for item in response.json()["sessions"]}, {None})

    def test_result_is_bounded(self):
        with patch.object(bot_management, "MCP_SESSIONS_LIST_LIMIT", 2):
            body = self.http().get(self.LIST).json()
        self.assertEqual([item["session_id"] for item in body["sessions"]], ["claude-a", "other-user"])
        self.assertEqual((body["limit"], body["truncated"]), (2, True))

    def test_non_admin_gets_403_and_no_data(self):
        self.is_admin = False
        for response in (self.http().get(self.LIST), self.http().post(self.revoke_path("claude-a"))):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json(), {"detail": "Bot Management requires Admin access with All Scopes."})
            self.assertNotIn(MEMBER, response.text)
        self.assertTrue(self._live("claude-a"))

    def test_view_as_is_refused(self):
        http = self.http()
        for param in ("view_as", "view_as_from", "view_as_role", "view_as_scope", "anonymous"):
            with self.subTest(param):
                listed = http.get(self.LIST, params={param: "1"})
                self.assertEqual(listed.status_code, 403)
                self.assertEqual(listed.json(), {"detail": "Exit View As to view MCP sessions."})
                revoked = http.post(self.revoke_path("claude-a"), params={param: "1"})
                self.assertEqual(revoked.status_code, 403)
                self.assertEqual(revoked.json(), {"detail": "Exit View As to revoke MCP sessions."})
        self.assertTrue(self._live("claude-a"))

    def test_refresh_tokens_disabled(self):
        self.app_settings = mcp_settings()
        self.assertEqual(self.http().get(self.LIST).json()["sessions"], [])
        self.assertEqual(self.http().post(self.revoke_path("claude-a")).status_code, 404)

    # -- revoke --------------------------------------------------------------
    def test_revoke_one_session_leaves_the_others_and_is_idempotent(self):
        http = self.http()
        with self.assertLogs(AUDIT_LOGGER, level="INFO") as logs:
            response = http.post(self.revoke_path("claude-a"))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"revoked": 1})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertFalse(self._live("claude-a"))
        self.assertTrue(self._live("claude-b"))
        self.assertTrue(self._live("gpt-legacy", client_id=GPT_CLIENT))
        self.assertTrue(self._live("other-user", email=OTHER))
        self.db.expire_all()
        self.assertTrue(all(row.revoked_at is not None for row in self.db.query(McpOAuthRefreshTokenV2).filter_by(family_id="claude-a")))
        joined = "\n".join(logs.output)
        self.assertIn("event=session_revoked_by_admin category=session client_kind=claude", joined)
        self.assertIn(f"actor={hardening.user_ref(7)}", joined)
        self.assertIn("event=family_revoked reason=admin_session_revoke", joined)
        for raw in ("claude-a", MEMBER, CLAUDE_CLIENT):
            self.assertNotIn(raw, joined)
        self.assertNotIn("claude-a", [item["session_id"] for item in http.get(self.LIST).json()["sessions"]])
        again = http.post(self.revoke_path("claude-a"))
        self.assertEqual((again.status_code, again.json()), (200, {"revoked": 0}))

    def test_unknown_or_malformed_session_is_404(self):
        for session_id in ("f" * 32, "bad.sid", "x" * 129):
            with self.subTest(session_id):
                response = self.http().post(self.revoke_path(session_id))
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json(), {"detail": "MCP session not found."})


class FingerprintSqlScriptTests(unittest.TestCase):
    SQL = Path(__file__).resolve().parents[1] / "scripts" / "sql" / "mcp_oauth_session_fingerprint.sql"

    def test_script_is_reviewed_additive_and_matches_the_model(self):
        sql = self.SQL.read_text(encoding="utf-8")
        header = sql[:2500]
        for phrase in ("REVIEW REQUIRED", "NEVER auto-run", "approved database"):
            self.assertIn(phrase, header)
        body = re.sub(r"--[^\n]*", "", sql)
        self.assertNotRegex(body, r"(?i)\b(DROP|DELETE|UPDATE|TRUNCATE|RENAME)\b")
        added = set(re.findall(r"ADD COLUMN IF NOT EXISTS (\w+)", body))
        self.assertEqual(added, {"session_started_at", "first_ip", "last_ip", "last_user_agent", "last_used_at"})
        for name in added:
            self.assertTrue(McpOAuthRefreshTokenV2.__table__.columns[name].nullable, name)


if __name__ == "__main__":
    unittest.main()
