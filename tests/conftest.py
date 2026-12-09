"""Shared pytest fixtures for the backend suite."""
from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _direct_mcp_code_flow_on_test_issuers(request):
    """Most MCP OAuth tests drive the code flow directly (consent off) on the
    public test issuer ``https://hub.example``. In production that
    combination is a fail-closed configuration error (3 Dec follow-up), so
    it is lifted here, except for a test class that sets
    ``REAL_CONSENT_CHECK = True`` to test the check itself."""
    from app.services import mcp_oauth_hardening

    # The configuration check is cached per settings; a result computed with
    # or without this patch must not leak into another test.
    mcp_oauth_hardening._CONFIG_CACHE.clear()
    try:
        if getattr(request.instance, "REAL_CONSENT_CHECK", False):
            yield
        else:
            with patch.object(mcp_oauth_hardening, "consent_off_outside_loopback", return_value=False):
                yield
    finally:
        mcp_oauth_hardening._CONFIG_CACHE.clear()
