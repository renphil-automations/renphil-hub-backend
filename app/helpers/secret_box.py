"""Encrypt Airtable widget tokens at rest (plan_airtable_pat_encryption_2026-12-08.md).

A stored token is either clear text (widgets saved before encryption, or
saved while no key is configured) or `enc:v1:<kid>:<ciphertext>` (D6, D9).
The two are told apart by the `enc:` prefix alone, never by guessing: any
value starting with `enc:` is ciphertext, and one this module can't parse is
unreadable, never clear text.

Cipher (D2, changed by the owner 2026-12-09 from Fernet, before any real
value was encrypted): **AES-256-GCM** (`cryptography`'s `AESGCM`).
`<ciphertext>` is url-safe base64 of `nonce (12 random bytes) || encrypted
token || GCM tag (16 bytes)`. The value's prefix `enc:v1:<kid>:` is the
associated data: a value moved under another `kid` (or another version)
fails authentication, like any other tampering. A fresh nonce per call, so
the same token never encrypts to the same value twice.

* A key is 32 random bytes, written as 44 characters of url-safe base64
  (`generate_throwaway_key()`; the same format `Fernet.generate_key()` makes).
* `kid` is the first 8 hex characters of the sha256 of the key that
  encrypted the value. It is a label for logs and reports (`--verify`'s
  per-key counts); decryption never depends on it: every configured key is
  tried (D2, rotation).
* "Unreadable" (D4) means: the caller gets `None`, an error is logged once
  per context per process, nothing raises.

Settings (`app/config.py`): `AIRTABLE_PAT_ENCRYPTION_KEYS` (comma-separated
keys, the first encrypts, all decrypt) and `AIRTABLE_PAT_ALLOW_CLEAR`
(D5). They are read at call time through `get_settings()`, never at import,
and no key is cached here.

Behaviour (§4.1):

    |                                        | flag on       | flag off        |
    | read a clear value                     | returned      | unreadable      |
    | read enc:v1:, key matches              | decrypted     | decrypted       |
    | read enc:v1:, no / wrong key, corrupt  | unreadable    | unreadable      |
    | write, key set                         | encrypted     | encrypted       |
    | write, no key                          | clear + warn  | (boot refuses)  |

Settings-backed API: `encrypt_secret`, `decrypt_secret`, `read_secret`
(the one-call "absent / readable / unreadable" for P2's config view),
`is_readable`, `is_encrypted`.

Explicit-key API, for scripts that resolve the keys once (P3):
`encrypt_with_keys`, `decrypt_with_keys` (raises `SecretUnreadable`),
`read_with_keys` (P2: `read_secret` with explicit keys and no log),
`key_id`, `stored_key_id`, `parse_keys`, `generate_throwaway_key`.

Nothing here ever logs, returns in an error or puts in an exception message
a token, a ciphertext or a key.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
import threading
from collections.abc import Sequence
from typing import Literal, NamedTuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import decode_encryption_key, get_settings
from app.config import parse_encryption_key_list as parse_keys

logger = logging.getLogger(__name__)

ENCRYPTED_PREFIX = "enc:"
FORMAT_VERSION = "v1"
_KID_RE = re.compile(r"^[0-9a-f]{8}$")

# AES-256-GCM layout of the part after the prefix (url-safe base64).
NONCE_BYTES = 12
TAG_BYTES = 16

# `read_secret` states.
ABSENT: Literal["absent"] = "absent"
READABLE: Literal["readable"] = "readable"
UNREADABLE: Literal["unreadable"] = "unreadable"

# `SecretUnreadable.reason` values.
REASON_NO_KEY = "no_key"
REASON_UNKNOWN_KEY = "unknown_key"
REASON_CORRUPT = "corrupt"
REASON_MALFORMED = "malformed"
REASON_UNSUPPORTED_VERSION = "unsupported_version"
REASON_NOT_ENCRYPTED = "not_encrypted"
REASON_CLEAR_NOT_ALLOWED = "clear_not_allowed"

__all__ = [
    "ABSENT",
    "READABLE",
    "UNREADABLE",
    "SecretRead",
    "SecretUnreadable",
    "decrypt_secret",
    "decrypt_with_keys",
    "encrypt_secret",
    "encrypt_with_keys",
    "generate_throwaway_key",
    "is_encrypted",
    "is_readable",
    "key_id",
    "parse_keys",
    "read_secret",
    "read_with_keys",
    "reset_log_state",
    "stored_key_id",
]


class SecretRead(NamedTuple):
    """`status` is ABSENT (nothing stored), READABLE (`value` is the clear
    token) or UNREADABLE (`value` is None, the error was logged)."""

    status: Literal["absent", "readable", "unreadable"]
    value: str | None


class SecretUnreadable(Exception):
    """A stored value that can't be read. `reason` is one of the `REASON_*`
    constants; `kid` is the value's key id when its format carried a valid
    one. The message never contains the value or a key."""

    def __init__(self, reason: str, kid: str | None = None) -> None:
        self.reason = reason
        self.kid = kid
        super().__init__(f"stored secret unreadable ({reason}{', key ' + kid if kid else ''})")


# ── once-only log state ────────────────────────────────────────────────────

_state_lock = threading.Lock()
_warned_no_key = False
_logged_contexts: set[str] = set()


def reset_log_state() -> None:
    """Forget the "warned once" and "logged once per context" state (tests)."""
    global _warned_no_key
    with _state_lock:
        _warned_no_key = False
        _logged_contexts.clear()


def _first_no_key_warning() -> bool:
    global _warned_no_key
    with _state_lock:
        if _warned_no_key:
            return False
        _warned_no_key = True
        return True


def _first_for_context(context: str) -> bool:
    with _state_lock:
        if context in _logged_contexts:
            return False
        _logged_contexts.add(context)
        return True


# ── key ids and format ─────────────────────────────────────────────────────


def key_id(key: str) -> str:
    """The label of a key: first 8 hex characters of sha256(key, stripped)."""
    return hashlib.sha256(key.strip().encode("utf-8")).hexdigest()[:8]


def is_encrypted(stored: str | None) -> bool:
    """True for any value starting with `enc:`, well-formed or not."""
    return isinstance(stored, str) and stored.strip().startswith(ENCRYPTED_PREFIX)


def _parse(stored: str) -> tuple[str, str]:
    """`(kid, ciphertext)` of an `enc:` value, or `SecretUnreadable`."""
    parts = stored.split(":")
    # enc, version, kid, ciphertext. The ciphertext is url-safe base64 and
    # never contains ':'.
    if len(parts) < 2 or not parts[1]:
        raise SecretUnreadable(REASON_MALFORMED)
    if parts[1] != FORMAT_VERSION:
        # The "version" may be anything (even a pasted token): not echoed.
        raise SecretUnreadable(REASON_UNSUPPORTED_VERSION)
    if len(parts) != 4 or not _KID_RE.match(parts[2]) or not parts[3]:
        raise SecretUnreadable(REASON_MALFORMED)
    return parts[2], parts[3]


def stored_key_id(stored: str | None) -> str | None:
    """The `kid` of a well-formed `enc:v1:` value, else None."""
    if not is_encrypted(stored):
        return None
    try:
        kid, _ = _parse(stored.strip())  # type: ignore[union-attr]
    except SecretUnreadable:
        return None
    return kid


def generate_throwaway_key() -> str:
    """A fresh AES-256 key (32 random bytes, url-safe base64), e.g. for a
    migration dry run. Never print it."""
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


# ── explicit-key API ───────────────────────────────────────────────────────


def _aad(kid: str) -> bytes:
    """The associated data: the value's own prefix, `enc:v1:<kid>:`."""
    return f"{ENCRYPTED_PREFIX}{FORMAT_VERSION}:{kid}:".encode("ascii")


def _cipher(key: str) -> AESGCM:
    # `decode_encryption_key` raises ValueError (no value in the message)
    # for anything but 32 bytes, so this is always AES-256.
    return AESGCM(decode_encryption_key(key))


def encrypt_with_keys(clear: str, keys: Sequence[str]) -> str:
    """`enc:v1:<kid>:<ciphertext>` with the first key (AES-256-GCM, random
    nonce, the prefix as associated data). `ValueError` with no key."""
    keys = [k for k in keys if k and k.strip()]
    if not keys:
        raise ValueError("no encryption key given")
    kid = key_id(keys[0])
    nonce = os.urandom(NONCE_BYTES)
    sealed = _cipher(keys[0]).encrypt(nonce, clear.encode("utf-8"), _aad(kid))
    token = base64.urlsafe_b64encode(nonce + sealed).decode("ascii")
    return f"{ENCRYPTED_PREFIX}{FORMAT_VERSION}:{kid}:{token}"


def _open(token: str, kid: str, keys: Sequence[str]) -> str | None:
    """The clear value, trying every key in order; None when none opens it
    (wrong key, damaged, truncated or not base64)."""
    try:
        blob = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError):
        return None
    if len(blob) < NONCE_BYTES + TAG_BYTES:
        return None
    nonce, sealed = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
    for key in keys:
        try:
            return _cipher(key).decrypt(nonce, sealed, _aad(kid)).decode("utf-8")
        except (InvalidTag, ValueError, UnicodeError):
            continue
    return None


def decrypt_with_keys(stored: str, keys: Sequence[str]) -> str:
    """The clear value of an `enc:` value, trying every key (no TTL).

    Raises `SecretUnreadable` (never chained, never carrying the value):
    REASON_NOT_ENCRYPTED for a value without the prefix, REASON_MALFORMED /
    REASON_UNSUPPORTED_VERSION for a bad format, REASON_NO_KEY with an empty
    key list, REASON_UNKNOWN_KEY when decryption fails and the value's kid
    matches no key, REASON_CORRUPT when it fails and the kid matches one.
    """
    value = stored.strip() if isinstance(stored, str) else ""
    if not value.startswith(ENCRYPTED_PREFIX):
        raise SecretUnreadable(REASON_NOT_ENCRYPTED)
    kid, token = _parse(value)
    keys = [k for k in keys if k and k.strip()]
    if not keys:
        raise SecretUnreadable(REASON_NO_KEY, kid)
    clear = _open(token, kid, keys)
    if clear is not None:
        return clear
    # Raised here, outside any except, so nothing is chained.
    if kid in {key_id(k) for k in keys}:
        raise SecretUnreadable(REASON_CORRUPT, kid)
    raise SecretUnreadable(REASON_UNKNOWN_KEY, kid)


def read_with_keys(
    stored: str | None, keys: Sequence[str], *, allow_clear: bool
) -> SecretRead:
    """`read_secret` with explicit keys and flag, and NO log: for scripts
    that resolve the settings once per run and report each row themselves.
    Same three states and the same rules (§4.1); never raises."""
    if not isinstance(stored, str) or not stored.strip():
        return SecretRead(ABSENT, None)
    if not stored.strip().startswith(ENCRYPTED_PREFIX):
        return SecretRead(READABLE, stored) if allow_clear else SecretRead(UNREADABLE, None)
    try:
        return SecretRead(READABLE, decrypt_with_keys(stored, keys))
    except SecretUnreadable:
        return SecretRead(UNREADABLE, None)


# ── settings-backed API ────────────────────────────────────────────────────


def encrypt_secret(clear: str) -> str:
    """Encrypt a new token with the first configured key.

    With no key (only possible while AIRTABLE_PAT_ALLOW_CLEAR is on, the
    settings refuse to load otherwise) the token is returned unchanged, to be
    stored in clear, and a warning is logged once per process.
    """
    settings = get_settings()
    keys = settings.airtable_pat_encryption_keys
    if keys:
        return encrypt_with_keys(clear, keys)
    if not settings.AIRTABLE_PAT_ALLOW_CLEAR:  # pragma: no cover - Settings refuses this state
        raise RuntimeError("AIRTABLE_PAT_ENCRYPTION_KEYS is required when AIRTABLE_PAT_ALLOW_CLEAR is off")
    if _first_no_key_warning():
        logger.warning(
            "No AIRTABLE_PAT_ENCRYPTION_KEYS configured: Airtable widget tokens are stored "
            "in clear (allowed while AIRTABLE_PAT_ALLOW_CLEAR is on)."
        )
    return clear


def _log_unreadable(context: str, exc: SecretUnreadable) -> None:
    if not _first_for_context(context):
        return
    reason, kid = exc.reason, exc.kid
    if reason == REASON_CLEAR_NOT_ALLOWED:
        detail = "is stored in clear and AIRTABLE_PAT_ALLOW_CLEAR is off"
    elif reason == REASON_NO_KEY:
        detail = f"is encrypted with key {kid} but no AIRTABLE_PAT_ENCRYPTION_KEYS is configured here"
    elif reason == REASON_UNKNOWN_KEY:
        detail = f"is encrypted with key {kid}, not configured here"
    elif reason == REASON_CORRUPT:
        detail = f"could not be decrypted with its key {kid} (corrupt value)"
    elif reason == REASON_UNSUPPORTED_VERSION:
        detail = "uses an unsupported encryption format version"
    else:
        detail = "has a malformed encrypted value"
    logger.error("Airtable token for %s %s; treated as no token.", context, detail)


def read_secret(stored: str | None, *, context: str) -> SecretRead:
    """One call for "no token", "readable" (with the clear value) and
    "unreadable" (error logged once per `context`, never raises)."""
    if not isinstance(stored, str) or not stored.strip():
        return SecretRead(ABSENT, None)
    settings = get_settings()
    try:
        if not stored.strip().startswith(ENCRYPTED_PREFIX):
            if settings.AIRTABLE_PAT_ALLOW_CLEAR:
                return SecretRead(READABLE, stored)
            raise SecretUnreadable(REASON_CLEAR_NOT_ALLOWED)
        clear = decrypt_with_keys(stored, settings.airtable_pat_encryption_keys)
    except SecretUnreadable as exc:
        _log_unreadable(context, exc)
        return SecretRead(UNREADABLE, None)
    return SecretRead(READABLE, clear)


def decrypt_secret(stored: str | None, *, context: str) -> str | None:
    """The clear token, or None for a blank or unreadable value (§4.1, D4)."""
    return read_secret(stored, context=context).value


def is_readable(stored: str | None, *, context: str) -> bool:
    """True when a non-blank stored value can be read. Logs like
    `decrypt_secret`; prefer `read_secret` when the value is needed too."""
    return read_secret(stored, context=context).status == READABLE
