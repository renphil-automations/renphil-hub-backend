"""Hub MCP OAuth: session fingerprint columns on ``mcp_oauth_refresh_tokens``.

Same change as ``scripts/sql/mcp_oauth_session_fingerprint.sql``: five
nullable columns (when the session started, the first and latest caller
address, the latest User-Agent, the latest use). Evidence for the Bot
Management session list only; no access decision reads them.

Additive and idempotent: each column is added only when missing, so it is
safe on a database already prepared by the SQL script. No default, so
PostgreSQL only updates the catalog (no table rewrite). Existing families
keep NULL; nothing is backfilled. Apply before deploying a backend whose
model declares these columns, or every code exchange and refresh fails
closed with 503.

Revision ID: 0003_mcp_oauth_session_fingerprint
Revises: 0002_mcp_oauth_refresh_tokens
Create Date: 2026-11-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0003_mcp_oauth_session_fingerprint"
down_revision = "0002_mcp_oauth_refresh_tokens"
branch_labels = None
depends_on = None

REFRESH_TABLE = "mcp_oauth_refresh_tokens"

FINGERPRINT_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("session_started_at", sa.DateTime(timezone=True)),
    ("first_ip", sa.Text()),
    ("last_ip", sa.Text()),
    ("last_user_agent", sa.String(length=256)),
    ("last_used_at", sa.DateTime(timezone=True)),
)


def _present_columns() -> set[str]:
    return {column["name"] for column in inspect(op.get_bind()).get_columns(REFRESH_TABLE)}


def upgrade() -> None:
    present = _present_columns()
    for name, column_type in FINGERPRINT_COLUMNS:
        if name not in present:
            op.add_column(REFRESH_TABLE, sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    # Evidence only: dropping the columns loses the session list's
    # fingerprints, never a token or an access decision.
    present = _present_columns()
    with op.batch_alter_table(REFRESH_TABLE) as batch:
        for name, _column_type in reversed(FINGERPRINT_COLUMNS):
            if name in present:
                batch.drop_column(name)
