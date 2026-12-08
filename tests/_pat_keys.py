"""Shared test setup for Airtable token encryption (plan_airtable_pat_encryption_2026-12-08.md, P2).

The Airtable test modules run with an encryption key (`setUpModule` /
`tearDownModule` from `module_key_fixtures()`), so every token written
through the config endpoint is stored as `enc:v1:<kid>:...` and every read
path has to decrypt. One class per module also runs with no key and the flag
on (`NoKeyMixin`): today's behaviour, tokens stored in clear.

Keys come from `Fernet.generate_key()` in this process. Never print one,
never write one to a file. States are forced through the environment
(`mock.patch.dict(os.environ, ...)`), which wins over the developer `.env`:
`""` means "no key", `"true"` / `"false"` the flag.
"""

from __future__ import annotations

import os
import unittest
from typing import Any
from unittest import mock

from cryptography.fernet import Fernet

from app.helpers import secret_box

KEYS_VAR = "AIRTABLE_PAT_ENCRYPTION_KEYS"
FLAG_VAR = "AIRTABLE_PAT_ALLOW_CLEAR"

#: The key of this test process. Never print it.
TEST_KEY = Fernet.generate_key().decode("ascii")
#: A second key, for "wrong key" cases: values encrypted with it can't be
#: read while only TEST_KEY is configured.
OTHER_KEY = Fernet.generate_key().decode("ascii")


def key_env(keys: str = TEST_KEY, allow_clear: bool = True) -> dict[str, str]:
    """Environment overrides for one encryption state."""
    return {KEYS_VAR: keys, FLAG_VAR: "true" if allow_clear else "false"}


NO_KEY_ENV = key_env("")


def module_key_fixtures(keys: str = TEST_KEY) -> tuple[Any, Any]:
    """`(setUpModule, tearDownModule)` that run a whole module with `keys`."""
    patcher = mock.patch.dict(os.environ, key_env(keys))

    def set_up_module() -> None:
        patcher.start()
        secret_box.reset_log_state()

    def tear_down_module() -> None:
        patcher.stop()
        secret_box.reset_log_state()

    return set_up_module, tear_down_module


class _EnvMixin:
    """Forces `PAT_ENV` for every test of the class (inside setUp, so it
    nests over a module-level key and is undone after each test)."""

    PAT_ENV: dict[str, str] = {}

    def setUp(self) -> None:  # noqa: D401
        patcher = mock.patch.dict(os.environ, self.PAT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        secret_box.reset_log_state()
        self.addCleanup(secret_box.reset_log_state)
        super().setUp()  # type: ignore[misc]


class NoKeyMixin(_EnvMixin):
    """No key, flag on: every deployed environment after P5. Put it FIRST
    in the bases, e.g. `class ConfigRouteNoKeyTests(NoKeyMixin, ConfigRouteTests)`."""

    PAT_ENV = NO_KEY_ENV


class WithKeyMixin(_EnvMixin):
    """TEST_KEY configured, flag on."""

    PAT_ENV = key_env()


def key_configured() -> bool:
    return bool(os.environ.get(KEYS_VAR, "").strip())


def encrypt_for_test(clear: str, key: str = TEST_KEY) -> str:
    """`enc:v1:` value of `clear` with `key`, for seeding rows directly."""
    return secret_box.encrypt_with_keys(clear, [key])


def decrypted(stored: Any) -> Any:
    """The clear value of a stored token under the CURRENT settings (a clear
    value is returned as is while the flag is on)."""
    return secret_box.decrypt_secret(stored, context="test")


def assert_stored_token(test: unittest.TestCase, stored: Any, expected: str) -> None:
    """The stored token is `expected`: encrypted (and holding no part of it)
    when a key is configured, in clear otherwise."""
    if key_configured():
        test.assertIsInstance(stored, str)
        test.assertTrue(stored.startswith("enc:v1:"), "the stored token is not encrypted")
        for part in _parts(expected):
            test.assertNotIn(part, stored)
        test.assertEqual(decrypted(stored), expected)
    else:
        test.assertEqual(stored, expected)


def _parts(token: str) -> list[str]:
    """The token, its halves around the dot, and 8-char slices of it."""
    parts = [token, *[p for p in token.split(".") if len(p) >= 4]]
    parts += [token[i:i + 8] for i in range(0, max(len(token) - 7, 1), 4)]
    return [p for p in parts if p]


def secrets_of(*values: str) -> list[str]:
    """Strings no response, log or exception may contain: both test keys,
    each value (a token or a ciphertext), and for a token its secret half
    (after the dot) and 8-char slices of that half. The `pat<id>` half is
    left out: it is the hint, which the config view shows on purpose."""
    out: list[str] = [TEST_KEY, OTHER_KEY]
    for value in values:
        out.append(value)
        _prefix, dot, secret = value.partition(".")
        if dot and not value.startswith("enc:"):
            out.append(secret)
            out += [secret[i:i + 8] for i in range(0, max(len(secret) - 7, 1), 4)]
        elif value.startswith("enc:"):
            # The Fernet token, and slices of it.
            token = value.rsplit(":", 1)[-1]
            out += [token[i:i + 16] for i in range(0, max(len(token) - 15, 1), 8)]
    return [s for s in out if s]


def assert_no_secret(test: unittest.TestCase, text: str, secrets: list[str], where: str) -> None:
    # assertFalse, not assertNotIn: a failure must not print the key.
    for index, secret in enumerate(secrets):
        test.assertFalse(secret in text, f"{where} contains secret #{index}")
