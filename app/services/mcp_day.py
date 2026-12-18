"""The MCP day: midnight to midnight in ``MCP_DAILY_QUOTA_TIMEZONE``.

The Hub counts three things per day: the abuse trip-wire
(``MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON``), its once-a-day bell
notifications and the "calls today" column of the Connected AI sessions panel.
They use the same day as the MCP server's 200/300 query quota, so the setting
must match the MCP server's ``RENPHIL_MCP_DAILY_QUOTA_TIMEZONE``.

An unknown time zone raises ``McpDayTimezoneInvalid``; it never falls back to
UTC. ``mcp_oauth_hardening.configuration_errors`` reports it, so MCP OAuth
fails closed until it is fixed.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_MCP_DAY_TIMEZONE = "Asia/Beirut"
SETTING = "MCP_DAILY_QUOTA_TIMEZONE"


class McpDayTimezoneInvalid(ValueError):
    """``MCP_DAILY_QUOTA_TIMEZONE`` does not name a loadable IANA time zone."""


@lru_cache(maxsize=8)
def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise McpDayTimezoneInvalid(f"{SETTING} is not a known IANA time zone") from exc


def timezone_name(settings: Any = None) -> str:
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    value = getattr(settings, SETTING, None)
    if value is None:
        return DEFAULT_MCP_DAY_TIMEZONE
    name = value.strip() if isinstance(value, str) else ""
    if not name:
        raise McpDayTimezoneInvalid(f"{SETTING} is empty")
    return name


def day_zone(settings: Any = None) -> ZoneInfo:
    """The configured zone. Raises ``McpDayTimezoneInvalid``."""
    return _zone(timezone_name(settings))


def day_start(now: datetime, settings: Any = None) -> datetime:
    """Start of the MCP day containing ``now``, in UTC."""
    local = now.astimezone(day_zone(settings))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def local_day(now: datetime, settings: Any = None) -> date:
    """The MCP day's calendar date (names the trip-wire counter key)."""
    return now.astimezone(day_zone(settings)).date()


def next_day_start(now: datetime, settings: Any = None) -> datetime:
    """The next MCP midnight after ``now``, in UTC (DST-safe: 23 h and 25 h days)."""
    return day_start(day_start(now, settings) + timedelta(hours=36), settings)


def is_valid(settings: Any) -> bool:
    try:
        day_zone(settings)
    except McpDayTimezoneInvalid:
        return False
    return True


__all__ = [
    "DEFAULT_MCP_DAY_TIMEZONE",
    "McpDayTimezoneInvalid",
    "day_start",
    "day_zone",
    "is_valid",
    "local_day",
    "next_day_start",
    "timezone_name",
]
