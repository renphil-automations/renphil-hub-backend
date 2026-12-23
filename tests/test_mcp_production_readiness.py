"""MCP OAuth production-readiness fixes (red-team / review, 2026-11-27).

1. The live session check follows refresh tokens, not a forgettable flag.
2. /token failure lockout cannot be triggered by callers without the secret.
3/6/8/9. Invalid MCP configuration never crashes Hub; MCP OAuth fails closed.
4/5. Refusals are audited (Hub OAuth endpoints and the live ACL).
7. More than one X-Forwarded-For line from a trusted proxy means "unknown".
10. The Bot Management revocation log names the provider.
11. ``session=`` correlation with the MCP server and the lookup script.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import tests.test_mcp_oauth_hardening as hardening_tests
import tests.test_mcp_oauth_refresh_tokens as refresh_tests
from app.db_v2.database import BaseV2, get_db_v2
from app.db_v2.models.mcp_oauth import McpOAuthRefreshTokenV2
from app.routers import agent_access
from app.routers import mcp_oauth as mcp_oauth_router
from app.services import mcp_oauth_hardening as hardening
from app.services import mcp_oauth_rate_limit as rate_limit
from app.services.agent_identity import AgentIdentity, require_agent_identity
from app.services.mcp_oauth_client_secret import hash_client_secret
from app.services.mcp_oauth_service import LocalMcpOAuthService
from tests.test_mcp_oauth_confidential_clients import FAST, SECRET, basic
from tests.test_mcp_oauth_rate_limit import (
    CLAUDE_CLIENT, ENABLED_EXTERNAL, GPT_CLIENT, ISSUER, REDIRECT, _Base, dpop_proof, mcp_settings,
)

AUDIT = "app.services.mcp_oauth_audit"
ACL = {"email": refresh_tests.USER_EMAIL, "is_admin": False, "granted_node_keys": [], "authorization_fingerprint": "x"}
IP = "203.0.113.60"


def _acl_app(session_factory) -> FastAPI:
    application = FastAPI()
    application.include_router(agent_access.router)

    def db_override():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    application.dependency_overrides[get_db_v2] = db_override
    application.dependency_overrides[require_agent_identity] = lambda: AgentIdentity(email=refresh_tests.USER_EMAIL, roles=())
    return application


class _AclHarness(hardening_tests._Harness):
    """Refresh-enabled OAuth flow plus the Agent's live-ACL endpoint on the
    same database and settings."""

    def setUp(self) -> None:
        super().setUp()
        for item in (
            patch.object(agent_access, "get_settings", lambda: self.settings),
            patch.object(agent_access, "_build_verified_live_acl_response", lambda identity, db: dict(ACL)),
        ):
            item.start()
            self.addCleanup(item.stop)

    def acl(self, client_id=CLAUDE_CLIENT, sid=None, tool=None):
        headers = {hardening.SID_HEADER: sid} if sid is not None else {}
        params = {"client_id": client_id, **({"tool": tool} if tool else {})}
        return TestClient(_acl_app(self.Session)).get("/data/agent/access/verified-granted-nodes", params=params, headers=headers)


# ── 1: revocation reaches already-issued access tokens ───────────────────


class RevocationStopsAccessTokensTests(_AclHarness):
    def test_revoke_then_the_next_acl_call_with_that_sid_is_refused_with_the_flag_unset(self):
        self.assertFalse(hasattr(self.settings, "MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED"))
        http = self.client()
        issued = self._login(http)
        sid = self._claims(issued["access_token"])[hardening.SID_CLAIM]
        self.assertEqual(self.acl(sid=sid).status_code, 200)
        revoked = http.post("/mcp/oauth/revoke", data={"token": issued["refresh_token"], "client_id": CLAUDE_CLIENT})
        self.assertEqual(revoked.status_code, 200)
        with self.assertLogs(AUDIT, level="WARNING") as logs:
            refused = self.acl(sid=sid)
        self.assertEqual(refused.status_code, 403)
        line = "\n".join(logs.output)
        self.assertIn("event=mcp_session_denied", line)
        self.assertIn("reason=session_not_live", line)
        self.assertIn(f"session={hardening.session_ref(sid)}", line)
        self.assertIn(f"family={hardening.family_ref(sid)}", line)
        self.assertIn(f"user={hardening.user_ref('42')}", line)
        self.assertNotIn(refresh_tests.USER_EMAIL, line)

    def test_an_explicit_false_is_ignored_and_warned_about(self):
        self.configure(MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED=False)
        http = self.client()
        issued = self._login(http)
        sid = self._claims(issued["access_token"])[hardening.SID_CLAIM]
        http.post("/mcp/oauth/revoke", data={"token": issued["refresh_token"], "client_id": CLAUDE_CLIENT})
        self.assertEqual(self.acl(sid=sid).status_code, 403)
        with self.assertLogs("app.services.mcp_oauth_hardening", level="WARNING") as logs:
            hardening.log_startup_configuration(self.settings)
        self.assertIn("MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED=false is ignored", "\n".join(logs.output))

    def test_the_hub_agent_needs_no_session(self):
        self.assertEqual(self.acl(client_id="renphil-agent").status_code, 200)

    def test_no_refresh_tokens_means_no_session_check(self):
        self.settings = mcp_settings()
        self.assertFalse(hardening.session_live_check_enabled(self.settings))
        self.assertEqual(self.acl().status_code, 200)
        # Refresh tokens on but no external client mapped: nothing to check.
        self.assertFalse(hardening.session_live_check_enabled(mcp_settings(
            MCP_OAUTH_REFRESH_TOKENS_ENABLED=True, MCP_OAUTH_CLIENT_PROVIDERS_JSON="{}",
        )))


# ── 2: failure lockout split by client authentication ────────────────────


class FailureLockoutTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        registry = json.loads(self.settings.MCP_OAUTH_CLIENTS_JSON)
        registry[CLAUDE_CLIENT]["client_secret_hash"] = hash_client_secret(SECRET, iterations=FAST)
        self.settings = mcp_settings(MCP_OAUTH_CLIENTS_JSON=json.dumps(registry))
        self.service.clients = LocalMcpOAuthService.parse_clients(self.settings.MCP_OAUTH_CLIENTS_JSON)

    def _token(self, http, code, *, secret=SECRET, ip=IP):
        data = {"grant_type": "authorization_code", "code": code, "client_id": CLAUDE_CLIENT, "redirect_uri": REDIRECT, "code_verifier": "v" * 64}
        if secret is not None:
            data["client_secret"] = secret
        return http.post("/mcp/oauth/token", data=data, headers={"DPoP": dpop_proof(f"{ISSUER}/token"), "x-forwarded-for": ip})

    def _failure_keys(self, mode):
        return [key for keys, args in self.redis.calls for key, kind in zip(keys, args[0::3]) if ":failures:" in key or ":client_failures:" in key if kind == mode]

    def test_attacker_without_the_secret_cannot_lock_out_the_provider(self):
        http = self.client()
        code = self.issue_code(http)
        # Secret guessing (and secret-less code guessing) from the shared network.
        statuses = [self._token(http, f"guess-{n}", secret="wrong-secret-guess").status_code for n in range(20)]
        statuses += [self._token(http, f"guess-{n}", secret=None).status_code for n in range(3)]
        self.assertEqual(statuses[:20], [401] * 20)
        self.assertEqual(statuses[20:], [429] * 3)  # further unauthenticated attempts throttled
        # The real provider (with the secret) on the same network is unaffected.
        issued = self._token(http, code)
        self.assertEqual(issued.status_code, 200, issued.text)

    def test_secret_brute_force_is_still_throttled_without_trying_the_secret(self):
        http = self.client()
        for n in range(20):
            self.assertEqual(self._token(http, "x", secret=f"guess-{n}").status_code, 401)
        with patch.object(mcp_oauth_router, "authenticate_client", wraps=mcp_oauth_router.authenticate_client) as checked:
            throttled = self._token(http, "x", secret="guess-21")
        self.assertEqual(throttled.status_code, 429)
        self.assertIn("retry-after", throttled.headers)
        # The gate verified the guess once (to pick the bucket); the handler never ran.
        self.assertEqual(checked.call_count, 1)

    def test_authenticated_failures_still_throttle_that_client_on_that_network(self):
        http = self.client()
        code = self.issue_code(http)
        self.assertEqual([self._token(http, f"bad-{n}").status_code for n in range(20)], [400] * 20)
        blocked = self._token(http, code)
        self.assertEqual(blocked.status_code, 429)
        # Unauthenticated budget on that network is separate (and untouched).
        self.assertEqual(self._token(http, "x", secret="wrong").status_code, 401)
        # The same client from another network is not blocked; the code survived.
        self.assertEqual(self._token(http, code, ip="198.51.100.20").status_code, 200)

    def test_keys_never_carry_the_client_id_and_the_429_is_not_counted(self):
        http = self.client()
        for n in range(21):
            self._token(http, f"bad-{n}")
        increments = self._failure_keys("i")
        self.assertEqual(len(increments), 20)  # the 21st (429) was not counted
        self.assertTrue(all(":token:client_failures:" in key for key in increments))
        self.assertFalse(any(CLAUDE_CLIENT in key for keys, _ in self.redis.calls for key in keys))

    def test_public_clients_keep_the_per_network_lockout(self):
        self.settings = mcp_settings()
        self.service.clients = LocalMcpOAuthService.parse_clients(self.settings.MCP_OAUTH_CLIENTS_JSON)
        http = self.client()
        code = self.issue_code(http)
        self.assertEqual([self._token(http, f"g-{n}", secret=None).status_code for n in range(20)], [400] * 20)
        self.assertEqual(self._token(http, code, secret=None).status_code, 429)

    def test_store_outage_at_the_gate_fails_closed(self):
        class FailingPeek:
            def __init__(self, inner):
                self.inner = inner

            async def evaluate(self, checks):
                if any(":failures:" in check.key or ":client_failures:" in check.key for check in checks):
                    raise rate_limit.RateLimitStoreUnavailable("down")
                return await self.inner.evaluate(checks)

        self.store_override = FailingPeek(self.store)
        response = self._token(self.client(), "x")
        self.assertEqual(response.status_code, 503)
        self.assertIn("retry-after", response.headers)


# ── 3/6/8/9: invalid configuration fails closed, never crashes Hub ───────


class ConfigurationFailClosedTests(_AclHarness):
    def test_invalid_hardening_json_refuses_every_mcp_oauth_endpoint_and_external_acl(self):
        self.configure(MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON="{not json")
        http = self.client()
        for method, path in (("get", "/mcp/oauth/jwks.json"), ("get", "/.well-known/oauth-authorization-server"),
                             ("post", "/mcp/oauth/token"), ("post", "/mcp/oauth/revoke")):
            with self.subTest(path=path):
                response = getattr(http, method)(path)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["error"], "temporarily_unavailable")
        self.assertEqual(http.get("/mcp/oauth/authorize", params=self.authorize_params()).status_code, 503)
        self.assertEqual(self.acl(client_id="renphil-agent").status_code, 200)  # Hub Agent unaffected
        # External clients: anomaly config is consulted first and is itself
        # invalid -> 503; with a different invalid setting the gate answers.
        self.configure(MCP_OAUTH_SINGLE_FAMILY_PROVIDERS="claude,nobody")
        with self.assertLogs(AUDIT, level="WARNING") as logs:
            self.assertEqual(self.acl(sid="f" * 32).status_code, 503)
        self.assertIn("reason=configuration_invalid", "\n".join(logs.output))

    def test_agent_token_also_fails_closed(self):
        self.configure(MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON=json.dumps({"claude": ["10.0.0.0/8"]}))
        current = SimpleNamespace(hub_user_id=42, email=refresh_tests.USER_EMAIL)
        with self.assertRaises(HTTPException) as caught:
            asyncio.run(mcp_oauth_router._limit_agent_token(current))
        self.assertEqual(caught.exception.status_code, 503)

    def test_startup_logs_one_error_naming_settings_without_values(self):
        secretish = "160.79.104.9/21"
        settings = mcp_settings(MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON=json.dumps({"claude": [secretish]}), MCP_OAUTH_ISSUER="http://hub.example/mcp/oauth",
                                MCP_OAUTH_CONSENT_REQUIRED=True)
        with self.assertLogs("app.services.mcp_oauth_hardening", level="ERROR") as logs:
            hardening.log_startup_configuration(settings)
        self.assertEqual(len(logs.records), 1)
        message = logs.output[0]
        self.assertIn("MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON", message)
        self.assertIn("MCP_OAUTH_ISSUER", message)
        self.assertNotIn(secretish, message)
        self.assertNotIn("hub.example", message)

    def test_valid_configuration_logs_nothing(self):
        with self.assertNoLogs("app.services.mcp_oauth_hardening", level="WARNING"):
            hardening.log_startup_configuration(mcp_settings(MCP_OAUTH_REFRESH_TOKENS_ENABLED=True, MCP_OAUTH_CONSENT_REQUIRED=True))

    def test_oauth_core_misconfiguration_is_named(self):
        cases = {
            "missing issuer": ({"MCP_OAUTH_ISSUER": None}, "MCP_OAUTH_ISSUER"),
            "plain http": ({"MCP_OAUTH_ISSUER": "http://hub.example/mcp/oauth"}, "MCP_OAUTH_ISSUER"),
            "unparsable registry": ({"MCP_OAUTH_CLIENTS_JSON": "{nope"}, "MCP_OAUTH_CLIENTS_JSON"),
            "mapped without callbacks": ({"MCP_OAUTH_CLIENTS_JSON": json.dumps({CLAUDE_CLIENT: {"redirect_uris": [REDIRECT]}})}, "MCP_OAUTH_CLIENTS_JSON"),
            "bad callback": ({"MCP_OAUTH_CLIENTS_JSON": json.dumps({CLAUDE_CLIENT: {"redirect_uris": ["http://evil.example/cb"]}, GPT_CLIENT: {"redirect_uris": [REDIRECT]}})}, "MCP_OAUTH_CLIENTS_JSON"),
            "bad mapping": ({"MCP_OAUTH_CLIENT_PROVIDERS_JSON": json.dumps({CLAUDE_CLIENT: "copilot"})}, "MCP_OAUTH_CLIENT_PROVIDERS_JSON"),
            "broad proxy": ({"TRUSTED_PROXY_CIDRS": "10.0.0.0/8"}, "TRUSTED_PROXY_CIDRS"),
            "broad v6 proxy": ({"TRUSTED_PROXY_CIDRS": "fd00::/40"}, "TRUSTED_PROXY_CIDRS"),
            "proxy host bits": ({"TRUSTED_PROXY_CIDRS": "10.0.0.5/24"}, "TRUSTED_PROXY_CIDRS"),
        }
        for label, (overrides, setting) in cases.items():
            with self.subTest(label):
                self.assertIn(setting, hardening.configuration_errors(mcp_settings(**overrides)))
        for ok in ({"MCP_OAUTH_ISSUER": "http://127.0.0.1:8000/mcp/oauth"}, {"TRUSTED_PROXY_CIDRS": "10.1.0.0/16, fd00:1:2::/48, 127.0.0.0/8"}, {}):
            with self.subTest(ok=ok):
                self.assertEqual(hardening.configuration_errors(mcp_settings(**ok)), ())
        # MCP OAuth disabled: the OAuth essentials are not required.
        self.assertEqual(hardening.configuration_errors(mcp_settings(MCP_OAUTH_ENABLED=False, MCP_OAUTH_ISSUER=None)), ())

    def test_bearer_provider_lifetimes_must_fit_the_mcp_bearer_cap(self):
        errors = hardening.configuration_errors
        self.assertEqual(errors(mcp_settings(MCP_OAUTH_BEARER_PROVIDERS="claude", MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS=600)), ())
        self.assertEqual(errors(mcp_settings(MCP_OAUTH_BEARER_PROVIDERS="claude", MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS=900)), ("MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS",))
        policy = lambda ttl: json.dumps({"claude": {"access_token_ttl_seconds": ttl}})  # noqa: E731
        self.assertEqual(errors(mcp_settings(MCP_OAUTH_BEARER_PROVIDERS="claude", MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON=policy(601))), ("MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON",))
        # A short bearer policy under a long global default is fine; DPoP providers may go to 3600.
        self.assertEqual(errors(mcp_settings(MCP_OAUTH_BEARER_PROVIDERS="claude", MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS=1800, MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON=policy(360))), ())
        self.assertEqual(errors(mcp_settings(MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON=policy(3600))), ())
        # The runbook's Claude policy (360 s over a 300 s default) is valid.
        self.assertEqual(errors(mcp_settings(MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON=json.dumps(
            {"claude": {"access_token_ttl_seconds": 360, "refresh_idle_seconds": 259200, "refresh_family_max_seconds": 1209600}},
        ))), ())

    def test_a_bearer_provider_over_the_cap_gets_no_token(self):
        self.configure(MCP_OAUTH_BEARER_PROVIDERS="claude", MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON=json.dumps({"claude": {"access_token_ttl_seconds": 900}}))
        http = self.client()
        self.assertEqual(http.get("/mcp/oauth/authorize", params=self.authorize_params()).status_code, 503)


# ── 4: Hub OAuth refusals are audited ─────────────────────────────────────


class ConsentOffFailsClosedTests(_AclHarness):
    """Follow-up of 3 Dec: consent off on a public issuer used to log an
    ERROR and keep serving; now every MCP OAuth endpoint answers 503."""

    REAL_CONSENT_CHECK = True  # see tests/conftest.py

    def test_consent_off_on_a_public_issuer_refuses_every_mcp_oauth_endpoint(self):
        self.configure(MCP_OAUTH_CONSENT_REQUIRED=False)
        http = self.client()
        for method, path in (("get", "/mcp/oauth/jwks.json"), ("get", "/.well-known/oauth-authorization-server"),
                             ("post", "/mcp/oauth/token"), ("post", "/mcp/oauth/revoke")):
            with self.subTest(path=path):
                response = getattr(http, method)(path)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["error"], "temporarily_unavailable")
        self.assertEqual(http.get("/mcp/oauth/authorize", params=self.authorize_params()).status_code, 503)

    def test_consent_on_serves_normally(self):
        self.configure(MCP_OAUTH_CONSENT_REQUIRED=True)
        self.assertEqual(self.client().get("/mcp/oauth/jwks.json").status_code, 200)


class OAuthRefusalAuditTests(_Base):
    def _logs(self, call):
        with self.assertLogs(AUDIT, level="WARNING") as logs:
            call()
        return "\n".join(logs.output)

    def test_authorize_admission_denial(self):
        self._activate({**ENABLED_EXTERNAL, "mcp_claude_enabled": False})
        line = self._logs(lambda: self.assertEqual(self.client().get("/mcp/oauth/authorize", params=self.authorize_params()).status_code, 403))
        self.assertIn("event=oauth_request_refused category=oauth endpoint=authorize reason=provider_disabled client_kind=claude", line)

    def test_token_invalid_grant_and_invalid_client(self):
        http = self.client()
        line = self._logs(lambda: self.exchange(http, "nope"))
        self.assertIn("endpoint=token reason=invalid_grant client_kind=claude grant=authorization_code", line)
        line = self._logs(lambda: http.post("/mcp/oauth/token", data={
            "grant_type": "authorization_code", "code": "c", "client_id": CLAUDE_CLIENT, "client_secret": "s3cr3t-value",
            "redirect_uri": REDIRECT, "code_verifier": "v" * 64,
        }))
        self.assertIn("reason=client_auth_failed", line)
        self.assertNotIn("s3cr3t-value", line)
        self.assertNotIn(CLAUDE_CLIENT, line)

    def test_missing_dpop_and_storage_errors(self):
        http = self.client()
        code = self.issue_code(http)
        line = self._logs(lambda: http.post("/mcp/oauth/token", data={
            "grant_type": "authorization_code", "code": code, "client_id": CLAUDE_CLIENT, "redirect_uri": REDIRECT, "code_verifier": "v" * 64,
        }))
        self.assertIn("reason=dpop_required", line)
        line = self._logs(lambda: http.post("/mcp/oauth/token", data={"grant_type": "authorization_code", "client_id": CLAUDE_CLIENT}, headers={"DPoP": "not-a-proof"}))
        self.assertIn("reason=dpop_invalid", line)
        from app.services.mcp_oauth_service import McpOAuthStorageError

        def broken(*_args, **_kwargs):
            raise McpOAuthStorageError("db down") from ConnectionError("postgres://user:pw@host")

        with patch.object(self.service, "start_authorization", broken):
            line = self._logs(lambda: self.client().get("/mcp/oauth/authorize", params=self.authorize_params()))
        self.assertIn("reason=storage_unavailable", line)
        self.assertIn("error=McpOAuthStorageError cause=ConnectionError", line)
        self.assertNotIn("pw@host", line)

    def test_throttle(self):
        http = self.client()
        for _ in range(60):
            http.get("/mcp/oauth/authorize", params=self.authorize_params(), headers={"x-forwarded-for": IP})
        line = self._logs(lambda: http.get("/mcp/oauth/authorize", params=self.authorize_params(), headers={"x-forwarded-for": IP}))
        self.assertIn("endpoint=authorize reason=throttled", line)
        self.assertIn("bucket=network", line)
        self.assertNotIn(IP, line)


# ── 5: live-ACL denials are visible ──────────────────────────────────────


class AclDenialAuditTests(_AclHarness):
    def test_every_admission_denial_reason_is_audited(self):
        self._activate({**ENABLED_EXTERNAL, "mcp_external_connections_enabled": False})
        with self.assertLogs(AUDIT, level="WARNING") as logs:
            self.assertEqual(self.acl().status_code, 403)
            self.assertEqual(self.acl(client_id="someone-else").status_code, 403)
        joined = "\n".join(logs.output)
        self.assertIn("event=mcp_client_denied category=admission reason=external_disabled client_kind=claude", joined)
        self.assertIn("reason=unknown_client client_kind=unknown", joined)
        self._activate({**ENABLED_EXTERNAL, "bot_enabled": False})
        with self.assertLogs(AUDIT, level="WARNING") as logs:
            self.assertEqual(self.acl(client_id="renphil-agent").status_code, 403)
        self.assertIn("reason=hub_ai_disabled client_kind=hub_agent", "\n".join(logs.output))

    def test_tool_denial_names_the_tool(self):
        self._activate({**ENABLED_EXTERNAL, "mcp_external_tools_disabled": ["drive_search"]})
        with self.assertLogs(AUDIT, level="WARNING") as logs:
            self.assertEqual(self.acl(tool="drive_search").status_code, 403)
            self.assertEqual(self.acl(tool="made-up").status_code, 403)
        joined = "\n".join(logs.output)
        self.assertIn("event=mcp_tool_denied category=tool reason=tool_disabled", joined)
        self.assertIn("tool=drive_search", joined)
        self.assertIn("reason=tool_unknown", joined)
        self.assertIn("tool=other", joined)
        self.assertNotIn("made-up", joined)

    def test_anomaly_uses_the_user_label_and_session(self):
        self.configure(MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON=json.dumps({"claude": 1}))
        issued = self._login(self.client())
        sid = self._claims(issued["access_token"])[hardening.SID_CLAIM]
        self.assertEqual(self.acl(sid=sid).status_code, 200)
        with self.assertLogs(AUDIT, level="WARNING") as logs:
            self.assertEqual(self.acl(sid=sid).status_code, 403)
        anomaly = next(line for line in logs.output if "event=anomaly_limit_exceeded" in line)
        self.assertIn(f"user={hardening.user_ref('42')}", anomaly)
        self.assertIn(f"session={hardening.session_ref(sid)}", anomaly)
        self.assertNotIn("user_email=", anomaly)
        revoked = next(line for line in logs.output if "event=family_revoked" in line)
        self.assertIn(f"session={hardening.session_ref(sid)}", revoked)

    def test_not_signed_in_is_logged(self):
        from app.db_v2.models.user import UserV2

        user = self.db.get(UserV2, 42)
        user.has_signed_in = False
        self.db.commit()
        with self.assertLogs(AUDIT, level="WARNING") as logs, self.assertRaises(HTTPException) as caught:
            agent_access._signed_in_hub_user(self.db, refresh_tests.USER_EMAIL)
        self.assertEqual(caught.exception.status_code, 403)
        joined = "\n".join(logs.output)
        self.assertIn("event=agent_acl_denied category=identity reason=not_signed_in", joined)
        self.assertNotIn(refresh_tests.USER_EMAIL, joined)


# ── 7: X-Forwarded-For lines ─────────────────────────────────────────────


class ForwardedForLinesTests(hardening_tests._Harness):
    def test_two_lines_from_a_trusted_proxy_are_unknown(self):
        proxies = (ipaddress.ip_network("10.0.0.0/24"),)
        resolve = hardening.strict_client_address
        self.assertEqual(str(resolve(forwarded_for=["1.2.3.4"], peer_host="10.0.0.5", trusted_proxies=proxies)), "1.2.3.4")
        self.assertIsNone(resolve(forwarded_for=["1.2.3.4", "5.6.7.8"], peer_host="10.0.0.5", trusted_proxies=proxies))
        self.assertEqual(str(resolve(forwarded_for=["1.2.3.4", "5.6.7.8"], peer_host="9.9.9.9", trusted_proxies=proxies)), "9.9.9.9")
        network = rate_limit.client_network
        self.assertEqual(network(forwarded_for=["1.2.3.4", "5.6.7.8"], peer_host="10.0.0.5", trusted_proxies=proxies), "invalid")
        self.assertEqual(network(forwarded_for=["1.2.3.4"], peer_host="10.0.0.5", trusted_proxies=proxies), "1.2.3.4")
        # Historical rule without trusted proxies: right-most entry of all lines.
        self.assertEqual(network(forwarded_for=["1.2.3.4", "5.6.7.8"], peer_host="9.9.9.9", trusted_proxies=()), "5.6.7.8")

    def test_route_denies_a_second_forwarded_for_line(self):
        self.configure(
            MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON=json.dumps({"claude": hardening_tests.ANTHROPIC}), TRUSTED_PROXY_CIDRS="10.0.0.0/24",
        )
        self.peer = "10.0.0.5"
        http = self.client()
        code = self.issue_code(http)
        body = {"grant_type": "authorization_code", "code": code, "client_id": CLAUDE_CLIENT, "redirect_uri": REDIRECT, "code_verifier": "v" * 64}
        two = http.post("/mcp/oauth/token", data=body, headers=[
            ("DPoP", self.signer.proof()), ("x-forwarded-for", hardening_tests.INSIDE_IP), ("x-forwarded-for", hardening_tests.INSIDE_IP),
        ])
        self.assertEqual(two.status_code, 401)
        one = http.post("/mcp/oauth/token", data=body, headers=[("DPoP", self.signer.proof()), ("x-forwarded-for", hardening_tests.INSIDE_IP)])
        self.assertEqual(one.status_code, 200, one.text)


# ── 10: Bot Management revocation names the provider ─────────────────────


class BotManagementRevocationLogTests(unittest.TestCase):
    def test_the_info_line_names_the_provider(self):
        from app.routers import bot_management

        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        BaseV2.metadata.create_all(engine, tables=[McpOAuthRefreshTokenV2.__table__])
        db = sessionmaker(bind=engine)()
        now = datetime.now(timezone.utc)
        db.add(McpOAuthRefreshTokenV2(
            family_id="a" * 32, token_hash="b" * 64, client_id=CLAUDE_CLIENT, user_email="x@renphil.org", user_subject="7",
            scope="renphil.mcp.read", created_at=now, expires_at=now + timedelta(days=1), family_expires_at=now + timedelta(days=2),
        ))
        db.commit()
        settings = mcp_settings(MCP_OAUTH_REFRESH_TOKENS_ENABLED=True)
        with patch.object(bot_management, "get_app_settings", lambda: settings), self.assertLogs(bot_management.logger, level="INFO") as logs:
            bot_management._revoke_mcp_refresh_families(db, {**ENABLED_EXTERNAL, "mcp_claude_enabled": False})
        self.assertIn("provider=claude rows=1", "\n".join(logs.output))
        db.close()


# ── 11: session correlation and the lookup script ───────────────────────


class SessionRefTests(unittest.TestCase):
    def test_matches_the_mcp_server_formula(self):
        sid = "0123456789abcdef0123456789abcdef"
        expected = hashlib.sha256(b"renphil-mcp-session:" + sid.encode()).hexdigest()[:16]
        self.assertEqual(hardening.session_ref(sid), expected)
        self.assertEqual(hardening.session_ref(None), "none")

    def test_family_revoked_lines_carry_the_session(self):
        with self.assertLogs(AUDIT, level="INFO") as logs:
            hardening.audit_family_revoked(family_id="f" * 32, reason="revoke_endpoint", client_id=CLAUDE_CLIENT, subject="42")
        self.assertIn(f"session={hardening.session_ref('f' * 32)}", logs.output[0])

    def test_lookup_finds_a_family_by_session_or_family_ref_without_printing_secrets(self):
        from scripts import mcp_session_lookup

        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        BaseV2.metadata.create_all(engine, tables=[McpOAuthRefreshTokenV2.__table__])
        db = sessionmaker(bind=engine)()
        now = datetime.now(timezone.utc)
        for index, family in enumerate(("1" * 32, "2" * 32)):
            db.add(McpOAuthRefreshTokenV2(
                family_id=family, token_hash=str(index) * 64, client_id=CLAUDE_CLIENT, user_email=f"user{index}@renphil.org",
                user_subject=str(index), scope="renphil.mcp.read", created_at=now - timedelta(hours=index),
                expires_at=now + timedelta(days=1), family_expires_at=now + timedelta(days=2), revoked_at=now if index else None,
            ))
        db.commit()
        found = mcp_session_lookup.find_family(db, hardening.session_ref("2" * 32))
        self.assertEqual((found["user_email"], found["client_id"], found["status"]), ("user1@renphil.org", CLAUDE_CLIENT, "revoked"))
        self.assertIsNotNone(found["revoked_at"])
        by_family = mcp_session_lookup.find_family(db, hardening.family_ref("1" * 32))
        self.assertEqual(by_family["user_email"], "user0@renphil.org")
        self.assertIsNone(mcp_session_lookup.find_family(db, "0" * 16))
        self.assertNotIn("0" * 64, json.dumps(found, default=str))
        self.assertEqual(mcp_session_lookup.main(["not-a-ref"]), 2)
        db.close()


if __name__ == "__main__":
    unittest.main()
