-- =====================================================================
-- Hub MCP OAuth: session fingerprint columns (PostgreSQL) - idempotent
--
-- REVIEW REQUIRED before use. Apply ONLY to an approved database after
-- confirming the target host and database name. NEVER auto-run this file
-- (no CI, start-up hook or deploy step may execute it). It contains no
-- secrets and changes no rows.
--
-- Why: each refresh-token family records when it started, the first and
-- latest caller address seen at /mcp/oauth/token, the latest User-Agent and
-- the latest use (code exchange or refresh). Bot Management lists live
-- external MCP sessions from these columns
-- (GET /v2/bot-management/mcp/sessions). Evidence only: no access decision
-- reads them.
--
-- ORDER: apply this BEFORE deploying a backend version whose
-- app/db_v2/models/mcp_oauth.py declares these columns. That model selects
-- and inserts them, so without them every code exchange and refresh fails
-- (closed, 503 temporarily_unavailable) until the script is applied. Only
-- needed where mcp_oauth_refresh_tokens exists (MCP_OAUTH_REFRESH_TOKENS_ENABLED).
--
-- What it does: five nullable columns, each ADD COLUMN IF NOT EXISTS (no
-- default, so PostgreSQL only updates the catalog: no table rewrite, a
-- brief ACCESS EXCLUSIVE lock per statement). Existing families keep NULL
-- ("unknown"); nothing is backfilled or invented. Running it twice changes
-- nothing. It never drops, rewrites or deletes anything.
--
-- Usage (after review, against the approved database only):
--   psql "<approved connection string>" -v ON_ERROR_STOP=1 -f scripts/sql/mcp_oauth_session_fingerprint.sql
-- =====================================================================

BEGIN;

DO $$
BEGIN
    IF to_regclass('mcp_oauth_refresh_tokens') IS NULL THEN
        RAISE EXCEPTION 'mcp_oauth_refresh_tokens does not exist; run scripts/sql/mcp_oauth_create.sql first';
    END IF;
END
$$;

ALTER TABLE mcp_oauth_refresh_tokens ADD COLUMN IF NOT EXISTS session_started_at TIMESTAMP WITH TIME ZONE;
ALTER TABLE mcp_oauth_refresh_tokens ADD COLUMN IF NOT EXISTS first_ip TEXT;
ALTER TABLE mcp_oauth_refresh_tokens ADD COLUMN IF NOT EXISTS last_ip TEXT;
ALTER TABLE mcp_oauth_refresh_tokens ADD COLUMN IF NOT EXISTS last_user_agent VARCHAR(256);
ALTER TABLE mcp_oauth_refresh_tokens ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMP WITH TIME ZONE;

COMMIT;
