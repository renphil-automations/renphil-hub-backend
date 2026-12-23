"""get_settings() is cached per environment (load test, 2026-12-01).

Building Settings costs ~40 ms and OAuth requests called it several times
each, which capped the OAuth endpoints at a few requests per second. The
cache must stay transparent: a changed environment variable is seen at once.
"""

from __future__ import annotations

import os
import time
import unittest
from unittest import mock

from app.config import get_settings


class SettingsCacheTests(unittest.TestCase):
    def test_same_environment_returns_the_same_instance_quickly(self) -> None:
        first = get_settings()
        started = time.perf_counter()
        for _ in range(1000):
            self.assertIs(get_settings(), first)
        per_call = (time.perf_counter() - started) / 1000
        self.assertLess(per_call, 0.002, f"{per_call * 1000:.2f} ms per call")

    def test_a_changed_environment_is_seen_immediately(self) -> None:
        before = get_settings()
        with mock.patch.dict(os.environ, {"MCP_OAUTH_ISSUER": "https://changed.example/mcp/oauth"}):
            changed = get_settings()
            self.assertIsNot(changed, before)
            self.assertEqual(changed.MCP_OAUTH_ISSUER, "https://changed.example/mcp/oauth")
        restored = get_settings()
        self.assertEqual(restored.MCP_OAUTH_ISSUER, before.MCP_OAUTH_ISSUER)


class PublicDocumentBucketTests(unittest.TestCase):
    def test_jwks_and_discovery_have_no_global_bucket(self) -> None:
        # A global bucket let many addresses lock the MCP and Agent out of the
        # JWKS they need to verify tokens (load test 2026-12-01).
        from app.services import mcp_oauth_rate_limit as rate_limit

        for endpoint in ("jwks", "discovery"):
            dimensions = [bucket.dimension for bucket in rate_limit.MCP_OAUTH_RATE_LIMITS[endpoint]]
            self.assertEqual(dimensions, ["network"], endpoint)


if __name__ == "__main__":
    unittest.main()
