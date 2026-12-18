# RenPhil Hub — Backend API

Production-grade FastAPI backend for the Renaissance Philanthropy Hub.

## Features

| Feature | Endpoint prefix | Description |
|---------|----------------|-------------|
| **Google OAuth** | `/auth` | Sign-in restricted to `@renphil.org` emails |
| **Google Drive** | `/drive` | List / retrieve files from a shared Drive folder |
| **Dify.ai Chat** | `/dify` | Proxy chat queries to Dify.ai and return responses |
| **Embedded forms** | `/forms` | Proxy the form-builder service (list forms / embed info), save `form` component settings, and resolve a form component's embed URL (per-user token when required) |
| **Task Manager** | `/v2/task-manager` | List / create / update / delete the tasks (`tasks` table) linked to a `task_manager` component |
| **Health** | `/health` | Simple liveness check |

## Project structure

```
Backend/
├── app/
│   ├── main.py              # FastAPI app factory + lifespan
│   ├── config.py            # Pydantic settings (env-driven)
│   ├── dependencies.py      # DI: services, current-user auth
│   ├── models/              # Pydantic request/response schemas
│   │   ├── auth.py
│   │   ├── dify.py
│   │   └── drive.py
│   ├── routers/             # Thin HTTP layer
│   │   ├── auth.py
│   │   ├── dify.py
│   │   └── drive.py
│   ├── services/            # Business logic
│   │   ├── auth_service.py
│   │   ├── dify_service.py
│   │   └── drive_service.py
│   └── helpers/             # Utilities & clients
│       ├── exceptions.py
│       ├── google_client.py
│       └── http_client.py
├── .env.example
├── requirements.txt
├── Dockerfile
└── README.md
```

## Quick start

```bash
# 1. Clone & enter the directory
cd Backend

# 2. Create a virtual environment
python -m venv .venv && source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Copy and fill in environment variables
cp .env.example .env
# → edit .env with real credentials

# 5. Run the development server
uvicorn app.main:app --reload

# 6. Open docs
# http://localhost:8000/docs
```

## Authentication flow

1. Frontend redirects the user to `GET /auth/login`.
2. User signs in via Google and is redirected to `/auth/callback`.
3. Backend verifies the email domain is `renphil.org`, then returns a JWT.
4. Frontend stores the JWT and sends it as `Authorization: Bearer <token>` on
   all subsequent requests.
5. Protected endpoints use the `get_current_user` dependency to validate the token.

## MCP OAuth (standalone RenPhil MCP)

Hub is the OAuth issuer for the standalone RenPhil MCP. Only four callers are
ever admitted: the Hub Agent (`MCP_OAUTH_AGENT_CLIENT_ID`, delegated tokens via
the service-authenticated `/mcp/oauth/agent-token`) and exactly one approved
client each for Claude, ChatGPT and Gemini (`MCP_OAUTH_CLIENTS_JSON` +
`MCP_OAUTH_CLIENT_PROVIDERS_JSON`). External clients present a DPoP proof at
`/mcp/oauth/token`, except providers listed in `MCP_OAUTH_BEARER_PROVIDERS`
(the restricted bearer profile: short tokens, provider source ranges, rotating
refresh tokens); dynamic client registration is disabled. Bot Management
(All Scopes admins) controls the master external toggle, each provider toggle,
the per-tool switches and the Hub Agent tool mode; admission is re-checked on
every MCP capability call. See `app/services/mcp_access_policy.py`.
`PUT /v2/bot-management/settings` requires `expected_version_id` (the active
version the form was loaded from). Saves are serialized with a row lock, and a
save based on an older version returns `409`, so a stale page can never
silently re-enable access another administrator switched off. The advisory
edit lock (one admin edits at a time; its Upstash key is scoped to the
configuration database) never blocks a save or reset that only switches
access off: RenPhil AI, Hub search, Drive, External AI, a provider, or more
tools on the external disabled list. Decision: switching RenPhil AI
(`bot_enabled`) off does not stop Claude, ChatGPT or Gemini; use the External
AI switch for that.

Schema: run the V2 Alembic chain before enabling MCP OAuth:

```bash
alembic upgrade head   # root 0001_mcp_oauth -> 0002 refresh tokens -> 0003 session fingerprint
```

Without Alembic, apply the reviewed scripts in order instead:
`scripts/sql/mcp_oauth_create.sql`, then
`scripts/sql/mcp_oauth_session_fingerprint.sql`. Both are additive and
idempotent. The fingerprint columns (0003) must exist before a backend with
the current model starts, or every code exchange and refresh fails closed
with `503`.

### Abuse protection for the public MCP OAuth endpoints

`/mcp/oauth/authorize`, `/mcp/oauth/token`, the discovery documents,
`/mcp/oauth/jwks.json` and the disabled registration routes
(`/mcp/oauth/register`, `/register`) are rate limited by
`app/services/mcp_oauth_rate_limit.py` through a route class used only by the
MCP OAuth routers. `/mcp/oauth/consent` and `/mcp/oauth/revoke` count against
the authorize per-network budget. `/mcp/oauth/agent-token` (server-to-server,
sync-token authenticated) has its own per-Hub-user limit,
`MCP_OAUTH_AGENT_TOKEN_RATE_LIMIT_PER_MINUTE` (default 120). Hub Google login
(`/auth/*`), session creation, access checks and every other Hub route are
not limited.

- Shared, atomic fixed-window counters in the existing Upstash Redis (one
  `EVAL` per check; buckets are evaluated in order and a throttled caller
  does not consume the shared per-client/global buckets).
- Limits per 60 s unless noted: authorize 60/network, 600/approved client
  (60 shared for all unknown/malformed client IDs), 3000 global; token
  30/network, 300/approved client (30 unknown), 1500 global, plus at most 20
  failed code exchanges per 10 minutes: per network for requests without
  confidential client authentication (wrong/missing secret, unknown or public
  clients), and per network and client for requests that authenticated with
  the client secret, so someone without the secret on a provider's shared
  egress network cannot lock the provider out (secret guessing is still
  throttled); refresh (`grant_type=refresh_token`) has its own budget,
  30/network (`MCP_OAUTH_PROVIDER_NETWORK_REFRESH_LIMIT_PER_MINUTE` inside a
  provider's configured source network), 300/approved client, 1500 global,
  and never consumes the code-exchange lockout for a valid client (a refresh
  whose client authentication fails is recorded in the per-network failures
  bucket); registration 5/network, 60 global; discovery and JWKS
  120/network, 6000 global each.
- Over the limit: `429` with `Retry-After`, `Cache-Control: no-store` and
  `{"error": "temporarily_unavailable", ...}`. Store unavailable (or not
  configured) outside local development: `503` with `Retry-After: 5`. No
  in-memory fallback except for a loopback issuer without Upstash.
- Networks (IPv4 address or IPv6 /64, from the right-most
  `X-Forwarded-For` entry added by the hosting proxy; with
  `TRUSTED_PROXY_CIDRS`, a proxy must send ONE combined line, and more than
  one line counts as an unknown address) are stored only as an
  HMAC keyed from `JWT_SECRET_KEY`; client buckets are the approved provider
  name or `unknown`. No IP, email, code, token, PKCE verifier, redirect URI,
  client ID or body is written to Redis, logs or responses.
- Settings: `TRUSTED_PROXY_CIDRS` (the hosting proxy's addresses, so
  `X-Forwarded-For` is trusted only from them),
  `MCP_OAUTH_PROVIDER_NETWORK_REFRESH_LIMIT_PER_MINUTE` and
  `MCP_OAUTH_AGENT_TOKEN_RATE_LIMIT_PER_MINUTE`; see `.env.example`.
- Known limit, by design: failed code exchanges without client
  authentication are counted per network. Someone who can make a provider's
  backend send bad codes from its shared egress address can lock code
  exchanges from that address for 10 minutes. Confidential clients that
  authenticate are counted per network and client, so they are not affected.

### External MCP sessions (Bot Management)

A session is one refresh-token family (its id is the access token's `sid`).
Each family records a fingerprint at `/mcp/oauth/token`: when it started, the
first and latest caller address (the strict address: `X-Forwarded-For` only
from a `TRUSTED_PROXY_CIDRS` peer), the latest User-Agent (control characters
removed, at most 256 characters) and the latest use (code exchange or
refresh). Calls come from the provider's servers, so this is evidence, not
device identity, and it never decides access. Apply
`scripts/sql/mcp_oauth_session_fingerprint.sql` (additive, reviewed) before
deploying a backend that has these columns.

Endpoints (Admin with All Scopes; any View As parameter is `403`; `401`/`403`
return no data; responses are `Cache-Control: no-store`):

- `GET /v2/bot-management/mcp/sessions` returns `{"sessions": [...],
  "generated_at", "limit": 500, "truncated"}`: live (unrevoked, unexpired)
  external sessions, most recent use first, at most 500. Each has
  `session_id`, `user_id`, `user_email`, `user_name`, `provider`
  (`claude`/`chatgpt`/`gemini`, `unknown` for an unmapped client),
  `client_id`, `started_at`, `last_used_at`, `expires_at` (the current
  token's idle expiry, capped by the family's), `calls_today`, `last_ip` and
  `user_agent`. `calls_today` is the user's external MCP tool calls with that
  provider today (Asia/Beirut) from `bot_telemetry_runs` (per user and
  provider; telemetry does not record the session), or `null` when the
  telemetry cannot be read. Sessions issued before the fingerprint columns
  have `null` fingerprint fields and `started_at` from their oldest surviving
  row.
- `POST /v2/bot-management/mcp/sessions/{session_id}/revoke` revokes exactly
  that session: `{"revoked": 1}`, or `{"revoked": 0}` when already revoked
  (idempotent); unknown or malformed id `404`. The user's other sessions stay
  live.
- `POST /v2/bot-management/mcp/users/{user_id}/revoke-sessions` (optional
  `{"client_kind": ...}`) revokes all of one user's external sessions.

An access token never outlives its session: its lifetime is capped at the
refresh row's idle and absolute expiry, and a refresh idle lifetime shorter
than the access-token lifetime (globally or in
`MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON`) is a configuration error.
`MCP_OAUTH_CONSENT_REQUIRED=false` is for local development; on a non-local
issuer it is a configuration error: Hub logs an ERROR and every MCP OAuth
endpoint answers 503 (fail closed). Switching a provider off revokes the
families of every client mapped to it. The anomaly daily counter counts only
calls that passed admission and the live session check, per Asia/Beirut day;
when it trips, the person and every Hub Admin get a bell notification
(category `ai_connections`, `app/services/mcp_anomaly_notifications.py`),
once per person, app and day.

The live session check is always on while `MCP_OAUTH_REFRESH_TOKENS_ENABLED`
is on (and an external client is mapped): every external tool call must carry
the token's `sid` (`X-RenPhil-MCP-Sid`, forwarded by the Agent) naming a live
family, so revoking a session (RFC 7009 `/revoke`, Bot Management, a provider
switch-off, the anomaly guard) stops its access tokens on the next call.
`MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED=false` is ignored with a start-up
WARNING. The Hub Agent's own tokens are never checked.

Invalid MCP OAuth configuration (a missing or non-HTTPS issuer outside
loopback, an unparsable `MCP_OAUTH_CLIENTS_JSON`, a mapped client without
valid redirect URIs, an imprecise `TRUSTED_PROXY_CIDRS`, any invalid
hardening JSON, or a `MCP_OAUTH_BEARER_PROVIDERS` provider whose access-token
lifetime exceeds 600 s) never stops Hub from starting. Start-up logs one
ERROR (logger `app.services.mcp_oauth_hardening`, `MCP OAuth configuration
is invalid ... settings=<names>`, never values), and until it is fixed every
MCP OAuth endpoint answers `503` and external clients are refused on the live
ACL (`reason=configuration_invalid`). Only the numeric bounds
(`MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS` 60..3600, `MCP_OAUTH_CODE_TTL_SECONDS`
30..600, the refresh lifetimes and rate limits) still refuse to start.

Audit lines (logger `app.services.mcp_oauth_audit`, `MCP OAuth audit:
event=... category=...`) contain digests only: never a token, code, email,
client ID or IP address. Lines about a session carry `family=` (keyed
digest) and `session=` (unkeyed `sha256("renphil-mcp-session:" + sid)[:16]`,
the same value the MCP server logs) and `user=` (keyed digest of the Hub
user id).

| Event | Category | Level | When |
| --- | --- | --- | --- |
| `session_fingerprint_changed` | `session` | WARNING | A refresh whose User-Agent product (`reason=user_agent`) or network class (`reason=network`: provider network from `MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON`, `outside`, or a digest of the /16 or /32 when no ranges are set) differs from the family's last use |
| `session_replaced` | `session` | WARNING | A code exchange for a `MCP_OAUTH_SINGLE_FAMILY_PROVIDERS` provider revoked the user's older families (`revoked=<count>`) |
| `session_revoked_by_admin` | `session` | INFO | `POST .../mcp/sessions/{session_id}/revoke` (`families=1` or `0`) |
| `mcp_session_denied` | `session` | WARNING | A tool call refused by the live session check or the anomaly guard |
| `anomaly_limit_exceeded` | `anomaly` | WARNING | `MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON` passed; that session is revoked and the person and the Hub Admins are notified in the bell |
| `refresh_reuse_detected` | `refresh_reuse` | WARNING | A rotated refresh token was replayed; the family is revoked |
| `source_network_denied` | `source_network` | WARNING | `/token` from outside the provider's source networks |
| `family_revoked` | - | INFO (WARNING for `reuse`/`anomaly`) | A session was revoked (`reason=`, `rows=`) |
| `oauth_request_refused` | `oauth` | WARNING | Any refused Hub OAuth request: `endpoint=` (`authorize`, `token`, `revoke`, `agent-token`, ...), `reason=` (`throttled`, `client_auth_failed`, `invalid_grant`, `dpop_required`/`dpop_invalid`/`dpop_replayed`, `storage_unavailable` with `error=` type names only, `configuration_invalid`, or an admission reason such as `provider_disabled`), `client_kind=` |
| `mcp_client_denied` | `admission` | WARNING | A tool call refused by client admission (`external_disabled`, `provider_disabled`, `unknown_client`, `not_configured`, `hub_ai_disabled`, `configuration_invalid`) |
| `mcp_tool_denied` | `tool` | WARNING | A tool switched off in Bot Management, unknown or unnamed (`tool=`) |
| `agent_acl_denied` | `identity` | WARNING | Live ACL refused a user who has not signed in to Hub |

### Monitoring: from a log line to a person

Hub and MCP log lines name no one. To act on an MCP line such as
`category=token_freshness`, `category=subject_binding` or
`category=daily_quota_exceeded`, or a Hub `refresh_reuse` / `anomaly` /
`session` line, take its `session=` (or Hub's `family=`) value and run, in
the backend with that environment's normal settings:

```bash
python scripts/mcp_session_lookup.py <session-or-family-value>
```

It is read-only (scans `mcp_oauth_refresh_tokens` family ids and hashes each)
and prints the session's client, provider, user email and its created /
last-used / revoked / expiry timestamps; never a token, hash, IP or user
agent. A family that has expired and been purged is not found. Revoke from
Bot Management (Connected AI sessions), not from the script.

`MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON` is the high abuse trip-wire (for
example `{"claude": 1000}`); the normal daily quota (warn at 200, block at
300) is enforced at the MCP server.

Tests for this feature (`tests/test_mcp_oauth_*.py`,
`tests/test_mcp_access_policy.py`, `tests/test_bot_management_mcp.py`) are
tracked; run them with `python -m pytest tests/ -q`.

## Environment variables

See [`.env.example`](.env.example) for the full list with descriptions.

## Docker

```bash
docker build -t renphil-hub-api .
docker run -p 8000:8000 --env-file .env renphil-hub-api
```
