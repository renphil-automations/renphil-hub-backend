"""Hardening for external MCP OAuth clients (Claude first).

Everything here is off by default (an empty setting changes nothing), except
the live session check, which is on whenever refresh tokens are on for an
external client (see ``session_live_check_enabled``).

* Provider source networks (``MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON``): a
  provider listed there may only use ``/token`` (code exchange and refresh)
  from inside its CIDRs. The caller address is resolved strictly: the direct
  peer, or, only when that peer is a ``TRUSTED_PROXY_CIDRS`` proxy, the
  right-most ``X-Forwarded-For`` hop that is not itself a trusted proxy. A
  malformed hop or an all-trusted chain yields no address (deny). The CIDR
  rules match the MCP server's ``network.py``: strict parsing (host bits set
  is an error) and nothing broader than /16 (IPv4) or /32 (IPv6).
* Per-provider token lifetimes (``MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON``):
  the access-token lifetime may differ from the global one (at most 3600 s,
  and at most 600 s for a ``MCP_OAUTH_BEARER_PROVIDERS`` provider, the MCP
  server's ``RENPHIL_MCP_BEARER_MAX_TOKEN_LIFETIME_SECONDS`` default); the
  refresh lifetimes may only be shorter than the global ones.
* One active refresh family per (user, client)
  (``MCP_OAUTH_SINGLE_FAMILY_PROVIDERS``).
* Daily tool-call anomaly limits (``MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON``),
  the high abuse trip-wire (the normal daily quota is enforced at the MCP
  server).
* Session fingerprint helpers (strict caller address, User-Agent): evidence
  for Bot Management and the ``session_fingerprint_changed`` audit, never an
  access decision.
* Structured audit log lines. They never contain a token, a code, an email or
  an IP address: users and refresh families appear only as keyed HMAC
  digests under a key derived from the server-only ``JWT_SECRET_KEY``.

Parsers raise ``ValueError``. Invalid MCP OAuth configuration never stops
Hub from starting: ``configuration_errors`` names the invalid settings (never
their values), start-up logs them once at ERROR
(``log_startup_configuration``), and while any remain every MCP OAuth
endpoint and the external-client live ACL refuse (fail closed). The runtime
accessors never raise either: an invalid value there fails closed too.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from app.services.mcp_access_policy import EXTERNAL_PROVIDERS

logger = logging.getLogger("app.services.mcp_oauth_audit")

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# Same floor as renphil_hub_mcp.network (MIN_IPV4_PREFIX / MIN_IPV6_PREFIX):
# real provider egress ranges are far narrower (Anthropic /20-/21).
MIN_IPV4_PREFIX = 16
MIN_IPV6_PREFIX = 32

# Hard ceiling for a per-provider access-token lifetime (seconds): the same
# as the global MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS ceiling and the MCP
# server's RENPHIL_MCP_OAUTH_MAX_TOKEN_LIFETIME_SECONDS default.
MAX_PROVIDER_ACCESS_TOKEN_TTL_SECONDS = 3600
# Ceiling for any MCP_OAUTH_BEARER_PROVIDERS provider's effective access-token
# lifetime: the MCP server refuses longer unbound tokens by default
# (RENPHIL_MCP_BEARER_MAX_TOKEN_LIFETIME_SECONDS=600). The two must agree.
MAX_BEARER_ACCESS_TOKEN_TTL_SECONDS = 600
_POLICY_FIELDS = ("access_token_ttl_seconds", "refresh_idle_seconds", "refresh_family_max_seconds")
_POLICY_MINIMUMS = {"access_token_ttl_seconds": 60, "refresh_idle_seconds": 300, "refresh_family_max_seconds": 3600}

# Access-token ``sid`` claim and the header the Agent forwards it in.
SID_CLAIM = "sid"
SID_HEADER = "X-RenPhil-MCP-Sid"
_SID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")

_AUDIT_KEY_LABEL = b"renphil-hub-mcp-oauth-audit-v1"
_SESSION_REF_LABEL = b"renphil-mcp-session:"

config_logger = logging.getLogger("app.services.mcp_oauth_hardening")


class McpOAuthHardeningConfigError(RuntimeError):
    """Invalid hardening configuration (a cross-field rule).

    Never raised at settings load (``configuration_errors`` reports it and
    MCP OAuth fails closed). Not a ``ValueError``, so pydantic would never
    render the settings object (and its secrets) if it ever were.
    """


# ── Parsing (settings validation) ─────────────────────────────────────────


def _json_object(raw: object, setting: str) -> dict:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if not isinstance(raw, str):
        raise ValueError(f"{setting} must be a JSON object.")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{setting} is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{setting} must be a JSON object.")
    for key in data:
        if key not in EXTERNAL_PROVIDERS:
            raise ValueError(f"{setting} may only name: " + ", ".join(EXTERNAL_PROVIDERS) + ".")
    return data


def is_too_broad(network: IPNetwork) -> bool:
    minimum = MIN_IPV4_PREFIX if network.version == 4 else MIN_IPV6_PREFIX
    return network.prefixlen < minimum


def parse_provider_source_cidrs(raw: object) -> dict[str, tuple[IPNetwork, ...]]:
    """``{"claude": ["160.79.104.0/21", ...]}`` -> parsed networks.

    Each listed provider needs a non-empty list. Parsing is strict (host bits
    set is an error, never silently widened) and ranges broader than /16
    (IPv4) or /32 (IPv6) are refused, as in the MCP server.
    """
    setting = "MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON"
    parsed: dict[str, tuple[IPNetwork, ...]] = {}
    for provider, values in _json_object(raw, setting).items():
        if not isinstance(values, list) or not values:
            raise ValueError(f"{setting}: {provider} needs a non-empty list of CIDRs.")
        networks: list[IPNetwork] = []
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{setting}: {provider} contains an invalid IP network.")
            try:
                network = ipaddress.ip_network(value.strip(), strict=True)
            except ValueError as exc:
                raise ValueError(f"{setting}: {provider} contains an invalid IP network: {value.strip()!r}.") from exc
            if is_too_broad(network):
                raise ValueError(
                    f"{setting}: {provider} range {value.strip()!r} is too broad "
                    f"(at most /{MIN_IPV4_PREFIX} IPv4 or /{MIN_IPV6_PREFIX} IPv6)."
                )
            networks.append(network)
        parsed[provider] = tuple(networks)
    return parsed


def parse_provider_set(raw: object, setting: str) -> frozenset[str]:
    """Comma-separated subset of claude,chatgpt,gemini; unknown names raise."""
    if raw is None:
        return frozenset()
    if not isinstance(raw, str):
        raise ValueError(f"{setting} must be a comma-separated string.")
    names = [item.strip() for item in raw.split(",") if item.strip()]
    if any(name not in EXTERNAL_PROVIDERS for name in names):
        raise ValueError(f"{setting} may only contain: " + ", ".join(EXTERNAL_PROVIDERS) + ".")
    return frozenset(names)


@dataclass(frozen=True)
class TokenLifetimes:
    """Effective lifetimes for one issuance (seconds)."""

    access_token_ttl_seconds: int
    refresh_idle_seconds: int
    refresh_family_max_seconds: int


def parse_provider_token_policy(raw: object) -> dict[str, dict[str, int]]:
    """``{"claude": {"access_token_ttl_seconds": 300, ...}}``; shape and
    absolute bounds (access token 60..3600 s).

    Rules that depend on other settings are checked separately
    (``check_provider_token_policy``, ``configuration_errors``).
    """
    setting = "MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON"
    parsed: dict[str, dict[str, int]] = {}
    for provider, policy in _json_object(raw, setting).items():
        if not isinstance(policy, dict):
            raise ValueError(f"{setting}: {provider} must be an object.")
        entry: dict[str, int] = {}
        for field, value in policy.items():
            if field not in _POLICY_FIELDS:
                raise ValueError(f"{setting}: {provider} has an unknown field {field!r}.")
            if not isinstance(value, int) or isinstance(value, bool) or value < _POLICY_MINIMUMS[field]:
                raise ValueError(f"{setting}: {provider}.{field} must be an integer >= {_POLICY_MINIMUMS[field]}.")
            entry[field] = value
        if entry.get("access_token_ttl_seconds", 0) > MAX_PROVIDER_ACCESS_TOKEN_TTL_SECONDS:
            raise ValueError(f"{setting}: {provider}.access_token_ttl_seconds may be at most {MAX_PROVIDER_ACCESS_TOKEN_TTL_SECONDS}.")
        parsed[provider] = entry
    return parsed


def check_provider_token_policy(policy: dict[str, dict[str, int]], *, access_ttl: int, idle: int, family: int) -> None:
    """Per-provider refresh lifetimes must be <= the global ones.

    The access-token lifetime is deliberately not coupled to the global
    MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS. That coupling only made the policy
    "shorten only"; it bounded nothing the MCP server relies on (the MCP
    enforces its own maximum, 3600 s, and 600 s for bearer tokens), and
    revocation no longer waits for expiry (live session check). The
    absolute ceilings (3600 s; 600 s for bearer providers) keep it safe.
    ``access_ttl`` is accepted for compatibility and unused.
    """
    del access_ttl
    globals_ = {"refresh_idle_seconds": idle, "refresh_family_max_seconds": family}
    for provider, entry in policy.items():
        for field, value in entry.items():
            if field in globals_ and value > globals_[field]:
                raise McpOAuthHardeningConfigError(
                    f"MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON: {provider}.{field} may not exceed the global value."
                )


def parse_anomaly_limits(raw: object) -> dict[str, int]:
    """``{"claude": 2000}``: max tool calls per user per UTC day."""
    setting = "MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON"
    parsed: dict[str, int] = {}
    for provider, value in _json_object(raw, setting).items():
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 10_000_000:
            raise ValueError(f"{setting}: {provider} must be an integer between 1 and 10000000.")
        parsed[provider] = value
    return parsed


# ── Runtime accessors (never raise; invalid fails closed) ─────────────────


class _Invalid:
    """Marker: the configured value is invalid; deny."""


INVALID = _Invalid()


def provider_source_networks(settings: Any) -> dict[str, tuple[IPNetwork, ...]] | _Invalid:
    try:
        return parse_provider_source_cidrs(getattr(settings, "MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON", "") or "")
    except ValueError:
        return INVALID


def single_family_providers(settings: Any) -> frozenset[str]:
    try:
        return parse_provider_set(getattr(settings, "MCP_OAUTH_SINGLE_FAMILY_PROVIDERS", "") or "", "MCP_OAUTH_SINGLE_FAMILY_PROVIDERS")
    except ValueError:
        # Fail closed toward fewer live sessions: treat every provider as single-family.
        return frozenset(EXTERNAL_PROVIDERS)


def anomaly_limit(settings: Any, provider: str | None) -> int | None | _Invalid:
    try:
        limits = parse_anomaly_limits(getattr(settings, "MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON", "") or "")
    except ValueError:
        return INVALID
    return limits.get(provider) if provider else None


def token_lifetimes(settings: Any, provider: str | None, *, access_ttl: int, idle: int, family: int) -> TokenLifetimes:
    """Effective lifetimes for ``provider``: the global ones with that
    provider's policy applied. The policy's access-token lifetime replaces
    the global one (60..3600 s by the parser; at most 600 s for a bearer
    provider, enforced by ``configuration_errors``); refresh lifetimes are
    only ever shortened. An invalid policy (MCP OAuth refuses every request
    then anyway) uses the shortest safe values."""
    base = TokenLifetimes(access_ttl, idle, family)
    try:
        policy = parse_provider_token_policy(getattr(settings, "MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON", "") or "")
    except ValueError:
        return TokenLifetimes(min(access_ttl, 60), min(idle, 300), min(family, 3600))
    entry = policy.get(provider or "", {})
    if not entry:
        return base
    family_value = min(family, entry.get("refresh_family_max_seconds", family))
    access_value = entry.get("access_token_ttl_seconds", access_ttl)
    return TokenLifetimes(
        access_token_ttl_seconds=max(60, min(int(access_value), MAX_PROVIDER_ACCESS_TOKEN_TTL_SECONDS)),
        refresh_idle_seconds=min(idle, entry.get("refresh_idle_seconds", idle), family_value),
        refresh_family_max_seconds=family_value,
    )


def _external_clients_mapped(settings: Any) -> bool:
    try:
        from app.services.mcp_access_policy import load_approved_clients

        return bool(load_approved_clients(settings).provider_by_client)
    except Exception:
        return True  # unknown: assume external clients exist (check stays on)


def session_live_check_enabled(settings: Any) -> bool:
    """Whether external access tokens need a live refresh family (``sid``).

    ON whenever ``MCP_OAUTH_REFRESH_TOKENS_ENABLED`` is on and at least one
    external client is mapped, so RFC 7009 /revoke, the admin "revoke
    sessions", a provider switch-off and anomaly revocation stop
    already-issued access tokens on their next tool call instead of at
    expiry. ``MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED=false`` cannot turn it
    off (start-up logs a WARNING that it is ignored): with refresh tokens
    on, every external access token carries a ``sid``, so there is no safe
    reason to skip it. Without refresh tokens there are no sessions to check
    (and ``true`` is a configuration error, see ``configuration_errors``).
    The Hub Agent's own tokens are never checked (see agent_access).
    """
    if getattr(settings, "MCP_OAUTH_REFRESH_TOKENS_ENABLED", False) is not True:
        return False
    return _external_clients_mapped(settings)


def session_ref(sid: object) -> str:
    """Short, UNKEYED reference to a refresh family (``sid``) for log lines.

    ``sha256(b"renphil-mcp-session:" + sid)[:16]``: the MCP server, which has
    no Hub secret, logs the same value, so its token-theft and quota lines
    can be joined to Hub's (``scripts/mcp_session_lookup.py`` maps it to a
    person). Unkeyed on purpose: ``sid`` is a 128-bit random value, so the
    hash reveals nothing and cannot be reversed by guessing.
    """
    text = str(sid or "")
    if not text:
        return "none"
    return hashlib.sha256(_SESSION_REF_LABEL + text.encode("utf-8")).hexdigest()[:16]


def is_valid_sid(value: object) -> bool:
    return isinstance(value, str) and _SID_RE.fullmatch(value) is not None


# ── Caller address (strict trusted-proxy rule) ────────────────────────────


def _address(value: object) -> IPAddress | None:
    try:
        text = str(value or "").strip()
        if text.startswith("[") and "]" in text:  # [IPv6]:port
            text = text[1:text.index("]")]
        elif text.count(":") == 1:  # IPv4:port
            host, _, port = text.partition(":")
            if not port.isascii() or not port.isdigit():
                return None
            text = host
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def _inside(address: IPAddress | None, networks) -> bool:
    return address is not None and any(address.version == network.version and address in network for network in networks)


def strict_client_address(*, forwarded_for: str | list[str] | tuple[str, ...] | None, peer_host: str | None, trusted_proxies) -> IPAddress | None:
    """Caller address, or ``None`` when it cannot be determined safely.

    Unlike the rate limiter's bucketing rule, ``X-Forwarded-For`` is never
    used unless the direct peer is a configured trusted proxy.
    ``forwarded_for`` may be every ``X-Forwarded-For`` header line (a list,
    ``request.headers.getlist``): a trusted proxy must send exactly one
    combined line, so more than one is ambiguous and yields ``None`` (deny),
    the MCP server's rule (``resolve_caller_network``).
    """
    trusted = tuple(trusted_proxies or ())
    peer = _address(peer_host)
    if peer is None or not trusted or not _inside(peer, trusted):
        return peer
    if isinstance(forwarded_for, (list, tuple)):
        if len(forwarded_for) > 1:
            return None
        forwarded_for = forwarded_for[0] if forwarded_for else None
    hops = [hop.strip() for hop in str(forwarded_for or "").split(",") if hop.strip()]
    for hop in reversed(hops):
        address = _address(hop)
        if address is None:
            return None  # a malformed hop: refuse to guess
        if not _inside(address, trusted):
            return address
    return None  # only trusted hops: the real client is unknown


def trusted_proxies(settings: Any) -> tuple:
    networks = getattr(settings, "trusted_proxy_networks", None)
    if networks is not None:
        return tuple(networks)
    raw = getattr(settings, "TRUSTED_PROXY_CIDRS", "") or ""
    try:
        from app.config import _parse_cidrs

        return _parse_cidrs(raw)
    except Exception:
        return ()


def address_in(address: IPAddress | None, networks) -> bool:
    return _inside(address, networks)


# Trusted proxies are listed precisely (same rule as the MCP server's
# RENPHIL_MCP_TRUSTED_PROXY_CIDRS): the load balancer's own subnet, never a
# whole VPC or cluster range, since any other workload in that range could
# connect directly and forge X-Forwarded-For. Loopback is exempt (local).
MIN_TRUSTED_PROXY_IPV4_PREFIX = 16
MIN_TRUSTED_PROXY_IPV6_PREFIX = 48


def trusted_proxy_cidrs_problem(raw: object) -> str | None:
    """Why ``TRUSTED_PROXY_CIDRS`` is unsafe for MCP OAuth, or ``None``.

    Strict parsing (host bits set is an error, never silently widened) and
    nothing broader than /16 (IPv4) or /48 (IPv6) except loopback. The value
    is never part of the answer. Malformed entries already fail settings
    validation, as before."""
    for entry in str(raw or "").split(","):
        value = entry.strip()
        if not value:
            continue
        try:
            network = ipaddress.ip_network(value, strict=True)
        except ValueError:
            return "invalid_or_host_bits_set"
        if network.is_loopback:
            continue
        minimum = MIN_TRUSTED_PROXY_IPV4_PREFIX if network.version == 4 else MIN_TRUSTED_PROXY_IPV6_PREFIX
        if network.prefixlen < minimum:
            return "too_broad"
    return None


# ── Configuration check (fail closed, never crash Hub) ────────────────────


_CONFIG_FIELDS = (
    "MCP_OAUTH_ENABLED", "MCP_OAUTH_ISSUER", "MCP_OAUTH_CLIENTS_JSON", "MCP_OAUTH_CLIENT_PROVIDERS_JSON",
    "MCP_OAUTH_AGENT_CLIENT_ID", "MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS", "MCP_OAUTH_REFRESH_TOKEN_IDLE_SECONDS",
    "MCP_OAUTH_REFRESH_FAMILY_MAX_SECONDS", "MCP_OAUTH_REFRESH_TOKENS_ENABLED", "MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED",
    "MCP_OAUTH_BEARER_PROVIDERS", "MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON", "MCP_OAUTH_SINGLE_FAMILY_PROVIDERS",
    "MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON", "MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON", "TRUSTED_PROXY_CIDRS",
    "MCP_OAUTH_CONSENT_REQUIRED", "MCP_DAILY_QUOTA_TIMEZONE", "MCP_OAUTH_UPSTASH_REDIS_REST_URL",
    "MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN",
)


def _int_setting(settings: Any, name: str, default: int) -> int:
    value = getattr(settings, name, default)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _loopback_issuer(issuer: object) -> bool:
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(issuer or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return parts.scheme == "http" and (host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost"))


def consent_off_outside_loopback(settings: Any) -> bool:
    """``MCP_OAUTH_CONSENT_REQUIRED=false`` with a non-loopback issuer.

    Without the consent page the authorization request is not bound to the
    browser that signs in, which reopens authorization-request forgery (a
    victim completing an attacker's request). It is a configuration error:
    MCP OAuth fails closed (every MCP OAuth endpoint answers 503) until
    consent is turned back on or the issuer is a local one.
    """
    return getattr(settings, "MCP_OAUTH_ENABLED", False) is True and getattr(
        settings, "MCP_OAUTH_CONSENT_REQUIRED", True
    ) is False and not _loopback_issuer(getattr(settings, "MCP_OAUTH_ISSUER", None))


def _issuer_problem(issuer: object) -> bool:
    from urllib.parse import urlsplit

    text = str(issuer or "").strip()
    if not text:
        return True
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError:
        return True
    if not host:
        return True
    if parts.scheme == "https":
        return False
    loopback = host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost")
    return not (parts.scheme == "http" and loopback)


def _oauth_core_problems(settings: Any) -> list[str]:
    """MCP OAuth essentials (only checked while MCP_OAUTH_ENABLED)."""
    problems: list[str] = []
    if _issuer_problem(getattr(settings, "MCP_OAUTH_ISSUER", None)):
        problems.append("MCP_OAUTH_ISSUER")
    from app.services.mcp_access_policy import load_approved_clients
    from app.services.mcp_oauth_service import LocalMcpOAuthService, McpOAuthError

    try:
        clients = LocalMcpOAuthService.parse_clients(getattr(settings, "MCP_OAUTH_CLIENTS_JSON", "") or "{}")
    except McpOAuthError:
        clients = None
        problems.append("MCP_OAUTH_CLIENTS_JSON")
    if load_approved_clients(settings).problem is not None:
        problems.append("MCP_OAUTH_CLIENT_PROVIDERS_JSON")
    elif clients is not None:
        # A mapped client that is not registered with exact, valid callbacks
        # would otherwise be silently unusable (per-request denials only).
        try:
            mapping = json.loads(getattr(settings, "MCP_OAUTH_CLIENT_PROVIDERS_JSON", "") or "{}")
        except (TypeError, ValueError):
            mapping = {}
        if isinstance(mapping, dict) and any(client_id not in clients for client_id in mapping):
            problems.append("MCP_OAUTH_CLIENTS_JSON")
    if trusted_proxy_cidrs_problem(getattr(settings, "TRUSTED_PROXY_CIDRS", "") or "") is not None:
        problems.append("TRUSTED_PROXY_CIDRS")
    if consent_off_outside_loopback(settings):
        problems.append("MCP_OAUTH_CONSENT_REQUIRED")
    return problems


def _hardening_problems(settings: Any) -> list[str]:
    problems: list[str] = []
    if isinstance(provider_source_networks(settings), _Invalid):
        problems.append("MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON")
    try:
        parse_provider_set(getattr(settings, "MCP_OAUTH_SINGLE_FAMILY_PROVIDERS", "") or "", "MCP_OAUTH_SINGLE_FAMILY_PROVIDERS")
    except ValueError:
        problems.append("MCP_OAUTH_SINGLE_FAMILY_PROVIDERS")
    if isinstance(anomaly_limit(settings, None), _Invalid):
        problems.append("MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON")
    from app.services import mcp_day
    from app.services.mcp_oauth_rate_limit import UpstashSettingsInvalid, upstash_credentials

    if not mcp_day.is_valid(settings):
        problems.append("MCP_DAILY_QUOTA_TIMEZONE")
    try:
        upstash_credentials(settings)
    except UpstashSettingsInvalid:
        problems.append("MCP_OAUTH_UPSTASH_REDIS_REST_URL")
    access_ttl = _int_setting(settings, "MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS", 300)
    try:
        policy = parse_provider_token_policy(getattr(settings, "MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON", "") or "")
        check_provider_token_policy(
            policy, access_ttl=access_ttl,
            idle=_int_setting(settings, "MCP_OAUTH_REFRESH_TOKEN_IDLE_SECONDS", 7 * 24 * 3600),
            family=_int_setting(settings, "MCP_OAUTH_REFRESH_FAMILY_MAX_SECONDS", 30 * 24 * 3600),
        )
    except (ValueError, McpOAuthHardeningConfigError):
        policy = None
        problems.append("MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON")
    if policy is not None:
        from app.services.mcp_access_policy import bearer_providers

        # An unbound (bearer) token living longer than the MCP server accepts
        # would be issued and then refused on every call: refuse up front.
        for provider in sorted(bearer_providers(settings)):
            own = policy.get(provider, {}).get("access_token_ttl_seconds")
            effective = own if own is not None else access_ttl
            if effective > MAX_BEARER_ACCESS_TOKEN_TTL_SECONDS:
                name = "MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON" if own is not None else "MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS"
                if name not in problems:
                    problems.append(name)
    if getattr(settings, "MCP_OAUTH_REFRESH_TOKENS_ENABLED", False) is True:
        # The live session check refuses a token once its refresh row is past
        # its idle expiry, so an access token must never outlive that window:
        # the client would not refresh in time and the session would die.
        idle = _int_setting(settings, "MCP_OAUTH_REFRESH_TOKEN_IDLE_SECONDS", 7 * 24 * 3600)
        if idle < access_ttl:
            problems.append("MCP_OAUTH_REFRESH_TOKEN_IDLE_SECONDS")
        for provider, entry in sorted((policy or {}).items()):
            own_ttl = entry.get("access_token_ttl_seconds", access_ttl)
            own_idle = entry.get("refresh_idle_seconds", idle)
            if own_idle < own_ttl and "MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON" not in problems:
                problems.append("MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON")
    if getattr(settings, "MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED", None) is True and getattr(settings, "MCP_OAUTH_REFRESH_TOKENS_ENABLED", False) is not True:
        # Without refresh families no external token carries a sid.
        problems.append("MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED")
    return problems


def _compute_configuration_errors(settings: Any) -> tuple[str, ...]:
    try:
        problems = _hardening_problems(settings)
        if getattr(settings, "MCP_OAUTH_ENABLED", False) is True:
            problems += _oauth_core_problems(settings)
    except Exception:  # an unexpected shape is itself a configuration error
        return ("MCP_OAUTH_CONFIGURATION",)
    return tuple(dict.fromkeys(problems))


_CONFIG_CACHE: dict[tuple, tuple[str, ...]] = {}


def configuration_errors(settings: Any) -> tuple[str, ...]:
    """Names of invalid MCP OAuth settings (never their values); ``()`` when
    the configuration is usable. While non-empty, MCP OAuth fails closed:
    every MCP OAuth endpoint answers 503 and external clients are refused on
    the live ACL. Never raises. Cached per configuration (settings are
    re-read on every request)."""
    try:
        key = tuple((name, getattr(settings, name, None)) for name in _CONFIG_FIELDS)
        hash(key)
    except TypeError:
        return _compute_configuration_errors(settings)
    cached = _CONFIG_CACHE.get(key)
    if cached is None:
        cached = _compute_configuration_errors(settings)
        if len(_CONFIG_CACHE) >= 16:
            _CONFIG_CACHE.clear()
        _CONFIG_CACHE[key] = cached
    return cached


def log_startup_configuration(settings: Any) -> None:
    """Start-up: one ERROR naming every invalid MCP OAuth setting (no values),
    and a WARNING when ``MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED=false`` is set
    but ignored. Never raises: Hub keeps starting either way."""
    try:
        problems = configuration_errors(settings)
        if problems:
            config_logger.error(
                "MCP OAuth configuration is invalid; every MCP OAuth endpoint and external MCP client is refused "
                "(fail closed) until it is fixed: settings=%s", ",".join(problems),
            )
        if consent_off_outside_loopback(settings):
            config_logger.error(
                "MCP_OAUTH_CONSENT_REQUIRED=false on a non-local issuer: the authorization request would not be bound "
                "to the browser that signs in (authorization-request forgery), so MCP OAuth is refused until consent "
                "is turned back on. Turn consent off for local development only."
            )
        if (
            getattr(settings, "MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED", None) is False
            and getattr(settings, "MCP_OAUTH_REFRESH_TOKENS_ENABLED", False) is True
        ):
            config_logger.warning(
                "MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED=false is ignored: with MCP_OAUTH_REFRESH_TOKENS_ENABLED the live "
                "session check is always on, so revoked sessions stop on their next tool call."
            )
    except Exception:
        pass


def in_any_provider_network(settings: Any, address: IPAddress | None) -> bool:
    networks = provider_source_networks(settings)
    if isinstance(networks, _Invalid):
        return False
    return any(_inside(address, ranges) for ranges in networks.values())


# ── Audit logging ─────────────────────────────────────────────────────────


def _audit_key() -> bytes | None:
    try:
        from app.config import get_settings

        secret = str(getattr(get_settings(), "JWT_SECRET_KEY", "") or "")
    except Exception:
        return None
    if not secret:
        return None
    return hmac.new(secret.encode("utf-8"), _AUDIT_KEY_LABEL, hashlib.sha256).digest()


def audit_digest(label: str, value: object) -> str:
    """Keyed, truncated digest of ``value`` for log correlation only."""
    if value is None or value == "":
        return "-"
    key = _audit_key()
    if key is None:
        return "unavailable"
    return hmac.new(key, f"{label}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()[:16]


_SAFE_VALUE = re.compile(r"[^A-Za-z0-9._~:/@+=-]")


def _safe(value: object) -> str:
    text = str(value if value is not None else "-")
    return _SAFE_VALUE.sub("_", text)[:128] or "-"


def audit(event: str, *, level: int = logging.INFO, category: str | None = None, **fields: object) -> None:
    """One structured line: ``MCP OAuth audit: event=... key=value ...``.

    Callers pass only safe fields (grant type, provider, reason) and
    pre-hashed identifiers (``user``, ``family``). Client IDs are never
    logged verbatim (same privacy rule as the rate limiter): a ``*client_id``
    field is written as a keyed digest under ``*client``. Values are
    sanitized so they cannot break the line format.
    """
    parts = [f"event={_safe(event)}"]
    if category:
        parts.append(f"category={_safe(category)}")
    for name, value in fields.items():
        if name.endswith("client_id"):
            name, value = name[: -len("_id")], audit_digest("client", value)
        parts.append(f"{name}={_safe(value)}")
    try:
        logger.log(level, "MCP OAuth audit: %s", " ".join(parts))
    except Exception:  # logging must never break a token response
        pass


def user_ref(subject: object) -> str:
    return audit_digest("user", subject)


def family_ref(family_id: object) -> str:
    return audit_digest("family", family_id)


def audit_family_revoked(*, family_id: str, reason: str, client_id: str | None = None, subject: object = None, rows: int | None = None) -> None:
    level = logging.WARNING if reason in {"reuse", "anomaly"} else logging.INFO
    fields: dict[str, object] = {
        "reason": reason, "client_id": client_id, "family": family_ref(family_id), "session": session_ref(family_id),
        "user": user_ref(subject),
    }
    if rows is not None:
        fields["rows"] = rows
    audit("family_revoked", level=level, **fields)


# ── Session fingerprint (evidence only) ───────────────────────────────────
#
# Calls come from the provider's servers, so this is worst-case evidence, not
# device identity: the strict caller address at /token and the User-Agent.
# Every helper here is total (never raises; bad input becomes ``None``), so
# recording a fingerprint can never add a failure mode to a token response.

MAX_USER_AGENT_CHARS = 256
_MAX_AGENT_PRODUCT_CHARS = 32
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean_user_agent(value: object) -> str | None:
    """User-Agent without control characters, at most 256 characters."""
    try:
        if not isinstance(value, str):
            return None
        text = _CONTROL_CHARS.sub("", value).strip()[:MAX_USER_AGENT_CHARS].strip()
    except Exception:
        return None
    return text or None


def user_agent_product(value: object) -> str | None:
    """Lower-cased product token (``Claude-User/1.0 (...)`` -> ``claude-user``)."""
    text = clean_user_agent(value)
    if not text:
        return None
    product = text.split()[0].split("/")[0].strip().lower()[:_MAX_AGENT_PRODUCT_CHARS]
    return product or None


@dataclass(frozen=True)
class SessionFingerprint:
    """What /token observed for one code exchange or refresh."""

    ip: str | None
    user_agent: str | None
    # Settings used to classify networks for the change audit (not stored).
    settings: Any = None


def session_fingerprint(*, address: object, user_agent: object, settings: Any = None) -> SessionFingerprint:
    try:
        parsed = _address(address) if address is not None else None
        ip = str(parsed) if parsed is not None else None
    except Exception:
        ip = None
    return SessionFingerprint(ip=ip, user_agent=clean_user_agent(user_agent), settings=settings)


def network_label(settings: Any, ip: object) -> str | None:
    """Log-safe network class of an address: the provider whose
    ``MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON`` ranges contain it, else
    ``outside``. Without (valid) provider ranges: a keyed digest of its /16
    (IPv4) or /32 (IPv6) network. ``None``: no usable address."""
    try:
        address = _address(ip) if ip is not None else None
        if address is None:
            return None
        networks = provider_source_networks(settings)
        if isinstance(networks, dict) and networks:
            for provider in sorted(networks):
                if _inside(address, networks[provider]):
                    return provider
            return "outside"
        prefix = MIN_IPV4_PREFIX if address.version == 4 else MIN_IPV6_PREFIX
        network = ipaddress.ip_network(f"{address}/{prefix}", strict=False)
        return "net-" + audit_digest("network", str(network))
    except Exception:
        return None


def fingerprint_changes(settings: Any, *, previous_ip: object, previous_user_agent: object, current: SessionFingerprint) -> tuple[str, ...]:
    """``("user_agent", "network")`` subset that changed. Only a change from
    a known previous value counts (families without a recorded fingerprint,
    or a first observation, are not a change)."""
    try:
        reasons: list[str] = []
        before = user_agent_product(previous_user_agent)
        if before is not None and before != user_agent_product(current.user_agent):
            reasons.append("user_agent")
        before_network = network_label(settings, previous_ip)
        if before_network is not None and before_network != network_label(settings, current.ip):
            reasons.append("network")
        return tuple(reasons)
    except Exception:
        return ()


def audit_fingerprint_changed(*, family_id: str, subject: object, client_id: str | None, client_kind: str | None,
                              previous_ip: object, previous_user_agent: object, current: SessionFingerprint | None) -> None:
    """``session_fingerprint_changed`` (WARNING, category ``session``) when
    the User-Agent product or the network class moved since the family's
    last use. Logs only digests, provider names / ``outside`` and the
    User-Agent product token; never an IP address or the full User-Agent."""
    if current is None:
        return
    try:
        settings = current.settings
        reasons = fingerprint_changes(settings, previous_ip=previous_ip, previous_user_agent=previous_user_agent, current=current)
        if not reasons:
            return
        audit(
            "session_fingerprint_changed", level=logging.WARNING, category="session", reason="+".join(reasons),
            client_kind=client_kind, client_id=client_id, family=family_ref(family_id), session=session_ref(family_id),
            user=user_ref(subject), previous_network=network_label(settings, previous_ip) or "-", current_network=network_label(settings, current.ip) or "-",
            previous_agent=user_agent_product(previous_user_agent) or "-", current_agent=user_agent_product(current.user_agent) or "-",
        )
    except Exception:  # evidence only: never break a token response
        pass


__all__ = [
    "INVALID",
    "MAX_BEARER_ACCESS_TOKEN_TTL_SECONDS",
    "MAX_PROVIDER_ACCESS_TOKEN_TTL_SECONDS",
    "MAX_USER_AGENT_CHARS",
    "McpOAuthHardeningConfigError",
    "SID_CLAIM",
    "SID_HEADER",
    "SessionFingerprint",
    "TokenLifetimes",
    "address_in",
    "anomaly_limit",
    "audit",
    "audit_digest",
    "audit_family_revoked",
    "audit_fingerprint_changed",
    "check_provider_token_policy",
    "clean_user_agent",
    "configuration_errors",
    "family_ref",
    "fingerprint_changes",
    "in_any_provider_network",
    "is_valid_sid",
    "log_startup_configuration",
    "network_label",
    "parse_anomaly_limits",
    "parse_provider_set",
    "parse_provider_source_cidrs",
    "parse_provider_token_policy",
    "provider_source_networks",
    "session_fingerprint",
    "session_live_check_enabled",
    "session_ref",
    "single_family_providers",
    "strict_client_address",
    "token_lifetimes",
    "trusted_proxies",
    "trusted_proxy_cidrs_problem",
    "user_agent_product",
    "user_ref",
]
