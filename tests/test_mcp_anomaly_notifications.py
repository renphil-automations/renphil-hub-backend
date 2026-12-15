"""Bell notifications when the MCP abuse trip-wire ends an AI session
(follow-up of 3 Dec: the hook was a no-op and the day was the UTC day).

The person and every Hub Admin get one notification, at most once per person,
app and Asia/Beirut day; the text names people and apps, never tokens or
session IDs; a failure never raises.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db_v2.database import BaseV2
from app.db_v2.models import component as _component, thread as _thread  # noqa: F401  (FK targets)
from app.db_v2.models.notification import NotificationV2
from app.db_v2.models.user import UserV2
from app.services import mcp_anomaly_notifications as notes

# 2026-12-03 21:30 UTC = 23:30 in Beirut (UTC+2 in winter).
LATE_EVENING = datetime(2026, 12, 3, 21, 30, tzinfo=timezone.utc)


class AnomalyNotificationTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://")
        BaseV2.metadata.create_all(engine, tables=[UserV2.__table__, NotificationV2.__table__])
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        self.member = UserV2(name="Member Person", work_email="Member.Person@renphil.org")
        self.admin = UserV2(name="Admin One", work_email="admin.one@renphil.org")
        self.alias_admin = UserV2(name="Admin Two", alias_email="admin.two@renphil.org")
        self.db.add_all([self.member, self.admin, self.alias_admin])
        self.db.commit()
        admins = {self.admin.id, self.alias_admin.id}
        patcher = patch("app.services.rbac_graph_service.hub_admin_user_ids", return_value=admins)
        patcher.start()
        self.addCleanup(patcher.stop)

    def rows(self):
        return [(row.recipient_email, row.type, row.category, row.excerpt, row.link)
                for row in self.db.query(NotificationV2).order_by(NotificationV2.id)]

    def test_the_person_and_every_admin_are_notified(self):
        written = notes.notify_session_ended_for_anomaly(
            self.db, provider="claude", email=" MEMBER.person@renphil.org ", limit=1000, now=LATE_EVENING,
        )
        self.assertEqual(written, 3)
        admin_text = ("Member Person's Claude connection to RenPhil Hub was ended after unusually many "
                      "requests today (over 1000 tool calls).")
        self.assertEqual(self.rows(), [
            ("member.person@renphil.org", "mcp_session_ended", "ai_connections",
             "Your Claude connection to RenPhil Hub was ended after unusually many requests today. "
             "Connect Claude to RenPhil Hub again to continue.", None),
            ("admin.one@renphil.org", "mcp_session_ended", "ai_connections", admin_text, "/admin/bot-management"),
            ("admin.two@renphil.org", "mcp_session_ended", "ai_connections", admin_text, "/admin/bot-management"),
        ])
        for row in self.rows():
            self.assertLessEqual(len(row[3]), 200)

    def test_an_admin_whose_own_session_ended_gets_one_note(self):
        notes.notify_session_ended_for_anomaly(self.db, provider="chatgpt", email="admin.one@renphil.org",
                                               limit=None, now=LATE_EVENING)
        recipients = [row[0] for row in self.rows()]
        self.assertEqual(recipients, ["admin.one@renphil.org", "admin.two@renphil.org"])
        self.assertTrue(self.rows()[1][3].endswith("ChatGPT connection to RenPhil Hub was ended after unusually many requests today."))

    def test_once_per_person_app_and_beirut_day(self):
        first = notes.notify_session_ended_for_anomaly(self.db, provider="claude", email="member.person@renphil.org",
                                                       limit=5, now=LATE_EVENING)
        again = notes.notify_session_ended_for_anomaly(self.db, provider="claude", email="member.person@renphil.org",
                                                       limit=5, now=LATE_EVENING + timedelta(minutes=20))
        other_app = notes.notify_session_ended_for_anomaly(self.db, provider="gemini", email="member.person@renphil.org",
                                                           limit=5, now=LATE_EVENING + timedelta(minutes=21))
        # 22:30 UTC = 00:30 in Beirut: a new day, so a new note.
        next_day = notes.notify_session_ended_for_anomaly(self.db, provider="claude", email="member.person@renphil.org",
                                                          limit=5, now=LATE_EVENING + timedelta(hours=1))
        self.assertEqual((first, again, other_app, next_day), (3, 0, 3, 3))

    def test_the_day_follows_mcp_daily_quota_timezone(self):
        # 21:30 UTC is 23:30 in Beirut but already the next day's 21:30 in London;
        # with London the note an hour later is the same day, so none is sent.
        london = SimpleNamespace(MCP_DAILY_QUOTA_TIMEZONE="Europe/London")
        with patch("app.config.get_settings", return_value=london):
            first = notes.notify_session_ended_for_anomaly(self.db, provider="claude", email="member.person@renphil.org",
                                                           limit=5, now=LATE_EVENING)
            later = notes.notify_session_ended_for_anomaly(self.db, provider="claude", email="member.person@renphil.org",
                                                           limit=5, now=LATE_EVENING + timedelta(hours=1))
            after_midnight = notes.notify_session_ended_for_anomaly(
                self.db, provider="claude", email="member.person@renphil.org", limit=5,
                now=datetime(2026, 12, 4, 0, 10, tzinfo=timezone.utc))
        self.assertEqual((first, later, after_midnight), (3, 0, 3))

    def test_a_failure_is_logged_and_never_raised(self):
        with patch.object(self.db, "commit", side_effect=RuntimeError("db down")),                 self.assertLogs(notes.logger, level="WARNING") as logs:
            written = notes.notify_session_ended_for_anomaly(self.db, provider="claude",
                                                             email="member.person@renphil.org", limit=5, now=LATE_EVENING)
        self.assertEqual(written, 0)
        self.assertIn("MCP anomaly notification failed: RuntimeError", logs.output[0])
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
