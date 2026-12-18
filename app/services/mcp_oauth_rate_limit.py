"""Abuse protection for Hub's public MCP OAuth endpoints.

Scope is deliberately narrow: only the MCP OAuth authorization server routes
(``/mcp/oauth/authorize``, ``/mcp/oauth/token``, discovery metadata, JWKS and
the disabled registration routes) are limited. Hub Google login (``/auth/*``),
session creation, user access checks and every other Hub API are untouched.

Enforcement is a shared, atomic fixed-window counter in Upstash Redis: the
dedicated ``MCP_OAUTH_UPSTASH_REDIS_REST_URL`` / ``_TOKEN`` database when both
are set, otherwise the Hub's main ``UPSTASH_REDIS_REST_URL`` / ``_TOKEN`` (see
``upstash_credentials``), so every Hub instance shares one budget. One Lua ``EVAL`` evaluates a request's
buckets in order and stops at the first bucket that is over its limit, so a
throttled caller never consumes later shared buckets (the per-client and
global ones), which keeps one abusive network from exhausting the budget of
everyone else.

Privacy: no IP address, email, authorization code, token, PKCE verifier,
redirect URI, client ID or request body is used verbatim in a key, a log line
or a response. The caller's network (IPv4 address, or IPv6 /64) is reduced to
a keyed HMAC-SHA256 digest under a key derived from the existing server-only
``JWT_SECRET_KEY``. Client buckets use only the approved provider name
(``claude``/``chatgpt``/``gemini``) or the single shared ``unknown`` bucket, so
unknown or malformed client IDs cannot create new keys.

Failure posture: if the shared store is unavailable (or not configured)
outside local development, requests are refused with a safe 503 and
``Retry-After``. There is no production in-memory fallback; the in-memory
store exists only for a loopback issuer with no Upstash configuration.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Protocol, Sequence
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_KEY_LABEL = b"renphil-hub-mcp-oauth-rate-limit-v1"
_STORE_TIMEOUT_SECONDS = 2.0
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
UNAVAILABLE_RETRY_AFTER_SECONDS = 5


@dataclass(frozen=True)
class Bucket:
    """One counter: ``limit`` requests per ``window`` seconds."""

    dimension: str  # "network", "client", "global", "failures"
    limit: int
    window: int
    peek: bool = False  # True: check without incrementing (failure counters)


# Bounded, deliberately conservative limits (requests per window).
#
# * authorize: 60/min per network leaves room for many people behind one
#   corporate NAT (each sign-in is one authorize request), while the shared
#   per-client and global caps stop distributed floods. Unknown or malformed
#   client IDs share one small bucket so they can never exhaust a real
#   provider's budget.
# * token: a legitimate PKCE exchange is one request. 30/min per network,
#   and at most 20 failed exchanges per 10 minutes, so repeated code guessing
#   or replay is cut off quickly while a normal exchange (and a few retries)
#   stays reliable. Failures are counted per network for requests without
#   confidential client authentication and per (network, client) for those
#   with it, so a shared provider egress network cannot be locked out by
#   someone who lacks the client secret.
# * register: dynamic registration is disabled (always 400); strictest limit.
# * discovery / jwks: cheap, cacheable documents; protected from flooding.
MCP_OAUTH_RATE_LIMITS: dict[str, tuple[Bucket, ...]] = {
    "authorize": (
        Bucket("network", 60, 60),
        Bucket("client", 600, 60),
        Bucket("global", 3000, 60),
    ),
    # The two failure buckets are peeked by the token endpoint's client gate
    # (after client authentication), never in the route's pre phase:
    # * failures: per network, for requests that did NOT pass confidential
    #   client authentication (bad or missing secret, unknown client, public
    #   clients, malformed requests). An attacker without the secret who
    #   shares a provider's egress network can only lock out further
    #   unauthenticated attempts, which also throttles secret guessing.
    # * client_failures: per (network, client), for requests that passed
    #   confidential client authentication (only the secret holder can fill
    #   it, e.g. a provider retrying bad codes).
    "token": (
        Bucket("failures", 20, 600, peek=True),
        Bucket("client_failures", 20, 600, peek=True),
        Bucket("network", 30, 60),
        Bucket("client", 300, 60),
        Bucket("global", 1500, 60),
    ),
    # grant_type=refresh_token at the token endpoint: its own budget and no
    # failure bucket of its own (refresh tokens are 384-bit random; reuse is
    # detected and revokes the family). A refresh never consumes the
    # code-exchange lockout for a valid client; only a refresh whose client
    # authentication fails is recorded in the per-network ``failures`` bucket
    # (secret guessing is throttled the same way on both grants).
    "refresh": (
        Bucket("network", 30, 60),
        Bucket("client", 300, 60),
        Bucket("global", 1500, 60),
    ),
    "register": (
        Bucket("network", 5, 60),
        Bucket("global", 60, 60),
    ),
    # Per network only. A global bucket here let anyone with ~50 addresses
    # use up the budget, after which the MCP and the Agent could no longer
    # fetch the JWKS or metadata they need to verify tokens (load test
    # 2026-12-01). Both documents are static and cheap; distributed floods
    # are for the edge (WAF/CDN) to absorb.
    "discovery": (
        Bucket("network", 120, 60),
    ),
    "jwks": (
        Bucket("network", 120, 60),
    ),
}
# Per-window limit of the single shared bucket for unknown/malformed clients.
UNKNOWN_CLIENT_LIMITS = {"authorize": 60, "token": 30, "refresh": 30}
TOKEN_FAILURE_BUCKET = Bucket("failures", 20, 600)
TOKEN_CLIENT_FAILURE_BUCKET = Bucket("client_failures", 20, 600)
FAILURE_DIMENSIONS = frozenset({"failures", "client_failures"})


class RateLimitStoreUnavailable(RuntimeError):
    """The shared rate-limit store could not answer; callers must deny."""


@dataclass(frozen=True)
class Check:
    key: str
    limit: int
    window: int
    peek: bool = False
    # A single-use reservation (a DPoP proof's jti) must never be retried: if
    # the first attempt ran but its reply was lost, the retry would see its
    # own reservation and refuse a first use as a replay.
    single_use: bool = False


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after_seconds: int = 0
    dimension: str | None = None


class RateLimitStore(Protocol):
    async def evaluate(self, checks: Sequence[Check]) -> tuple[bool, int, int]: ...


# Evaluate buckets in order; stop at the first one over its limit. Returns
# {allowed (1/0), 1-based index of the denying bucket, its remaining ms}.
_EVALUATE_SCRIPT = (
    "for i = 1, #KEYS do "
    "local base = (i - 1) * 3 "
    "local peek = ARGV[base + 1] == 'p' "
    "local limit = tonumber(ARGV[base + 2]) "
    "local window = tonumber(ARGV[base + 3]) "
    "local count "
    "if peek then count = tonumber(redis.call('GET', KEYS[i]) or '0') + 1 "
    "else count = redis.call('INCR', KEYS[i]) end "
    "local ttl = redis.call('PTTL', KEYS[i]) "
    "if (not peek) and ttl < 0 then redis.call('PEXPIRE', KEYS[i], window) ttl = window end "
    "if ttl < 0 then ttl = window end "
    "if count > limit then return {0, i, ttl} end "
    "end "
    "return {1, 0, 0}"
)


class UpstashRateLimitStore:
    """Atomic shared counters in Upstash Redis via one ``EVAL`` per check."""

    def __init__(self, *, url: str, token: str, client=None, timeout_seconds: float = _STORE_TIMEOUT_SECONDS) -> None:
        self._url = url
        self._token = token
        self._client = client
        self._owns_client = client is None
        self._timeout = float(timeout_seconds)

    def _redis(self):
        if self._client is None:
            from upstash_redis.asyncio import Redis

            self._client = Redis(url=self._url, token=self._token, rest_retries=0, allow_telemetry=False)
        return self._client

    async def _reset_client(self, used) -> None:
        """Drop ``used``, whose pooled connection may have gone stale (idle).

        Only when it is still the current client: a concurrent request that
        already replaced it must not have its fresh client closed mid-call.
        """
        if not self._owns_client or self._client is not used:
            return  # an injected client is kept (tests), or it was already replaced
        client, self._client = used, None
        close = getattr(client, "close", None)
        if close is not None:
            try:
                await asyncio.wait_for(close(), timeout=0.5)
            except Exception:
                pass

    async def evaluate(self, checks: Sequence[Check]) -> tuple[bool, int, int]:
        args: list[str] = []
        for check in checks:
            args.extend(("p" if check.peek else "i", str(int(check.limit)), str(int(check.window) * 1000)))
        # One retry on a fresh connection: after an idle period the pooled
        # connection can be stale and the first call times out (observed in
        # the ngrok test: a token refresh refused with 503 after ~90 idle
        # minutes). A second failure is a real outage and fails closed. A
        # first attempt that ran but lost its reply is counted twice, which
        # only makes the limits stricter.
        # A single-use reservation is never retried (see ``Check.single_use``).
        attempts = 1 if any(check.single_use for check in checks) else 2
        result = None
        for attempt in range(1, attempts + 1):
            client = self._redis()
            try:
                result = await asyncio.wait_for(
                    client.eval(_EVALUATE_SCRIPT, [check.key for check in checks], args),
                    timeout=self._timeout,
                )
                break
            except Exception:
                await self._reset_client(client)
                if attempt == attempts:
                    # Never carry store details (URL, token, response) upward or into logs.
                    raise RateLimitStoreUnavailable("rate-limit store unavailable") from None
        if (
            not isinstance(result, (list, tuple)) or len(result) != 3
            or not all(isinstance(item, int) and not isinstance(item, bool) for item in result)
        ):
            raise RateLimitStoreUnavailable("rate-limit store unavailable")
        return bool(result[0]), int(result[1]), int(result[2])


class LocalOnlyRateLimitStore:
    """Single-process store for a loopback (local development) issuer only."""

    def __init__(self, *, clock=time.monotonic, max_entries: int = 10_000) -> None:
        self._entries: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()
        self._clock = clock
        self._max_entries = max(100, int(max_entries))

    async def evaluate(self, checks: Sequence[Check]) -> tuple[bool, int, int]:
        now = self._clock()
        with self._lock:
            if len(self._entries) >= self._max_entries:
                self._entries = {k: v for k, v in self._entries.items() if v[1] > now}
                if len(self._entries) >= self._max_entries:
                    raise RateLimitStoreUnavailable("rate-limit store is full")
            for index, check in enumerate(checks, start=1):
                count, expires = self._entries.get(check.key, (0, 0.0))
                if expires <= now:
                    count, expires = 0, now + check.window
                if check.peek:
                    observed = count + 1
                else:
                    count += 1
                    observed = count
                    self._entries[check.key] = (count, expires)
                if observed > check.limit:
                    return False, index, int((expires - now) * 1000)
        return True, 0, 0


def is_local_issuer(issuer: str | None) -> bool:
    """Local development is identified by a loopback MCP OAuth issuer.

    A deployed issuer must be reachable by external MCP clients, so it can
    never be loopback; no extra environment flag is needed.
    """
    try:
        host = (urlsplit(str(issuer or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS or host.endswith(".localhost")


class UpstashSettingsInvalid(ValueError):
    """Only one of ``MCP_OAUTH_UPSTASH_REDIS_REST_URL`` / ``_TOKEN`` is set."""


def _setting(settings, name: str) -> str:
    value = getattr(settings, name, None)
    return value.strip() if isinstance(value, str) else ""


def upstash_credentials(settings) -> tuple[str, str]:
    """(url, token) of the Upstash database that holds the MCP OAuth state.

    The dedicated ``MCP_OAUTH_UPSTASH_REDIS_REST_*`` pair when both are set;
    the Hub's main ``UPSTASH_REDIS_REST_*`` pair when neither is. One of the
    dedicated pair without the other raises ``UpstashSettingsInvalid``: it is
    never silently completed from, or replaced by, the main database.
    """
    url = _setting(settings, "MCP_OAUTH_UPSTASH_REDIS_REST_URL")
    token = _setting(settings, "MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN")
    if url or token:
        if not (url and token):
            raise UpstashSettingsInvalid("MCP_OAUTH_UPSTASH_REDIS_REST_URL and _TOKEN must be set together")
        return url, token
    return _setting(settings, "UPSTASH_REDIS_REST_URL"), _setting(settings, "UPSTASH_REDIS_REST_TOKEN")


def build_store(settings) -> RateLimitStore | None:
    """Shared Upstash store, the local-only store, or ``None`` (fail closed)."""
    try:
        url, token = upstash_credentials(settings)
    except UpstashSettingsInvalid:
        return None  # half-configured dedicated store: fail closed, even locally
    if url and token:
        return UpstashRateLimitStore(url=url, token=token)
    if is_local_issuer(getattr(settings, "MCP_OAUTH_ISSUER", None)):
        return LocalOnlyRateLimitStore()
    return None


def _hash_key(settings) -> bytes:
    secret = str(getattr(settings, "JWT_SECRET_KEY", "") or "")
    if not secret:
        raise RateLimitStoreUnavailable("rate-limit key material unavailable")
    return hmac.new(secret.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()


def _digest(key: bytes, value: str) -> str:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _configured_trusted_proxies() -> tuple:
    """``TRUSTED_PROXY_CIDRS`` from the current settings (empty when unset)."""
    from app.config import get_settings

    return tuple(getattr(get_settings(), "trusted_proxy_networks", ()) or ())


def _parse_address(value: str | None):
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _is_trusted(address, trusted_proxies) -> bool:
    return address is not None and any(
        address.version == network.version and address in network for network in trusted_proxies
    )


def _client_address(forwarded_for: str | list[str] | tuple[str, ...] | None, peer_host: str | None, trusted_proxies) -> str:
    """The raw (unparsed) client address to bucket on.

    With no trusted proxies configured this is the historical rule: the
    right-most ``X-Forwarded-For`` entry, from any peer (across every header
    line, so a proxy that adds its own line is still the one honoured). With
    trusted proxies the header is honoured only when the direct peer is one
    of them, and only as ONE line: more than one line from a trusted proxy is
    ambiguous (the MCP server's rule) and yields no address (the shared
    ``invalid`` bucket). The line is walked right to left, skipping trusted
    hops, and the first untrusted (or unparseable) entry is the client. If
    every hop is trusted, the left-most one is used.
    """
    if isinstance(forwarded_for, (list, tuple)):
        lines = [line for line in forwarded_for if isinstance(line, str)]
        if trusted_proxies and len(lines) > 1 and _is_trusted(_parse_address(peer_host), trusted_proxies):
            return ""
        forwarded_for = ",".join(lines) if lines else None
    if not trusted_proxies:
        return (forwarded_for.split(",")[-1] if forwarded_for else (peer_host or "")).strip()
    if not _is_trusted(_parse_address(peer_host), trusted_proxies):
        return (peer_host or "").strip()
    hops = [hop.strip() for hop in forwarded_for.split(",")] if forwarded_for else []
    for hop in reversed(hops):
        if not _is_trusted(_parse_address(hop), trusted_proxies):
            return hop
    return hops[0] if hops else (peer_host or "").strip()


def warn_if_forwarded_for_untrusted(settings) -> None:
    """One startup warning when XFF is trusted from any peer outside local/debug."""
    if getattr(settings, "is_local_or_debug", False):
        return
    if getattr(settings, "trusted_proxy_networks", ()):
        return
    logger.warning(
        "TRUSTED_PROXY_CIDRS is not set: X-Forwarded-For is trusted from any peer for MCP OAuth rate "
        "limiting. Set it to the reverse proxy CIDRs so clients cannot choose their own bucket."
    )
    if getattr(settings, "MCP_OAUTH_ENABLED", False) is True:
        logger.warning(
            "MCP OAuth is enabled and TRUSTED_PROXY_CIDRS is empty: provider source-network checks and session "
            "fingerprints see only the direct peer (the proxy) behind a reverse proxy."
        )


def client_network(
    *,
    forwarded_for: str | list[str] | tuple[str, ...] | None,
    peer_host: str | None,
    trusted_proxies: tuple | None = None,
) -> str:
    """Normalized caller network: IPv4 address, IPv6 /64, or ``invalid``.

    ``trusted_proxies`` defaults to ``TRUSTED_PROXY_CIDRS``; see
    ``_client_address`` for how ``X-Forwarded-For`` is used. Behind Hub's
    hosting proxy the right-most entry is the address the proxy itself
    observed (a client can prepend entries but not replace the proxy's own).
    Values that do not parse share one bucket.
    """
    if trusted_proxies is None:
        trusted_proxies = _configured_trusted_proxies()
    candidate = _client_address(forwarded_for, peer_host, trusted_proxies)
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return "invalid"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network(f"{address}/64", strict=False))
    return str(address)


def client_bucket(client_id: object, approved_provider_by_client: dict[str, str], agent_client_id: str | None) -> str:
    """Approved provider name, or the single shared ``unknown`` bucket."""
    if not isinstance(client_id, str) or not client_id:
        return "unknown"
    if agent_client_id and client_id == agent_client_id:
        return "unknown"  # the Hub Agent never uses the public routes
    provider = approved_provider_by_client.get(client_id)
    return provider if provider in {"claude", "chatgpt", "gemini"} else "unknown"


def _bucket_key(settings, key: bytes, endpoint: str, bucket: Bucket, *, network: str, client: str) -> str:
    environment = _digest(key, "issuer:" + str(getattr(settings, "MCP_OAUTH_ISSUER", "") or ""))[:16]
    if bucket.dimension == "client_failures":
        # ``client`` is the authenticated client ID here; only its keyed
        # digest is used (never the ID itself).
        value = _digest(key, "network-client:" + network + "\x00" + client)[:40]
    elif bucket.dimension in {"network", "failures"}:
        value = _digest(key, "network:" + network)[:40]
    elif bucket.dimension == "client":
        value = client
    else:
        value = "all"
    return f"renphil:mcp-oauth:rl:v1:{environment}:{endpoint}:{bucket.dimension}:{value}"


def build_checks(
    settings, endpoint: str, *, network: str, client: str | None, phase: str = "all", network_limit: int | None = None,
) -> list[Check]:
    """Ordered checks for ``endpoint``.

    ``phase`` splits the token endpoint so network buckets are evaluated
    before the form body is parsed: ``pre`` = buckets that need no client,
    ``client`` = buckets that need the client bucket, ``all`` = both.
    ``network_limit`` replaces the per-network limit (same key), e.g. the
    higher refresh limit for a provider's own egress network.
    """
    key = _hash_key(settings)
    checks: list[Check] = []
    for bucket in MCP_OAUTH_RATE_LIMITS[endpoint]:
        if bucket.dimension in FAILURE_DIMENSIONS:
            continue  # peeked after client authentication (failure_peek_check)
        needs_client = bucket.dimension in {"client", "global"}
        if phase == "pre" and needs_client:
            continue
        if phase == "client" and not needs_client:
            continue
        limit = bucket.limit
        if bucket.dimension == "network" and network_limit is not None:
            limit = max(1, int(network_limit))
        if bucket.dimension == "client" and client == "unknown":
            limit = min(limit, UNKNOWN_CLIENT_LIMITS.get(endpoint, limit))
        checks.append(Check(
            key=_bucket_key(settings, key, endpoint, bucket, network=network, client=client or "unknown"),
            limit=limit, window=bucket.window, peek=bucket.peek,
        ))
    return checks


def _failure_bucket(authenticated_client: str | None) -> Bucket:
    dimension = "client_failures" if authenticated_client else "failures"
    default = TOKEN_CLIENT_FAILURE_BUCKET if authenticated_client else TOKEN_FAILURE_BUCKET
    return next((item for item in MCP_OAUTH_RATE_LIMITS["token"] if item.dimension == dimension), default)


def failure_peek_check(settings, *, network: str, authenticated_client: str | None = None) -> Check:
    """The failure bucket that judges one token request (peek, never counts).

    ``authenticated_client``: the client ID when the request passed
    CONFIDENTIAL client authentication (per network and client bucket);
    ``None`` for everything else (per network bucket).
    """
    key = _hash_key(settings)
    bucket = _failure_bucket(authenticated_client)
    return Check(
        key=_bucket_key(settings, key, "token", bucket, network=network, client=authenticated_client or "unknown"),
        limit=bucket.limit, window=bucket.window, peek=True,
    )


def failure_check(settings, *, network: str, authenticated_client: str | None = None) -> Check:
    """Counter incremented after a failed token exchange.

    Uses the same key as ``failure_peek_check`` for the same request kind;
    it is only ever incremented here, never denied.
    """
    key = _hash_key(settings)
    bucket = _failure_bucket(authenticated_client)
    return Check(
        key=_bucket_key(settings, key, "token", bucket, network=network, client=authenticated_client or "unknown"),
        limit=2**31 - 1, window=bucket.window,
    )


async def evaluate(store: RateLimitStore, checks: Sequence[Check], endpoint: str) -> Decision:
    if not checks:
        return Decision(True)
    allowed, index, ttl_ms = await store.evaluate(checks)
    if allowed:
        return Decision(True)
    denied = checks[max(0, min(len(checks) - 1, index - 1))]
    retry_after = max(1, min(int(denied.window), math.ceil(max(0, ttl_ms) / 1000)))
    dimension = denied.key.split(":")[6] if denied.key.count(":") >= 7 else "unknown"
    logger.warning("MCP OAuth request throttled: endpoint=%s bucket=%s", endpoint, dimension)
    return Decision(False, retry_after, dimension)


__all__ = [
    "Bucket",
    "Check",
    "Decision",
    "LocalOnlyRateLimitStore",
    "MCP_OAUTH_RATE_LIMITS",
    "RateLimitStore",
    "RateLimitStoreUnavailable",
    "TOKEN_CLIENT_FAILURE_BUCKET",
    "TOKEN_FAILURE_BUCKET",
    "UNAVAILABLE_RETRY_AFTER_SECONDS",
    "UNKNOWN_CLIENT_LIMITS",
    "UpstashRateLimitStore",
    "UpstashSettingsInvalid",
    "build_checks",
    "build_store",
    "client_bucket",
    "client_network",
    "evaluate",
    "failure_check",
    "failure_peek_check",
    "is_local_issuer",
    "upstash_credentials",
]
