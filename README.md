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
`MCP_OAUTH_CLIENT_PROVIDERS_JSON`). External clients must present a DPoP proof
at `/mcp/oauth/token`; dynamic client registration is disabled. Bot Management
(All Scopes admins) controls the master external toggle, each provider toggle
and its verification state, and the Hub Agent tool mode; admission is
re-checked on every MCP capability call. See `app/services/mcp_access_policy.py`.
`PUT /v2/bot-management/settings` requires `expected_version_id` (the active
version the form was loaded from). Saves are serialized with a row lock, and a
save based on an older version returns `409`, so a stale page can never
silently re-enable access another administrator switched off.

Schema: run the V2 Alembic chain before enabling MCP OAuth:

```bash
alembic upgrade head   # single root revision 0001_mcp_oauth
```

### Abuse protection for the public MCP OAuth endpoints

`/mcp/oauth/authorize`, `/mcp/oauth/token`, the discovery documents,
`/mcp/oauth/jwks.json` and the disabled registration routes
(`/mcp/oauth/register`, `/register`) are rate limited by
`app/services/mcp_oauth_rate_limit.py` through a route class used only by the
MCP OAuth routers. Hub Google login (`/auth/*`), session creation, access
checks, `/mcp/oauth/agent-token` (server-to-server, sync-token authenticated)
and every other Hub route are not limited.

- Shared, atomic fixed-window counters in the existing Upstash Redis (one
  `EVAL` per check; buckets are evaluated in order and a throttled caller
  does not consume the shared per-client/global buckets).
- Limits per 60 s unless noted: authorize 60/network, 600/approved client
  (60 shared for all unknown/malformed client IDs), 3000 global; token
  30/network, 300/approved client (30 unknown), 1500 global, plus at most 20
  failed exchanges per network per 10 minutes; registration 5/network, 60
  global; discovery and JWKS 120/network, 6000 global each.
- Over the limit: `429` with `Retry-After`, `Cache-Control: no-store` and
  `{"error": "temporarily_unavailable", ...}`. Store unavailable (or not
  configured) outside local development: `503` with `Retry-After: 5`. No
  in-memory fallback except for a loopback issuer without Upstash.
- Networks (IPv4 address or IPv6 /64, from the right-most
  `X-Forwarded-For` entry added by the hosting proxy) are stored only as an
  HMAC keyed from `JWT_SECRET_KEY`; client buckets are the approved provider
  name or `unknown`. No IP, email, code, token, PKCE verifier, redirect URI,
  client ID or body is written to Redis, logs or responses.
- No new environment variables.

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

Audit lines (logger `app.services.mcp_oauth_audit`, `MCP OAuth audit:
event=... category=...`) contain digests only: never a token, code, email,
client ID or IP address.

| Event | Category | Level | When |
| --- | --- | --- | --- |
| `session_fingerprint_changed` | `session` | WARNING | A refresh whose User-Agent product (`reason=user_agent`) or network class (`reason=network`: provider network from `MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON`, `outside`, or a digest of the /16 or /32 when no ranges are set) differs from the family's last use |
| `session_replaced` | `session` | WARNING | A code exchange for a `MCP_OAUTH_SINGLE_FAMILY_PROVIDERS` provider revoked the user's older families (`revoked=<count>`) |
| `session_revoked_by_admin` | `session` | INFO | `POST .../mcp/sessions/{session_id}/revoke` (`families=1` or `0`) |
| `mcp_session_denied` | `session` | WARNING | A tool call refused by the live session check or the anomaly guard |
| `anomaly_limit_exceeded` | `anomaly` | WARNING | `MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON` passed; that session is revoked |
| `refresh_reuse_detected` | `refresh_reuse` | WARNING | A rotated refresh token was replayed; the family is revoked |
| `source_network_denied` | `source_network` | WARNING | `/token` from outside the provider's source networks |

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
