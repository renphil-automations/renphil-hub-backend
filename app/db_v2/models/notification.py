"""The ``notifications`` table (plan_thread_widget_2026-08-17.md §3.4).

Split from ``thread.py`` so a caller that only needs the discussion-board
shape isn't forced to import the notification model too.

**Phase 1 note:** this table is created now (the plan's own creation script,
§3.5, bundles all four tables together, and §9 explicitly allows it: "Table
already exists from Phase 1 if you prefer"), but nothing in Phase 1 writes
to it — no endpoint, no fan-out. Mention/comment notifications are Phase 3/4
work (plan §5.5, §7). Having the table exist early costs nothing and saves
Phase 4 a migration.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String

from app.db_v2.database import BaseV2

# Every writer sets one of these on `category`. Rows written before the
# column existed are NULL.
NOTIFICATION_CATEGORY_THREADS = "threads"
NOTIFICATION_CATEGORY_TASKS = "tasks"
NOTIFICATION_CATEGORY_AIRTABLE_SYNC = "airtable_sync"
# An AI app connection (MCP) ended by the abuse trip-wire
# (app/services/mcp_anomaly_notifications.py).
NOTIFICATION_CATEGORY_AI_CONNECTIONS = "ai_connections"


class NotificationV2(BaseV2):
    """One fan-out event. Six thread triggers: someone was @-mentioned, someone
    commented on their thread (D6's original two), an editor approved /
    rejected their pending thread (plan_thread_moderation_2026-09-18.md
    §3.2, M1 — owner-approved 2026-09-19, phase 2d), or an editor approved /
    rejected their staged edit to an approved thread
    (plan_thread_edit_versioning_2026-09-22.md §4.6/§8, phase D). Every
    trigger writes the same row shape; only `type` and who `actor_*` names
    differ. The Airtable sync adds two more (a run started / finished, v1
    plan §9), which carry no thread or component, only `link`."""

    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True, index=True)

    # The only identity key (plan §3.6) — same terms as
    # ThreadV2.author_email, and no FK to `users` for the same reasons. An
    # email change strands this row's unread notifications until
    # `scripts/repair_thread_counters.py --rekey-email` rewrites it; that
    # cost is accepted deliberately (plan §3.6, §12.10).
    recipient_email = Column(String(320), nullable=False, index=True)

    # 'mention' | 'thread_comment' (D6) | 'thread_approved' |
    # 'thread_rejected' (plan_thread_moderation §3.2, M1) |
    # 'thread_edit_approved' | 'thread_edit_rejected'
    # (plan_thread_edit_versioning §4.6/§8) | 'airtable_sync_started' |
    # 'airtable_sync_finished' (plan_airtable_sync v1 §9, C3). No CHECK — the
    # NOTIFICATION_TYPE_* constants are the source of truth, and the longest
    # value (22 chars) fits without a column change.
    type = Column(String(32), nullable=False)

    # Groups `type`s for the bell: one of the NOTIFICATION_CATEGORY_*
    # constants above. Unbounded VARCHAR, NULL on pre-existing rows.
    category = Column(String, nullable=True)

    actor_email = Column(String(320), nullable=True)
    actor_name = Column(String(255), nullable=True)

    # Navigation target resolves through this to the widget's `link`
    # (plan §1.5, §7.3). Both are set on every thread notification and NULL
    # on the Airtable sync's (v1 plan §9.1: a sync run names no widget), which
    # navigate through `link` instead.
    component_id = Column(
        Integer, ForeignKey("components.id", ondelete="CASCADE"), nullable=True
    )
    thread_id = Column(
        Integer, ForeignKey("threads.id", ondelete="CASCADE"), nullable=True
    )
    # Set only when the mention/comment that produced this notification was
    # itself a comment, not the thread's own body.
    comment_id = Column(
        Integer, ForeignKey("thread_comments.id", ondelete="CASCADE"), nullable=True
    )

    # Plain-text snippet for the panel row — produced by the bounded
    # stripper (plan §4.8), never by a markdown parser. Phase 1 writes
    # nothing here.
    excerpt = Column(String(200), nullable=True)

    # The in-app path to open, for notifications that have no thread (the
    # Airtable sync's: `/admin/access-control/airtable-sync`). NULL on thread
    # notifications, which navigate through `component_id` / `thread_id`.
    link = Column(String(512), nullable=True)

    # NULL => unread. Never DECRemented/deleted — see plan §4.5 on why the
    # unread count is derived (COUNT(*) WHERE read_at IS NULL) rather than
    # cached.
    read_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        # The panel list (plan §3.4).
        Index(
            "ix_notifications_recipient_read_created",
            "recipient_email",
            "read_at",
            created_at.desc(),
        ),
        # PARTIAL — holds only unread rows, so it stays small regardless of
        # table growth (plan §3.4, §4.5). `sqlite_where` mirrors
        # `postgresql_where` for the same reason as ThreadVoteV2's partial
        # unique indexes: real enforcement/behaviour in the test harness too.
        Index(
            "ix_notifications_recipient_unread",
            "recipient_email",
            postgresql_where=read_at.is_(None),
            sqlite_where=read_at.is_(None),
        ),
    )
