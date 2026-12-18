"""MCP follow-up of 14 Dec: the MCP day's time zone is a setting, and the
MCP OAuth state can live in its own Upstash database.

* ``MCP_DAILY_QUOTA_TIMEZONE`` (default Asia/Beirut) sets the day of the abuse
  trip-wire, its notifications and the sessions panel's "calls today". An
  unknown or empty name is a configuration error (MCP OAuth fails closed),
  never a fallback to UTC.
* ``MCP_OAUTH_UPSTASH_REDIS_REST_URL`` / ``_TOKEN`` select a dedicated
  database; both empty keeps the main ``UPSTASH_REDIS_REST_*``; one without
  the other is a configuration error and no store is built (fail closed).
"""
from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace

from app.services import mcp_day
from app.services import mcp_oauth_hardening as hardening
from app.services import mcp_oauth_rate_limit as rate_limit


def settings(**values) -> SimpleNamespace:
    return SimpleNamespace(**values)


class McpDayTests(unittest.TestCase):
    def test_default_is_beirut(self):
        now = datetime(2026, 12, 3, 21, 30, tzinfo=timezone.utc)  # 23:30 Beirut
        self.assertEqual(mcp_day.day_start(now, settings()), datetime(2026, 12, 2, 22, 0, tzinfo=timezone.utc))
        self.assertEqual(mcp_day.local_day(now, settings()), date(2026, 12, 3))

    def test_london_day(self):
        london = settings(MCP_DAILY_QUOTA_TIMEZONE="Europe/London")
        now = datetime(2026, 12, 3, 22, 30, tzinfo=timezone.utc)  # 00:30 Beirut, 22:30 London
        self.assertEqual(mcp_day.local_day(now, london), date(2026, 12, 3))
        self.assertEqual(mcp_day.day_start(now, london), datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(mcp_day.next_day_start(now, london), datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc))

    def test_next_day_start_across_dst(self):
        london = settings(MCP_DAILY_QUOTA_TIMEZONE="Europe/London")
        # 29 Mar 2026: London springs forward; the day is 23 hours long.
        now = datetime(2026, 3, 29, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(mcp_day.day_start(now, london), datetime(2026, 3, 29, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(mcp_day.next_day_start(now, london), datetime(2026, 3, 29, 23, 0, tzinfo=timezone.utc))

    def test_unknown_or_empty_zone_raises_and_is_a_configuration_error(self):
        for bad in ("Mars/Olympus", "", "   ", 5):
            with self.subTest(bad=bad):
                broken = settings(MCP_DAILY_QUOTA_TIMEZONE=bad)
                with self.assertRaises(mcp_day.McpDayTimezoneInvalid):
                    mcp_day.day_start(datetime.now(timezone.utc), broken)
                self.assertIn("MCP_DAILY_QUOTA_TIMEZONE", hardening._hardening_problems(broken))

    def test_valid_zone_is_not_a_configuration_error(self):
        self.assertNotIn("MCP_DAILY_QUOTA_TIMEZONE",
                         hardening._hardening_problems(settings(MCP_DAILY_QUOTA_TIMEZONE="Europe/London")))


class UpstashSettingsTests(unittest.TestCase):
    MAIN = dict(UPSTASH_REDIS_REST_URL="https://main.upstash.io", UPSTASH_REDIS_REST_TOKEN="main-token")

    def test_dedicated_database_wins(self):
        chosen = rate_limit.upstash_credentials(settings(
            **self.MAIN, MCP_OAUTH_UPSTASH_REDIS_REST_URL=" https://mcp.upstash.io ",
            MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN="mcp-token",
        ))
        self.assertEqual(chosen, ("https://mcp.upstash.io", "mcp-token"))

    def test_both_empty_keeps_the_main_database(self):
        for empty in (None, "", "  "):
            with self.subTest(empty=empty):
                chosen = rate_limit.upstash_credentials(settings(
                    **self.MAIN, MCP_OAUTH_UPSTASH_REDIS_REST_URL=empty, MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN=empty,
                ))
                self.assertEqual(chosen, ("https://main.upstash.io", "main-token"))
        self.assertEqual(rate_limit.upstash_credentials(settings(**self.MAIN)), ("https://main.upstash.io", "main-token"))

    def test_half_configured_fails_closed_and_is_reported(self):
        for half in (dict(MCP_OAUTH_UPSTASH_REDIS_REST_URL="https://mcp.upstash.io"),
                     dict(MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN="mcp-token")):
            with self.subTest(half=sorted(half)):
                # Even a loopback issuer gets no store: never the main DB, never memory.
                broken = settings(**self.MAIN, **half, MCP_OAUTH_ISSUER="http://localhost:8000/mcp/oauth")
                with self.assertRaises(rate_limit.UpstashSettingsInvalid):
                    rate_limit.upstash_credentials(broken)
                self.assertIsNone(rate_limit.build_store(broken))
                self.assertIn("MCP_OAUTH_UPSTASH_REDIS_REST_URL", hardening._hardening_problems(broken))

    def test_build_store_uses_the_dedicated_database(self):
        store = rate_limit.build_store(settings(
            **self.MAIN, MCP_OAUTH_UPSTASH_REDIS_REST_URL="https://mcp.upstash.io",
            MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN="mcp-token", MCP_OAUTH_ISSUER="https://hub.example/mcp/oauth",
        ))
        self.assertIsInstance(store, rate_limit.UpstashRateLimitStore)
        self.assertEqual(store._url, "https://mcp.upstash.io")

    def test_router_store_cache_follows_the_dedicated_database(self):
        from app.routers import mcp_oauth

        mcp_oauth._STORES.clear()
        self.addCleanup(mcp_oauth._STORES.clear)
        main = settings(**self.MAIN, MCP_OAUTH_ISSUER="https://hub.example/mcp/oauth")
        dedicated = settings(**self.MAIN, MCP_OAUTH_ISSUER="https://hub.example/mcp/oauth",
                             MCP_OAUTH_UPSTASH_REDIS_REST_URL="https://mcp.upstash.io",
                             MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN="mcp-token")
        half = settings(**self.MAIN, MCP_OAUTH_ISSUER="https://hub.example/mcp/oauth",
                        MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN="mcp-token")
        first = mcp_oauth._rate_limit_store(main)
        second = mcp_oauth._rate_limit_store(dedicated)
        self.assertIsNot(first, second)
        self.assertEqual(second._url, "https://mcp.upstash.io")
        self.assertIsNone(mcp_oauth._rate_limit_store(half))


if __name__ == "__main__":
    unittest.main()
