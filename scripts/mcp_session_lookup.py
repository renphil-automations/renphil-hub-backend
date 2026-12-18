"""Map an MCP session reference from a log line to the session (read-only).

Hub and MCP log lines never carry a person or a token. A line about an MCP
session (refresh family) carries one of:

* ``session=<16 hex>``: unkeyed ``sha256("renphil-mcp-session:" + sid)``,
  logged by both Hub and the MCP server (``category=token_freshness``,
  ``subject_binding``, ``daily_quota_exceeded``, ...);
* ``family=<16 hex>``: Hub's keyed digest of the same family (needs this
  environment's ``JWT_SECRET_KEY``, so run it against the right environment).

Usage (from the backend directory, with the environment's normal settings):

    python scripts/mcp_session_lookup.py <session-or-family-ref>

It scans the family ids in ``mcp_oauth_refresh_tokens``, hashes each, and
prints the matching family's client, provider, user email and its created /
last-used / revoked / expiry timestamps. It never prints a token, token hash,
DPoP key, IP address or user agent, and it never writes: the transaction is
read-only and rolled back. Revoke a session from Bot Management (MCP
connections, Connected AI sessions), not from here.

Exit codes: 0 found, 1 not found (e.g. already purged after expiry), 2 bad
input.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_REF = re.compile(r"[0-9a-f]{16}")


def find_family(db, ref: str) -> dict[str, object] | None:
    """The family whose ``session_ref`` or ``family_ref`` equals ``ref``."""
    from sqlalchemy import func

    from app.db_v2.models.mcp_oauth import McpOAuthRefreshTokenV2 as Row
    from app.services.mcp_oauth_hardening import family_ref, session_ref

    match = None
    for (family_id,) in db.query(Row.family_id).distinct().yield_per(1000):
        if ref in (session_ref(family_id), family_ref(family_id)):
            match = family_id
            break
    if match is None:
        return None
    latest = db.query(Row).filter(Row.family_id == match).order_by(Row.id.desc()).first()
    started, last_used, revoked = db.query(
        func.min(Row.created_at), func.max(func.coalesce(Row.last_used_at, Row.created_at)), func.max(Row.revoked_at),
    ).filter(Row.family_id == match).one()
    return {
        "session": session_ref(match),
        "family": family_ref(match),
        "client_id": latest.client_id,
        "provider": _provider(latest.client_id),
        "user_email": latest.user_email,
        "user_id": latest.user_subject,
        "created_at": latest.session_started_at or started,
        "last_used_at": max(value for value in (last_used, latest.created_at) if value is not None),
        "revoked_at": latest.revoked_at or revoked,
        "status": "revoked" if latest.revoked_at is not None else ("rotated" if latest.used_at is not None else "current token unused"),
        "idle_expires_at": latest.expires_at,
        "family_expires_at": latest.family_expires_at,
    }


def _provider(client_id: str) -> str:
    try:
        from app.config import get_settings
        from app.services.mcp_access_policy import load_approved_clients

        return load_approved_clients(get_settings()).provider_for(client_id) or "not mapped"
    except Exception:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    ref = args[0].strip().lower() if len(args) == 1 else ""
    if ref.startswith(("session=", "family=")):
        ref = ref.split("=", 1)[1]
    if not _REF.fullmatch(ref):
        print("usage: python scripts/mcp_session_lookup.py <16-hex session= or family= value>", file=sys.stderr)
        return 2
    from sqlalchemy import text

    from app.db_v2.database import SessionLocalV2

    db = SessionLocalV2()
    try:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET TRANSACTION READ ONLY"))
        found = find_family(db, ref)
    finally:
        db.rollback()
        db.close()
    if found is None:
        print("No refresh family matches (unknown, or purged after it expired).")
        return 1
    width = max(len(name) for name in found)
    for name, value in found.items():
        print(f"{name.ljust(width)}  {value if value is not None else '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
