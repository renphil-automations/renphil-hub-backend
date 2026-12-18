# MCP in the Hub backend

Hub is the OAuth 2.1 authorization server for the RenPhil Hub MCP server and
the single source of truth for who may use it. Claude, ChatGPT and Gemini sign
people in here, and every external tool call is checked here again (live
admission, live session, live permissions). The MCP server and the Agent never
decide access on their own.

The full documentation set lives in the MCP server repository
(`renphil-hub-mcp-server`, `docs/`):

| Read | For |
|---|---|
| `docs/RELEASE_REPORT_2026-12-03.md` | the release: what was built, issues fixed, tests, live checks, open items |
| `docs/BUSINESS_LOGIC.md` | every rule: admission, sign-in, tokens and sessions, limits, refusal messages |
| `docs/DEPLOYMENT_RUNBOOK.md` | deployment phases, database scripts, emergency stops |
| `docs/DETECTION_AND_RESPONSE.md` | every log event and what to do about it |
| `docs/SECURITY_FINDINGS.md` | every review and red-team finding |
| `docs/TEST_CATALOGUE.md` | every test, including this repository's MCP-related tests |

This page maps those rules to this repository. The setting reference is the
"MCP OAuth (standalone RenPhil MCP)" section of `README.md` and `.env.example`.

## Endpoints

| Path | Purpose |
|---|---|
| `GET /.well-known/oauth-authorization-server` (and the `/mcp/oauth` variants) | Authorization-server metadata |
| `GET /mcp/oauth/jwks.json` | Public signing keys (current and next) |
| `GET /mcp/oauth/authorize` | Start sign-in. Errors are never redirected; a browser gets a readable page, other callers the RFC 6749 JSON error |
| `GET /auth/login`, `GET /auth/callback` | Normal Hub Google sign-in. An MCP sign-in passes the continuation address `<issuer>/continue/<request_id>`, which the callback consumes (it is not a route) before showing consent |
| `GET`/`POST /mcp/oauth/consent` | Consent page and decision (browser-bound, CSRF-protected) |
| `POST /mcp/oauth/token` | Code exchange and refresh (rotation with reuse detection) |
| `POST /mcp/oauth/revoke` | RFC 7009 revoke (revokes the whole session) |
| `POST /mcp/oauth/register` | Always refused: no dynamic registration |
| `POST /mcp/oauth/agent-token` | Delegated token for the Hub Agent |
| `GET /data/agent/access/verified-granted-nodes` | Live check on every tool call: admission, tool switch, live session (`X-RenPhil-MCP-Sid`), abuse trip-wire, current permissions |
| `PUT /v2/bot-management/settings`, `POST .../settings/reset`, `POST .../settings/lock` | Save, reset, take the edit lock (admin). Any View As parameter is 403 "Exit View As to ...". While another admin holds the lock, a save that only switches access off is still accepted |
| `GET /v2/bot-management/mcp/sessions` | Connected AI sessions (admin) |
| `POST /v2/bot-management/mcp/sessions/{session_id}/revoke` | Revoke one session (admin) |
| `POST /v2/bot-management/mcp/users/{user_id}/revoke-sessions` | Revoke a person's sessions, one client or all (admin) |

## Code

| File | What it holds |
|---|---|
| `app/routers/mcp_oauth.py` | The OAuth routes, refusal pages, rate-limited route class |
| `app/services/mcp_oauth_service.py` | Client registry, codes, token issue, refresh rotation, revoke, single session per provider |
| `app/services/mcp_oauth_hardening.py` | Provider ranges, token lifetimes, live-check and single-session settings, fingerprint, audit lines, configuration errors |
| `app/services/mcp_access_policy.py` | Admission (`admit_client`), readiness, tool switches, Bot Management MCP defaults |
| `app/services/mcp_oauth_rate_limit.py` | OAuth rate limits and the trusted-proxy client address |
| `app/services/mcp_oauth_keys.py` | Signing key validation and rotation |
| `app/routers/agent_access.py` | Live permission endpoint for the Agent, live session check, abuse trip-wire (per MCP day) |
| `app/services/mcp_anomaly_notifications.py` | Bell notifications when the abuse trip-wire ends a session: the person and every Hub Admin, once per person, app and day |
| `app/routers/bot_management.py` | Bot Management settings (versioned saves, edit lock), sessions list and revoke |
| `scripts/sql/mcp_oauth_create.sql`, `mcp_telemetry_actor_kind.sql`, `mcp_oauth_session_fingerprint.sql` | Additive, idempotent database scripts, applied in that order before MCP OAuth is switched on |
| `scripts/hash_mcp_client_secret.py` | Hash a confidential client's secret for `MCP_OAUTH_CLIENTS_JSON` |
| `scripts/mcp_session_lookup.py` | Map a `session=` or `family=` value from a log line to a person and client (read-only) |

## Settings production must turn on

Their code defaults are off, so set them explicitly:

- `MCP_OAUTH_REFRESH_TOKENS_ENABLED=true`. Every session control needs it:
  the session ID, the live session check, single session per provider, the
  sessions panel and revoke.
- `MCP_OAUTH_SINGLE_FAMILY_PROVIDERS` for each enabled provider.
- `MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON`, for example 1000 per provider
  (well above the MCP server's 300-query daily limit).
- `MCP_DAILY_QUOTA_TIMEZONE`, the same value as the MCP server's
  `RENPHIL_MCP_DAILY_QUOTA_TIMEZONE` (default `Asia/Beirut`). It sets the day
  of the trip-wire, its notifications and the sessions panel's "calls today".
- `MCP_OAUTH_UPSTASH_REDIS_REST_URL` and `_TOKEN`: the dedicated Upstash
  database for MCP OAuth state (rate limits, DPoP replay cache, trip-wire
  counters). Both empty uses the main `UPSTASH_REDIS_REST_*`; only one set
  makes MCP OAuth fail closed. The Bot Management edit lock stays on the main
  database.
- `TRUSTED_PROXY_CIDRS`: the load balancer subnet only. Empty means
  `X-Forwarded-For` is trusted from anyone (warning only).
- `MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON` and `MCP_OAUTH_BEARER_PROVIDERS` for
  each provider on the restricted bearer profile.

Keep `MCP_OAUTH_CONSENT_REQUIRED` at its default (`true`). Turning it off on a
public issuer is a configuration error: Hub logs an ERROR and every MCP OAuth
endpoint answers 503 until consent is back on (only a local `http://localhost`
issuer may run without it).

## Tests

Run with the placeholder settings runner (plain `pytest` fails on Settings).
The MCP-related files are `tests/test_mcp_*.py`, `test_bot_management_mcp.py`,
`test_bot_management_kill_switch.py`, `test_bot_settings_edit_lock.py`,
`test_agent_live_acl.py`, `test_agent_identity_malformed.py`,
`test_auth_callback_mcp_continuation.py`, `test_auth_login_redirects.py`,
`test_trusted_proxy_forwarded_for.py`, `test_settings_cache.py`,
`test_bot_runtime_status_auth.py` and `test_airtable_personal_context_viewer.py`:
441 tests, all passing on 3 Dec 2026 (430 at the release, plus the follow-ups:
`test_mcp_anomaly_notifications.py`, the View As tests in
`test_bot_settings_edit_lock.py` and the consent tests). `tests/conftest.py`
lifts the consent check for tests that drive the code flow directly on the
public test issuer; a test class sets `REAL_CONSENT_CHECK = True` to test it.
