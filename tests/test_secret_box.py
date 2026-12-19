"""P1 of plan_airtable_pat_encryption_2026-12-08.md: `app.helpers.secret_box`
and the two settings it reads.

Every cell of the plan's §4.1 behaviour table, the stored format (D6, D9),
the "unreadable" rule (D4), key rotation (D2), the settings validation and
the "never log a secret" rule each have a test here.

Keys are made with `secret_box.generate_throwaway_key()` (AES-256) inside
the tests and never
printed. The helper reads the settings at call time, so each test forces
the state it needs through `os.environ` (environment variables win over the
developer's `.env`): `""` for "no key", `"true"` / `"false"` for the flag.
"""

from __future__ import annotations

import logging
import os
import unittest
from unittest import mock

from pydantic import ValidationError

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg2://validation:validation@localhost/validation",
)
os.environ.setdefault(
    "DATABASE_URL_V2",
    "postgresql+psycopg2://validation:validation@localhost/validation_v2",
)
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-secret-box-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")

from app.config import Settings, decode_encryption_key, parse_encryption_key_list  # noqa: E402
from app.helpers import secret_box as sb  # noqa: E402

LOGGER_NAME = "app.helpers.secret_box"

# Shaped like an Airtable token so "no part of it in the stored value or the
# logs" checks mean something.
TOKEN = "patTESTID0001.secretpart0123456789abcdef"
TOKEN_PARTS = ("patTESTID0001", "secretpart0123456789abcdef")
OTHER_TOKEN = "patTESTID0002.othersecret9876543210fedcba"


def _new_key() -> str:
    return sb.generate_throwaway_key()


def _env(keys: str | None, allow_clear: bool | None = True) -> mock._patch:
    """Patch the two settings. `keys=""` forces "no key" over any `.env`."""
    values: dict[str, str] = {}
    if keys is not None:
        values["AIRTABLE_PAT_ENCRYPTION_KEYS"] = keys
    if allow_clear is not None:
        values["AIRTABLE_PAT_ALLOW_CLEAR"] = "true" if allow_clear else "false"
    return mock.patch.dict(os.environ, values)


class _RecordAll(logging.Filter):
    """Sees every record the helper's logger handles, whatever handlers
    `assertLogs` swaps in (logger filters survive it)."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def filter(self, record: logging.LogRecord) -> bool:
        self.records.append(record)
        return True


class _Base(unittest.TestCase):
    """Resets the once-only log state and, after every test, checks that no
    record from the helper contains a registered secret (token, ciphertext,
    key)."""

    def setUp(self) -> None:
        sb.reset_log_state()
        self.addCleanup(sb.reset_log_state)
        self.secrets: set[str] = set(TOKEN_PARTS) | {TOKEN, OTHER_TOKEN}
        self.logger = logging.getLogger(LOGGER_NAME)
        self.recorder = _RecordAll()
        self.logger.addFilter(self.recorder)
        self.addCleanup(self.logger.removeFilter, self.recorder)
        old_level = self.logger.level
        self.logger.setLevel(logging.DEBUG)
        self.addCleanup(self.logger.setLevel, old_level)

    def tearDown(self) -> None:
        for record in self.recorder.records:
            text = record.getMessage() + (record.exc_text or "")
            for secret in self.secrets:
                self.assertNotIn(secret, text, "a log record leaked a secret")
                # A key or ciphertext must not leak in part either.
                if len(secret) >= 24:
                    self.assertNotIn(secret[4:20], text, "a log record leaked part of a secret")

    def remember(self, *values: str) -> None:
        self.secrets.update(v for v in values if v)

    def key(self) -> str:
        k = _new_key()
        self.remember(k)
        return k

    def encrypt(self, clear: str = TOKEN) -> str:
        stored = sb.encrypt_secret(clear)
        self.remember(stored, stored.rsplit(":", 1)[-1])
        return stored

    def messages(self, cm) -> list[str]:
        return [r.getMessage() for r in cm.records]


# ── stored format and round trip ──────────────────────────────────────────


class RoundTripTests(_Base):
    def test_round_trip_and_stored_format(self) -> None:
        k = self.key()
        with _env(k):
            stored = self.encrypt()
            self.assertTrue(stored.startswith(f"enc:v1:{sb.key_id(k)}:"))
            for part in TOKEN_PARTS:
                self.assertNotIn(part, stored)
            self.assertEqual(sb.decrypt_secret(stored, context="component 1"), TOKEN)

    def test_kid_is_8_hex_of_sha256_of_stripped_key(self) -> None:
        import hashlib

        k = self.key()
        expected = hashlib.sha256(k.encode("utf-8")).hexdigest()[:8]
        self.assertEqual(sb.key_id(k), expected)
        self.assertEqual(sb.key_id(f"  {k} "), expected)

    def test_two_encryptions_differ(self) -> None:
        with _env(self.key()):
            a = self.encrypt()
            b = self.encrypt()
            self.assertNotEqual(a, b)
            self.assertEqual(sb.decrypt_secret(a, context="c"), sb.decrypt_secret(b, context="c"))

    def test_is_encrypted(self) -> None:
        self.assertTrue(sb.is_encrypted("enc:v1:abcd1234:x"))
        self.assertTrue(sb.is_encrypted("enc:"))
        self.assertTrue(sb.is_encrypted("enc:v9:whatever"))
        self.assertFalse(sb.is_encrypted(TOKEN))
        self.assertFalse(sb.is_encrypted(None))
        self.assertFalse(sb.is_encrypted(""))


# ── the §4.1 behaviour table, cell by cell ────────────────────────────────


class BehaviourTableTests(_Base):
    # Row 1: a clear stored value.
    def test_clear_value_flag_on_is_returned_as_is(self) -> None:
        with _env(self.key(), allow_clear=True), self.assertNoLogs(LOGGER_NAME):
            self.assertEqual(sb.decrypt_secret(TOKEN, context="component 1"), TOKEN)

    def test_clear_value_flag_on_no_key_is_returned_as_is(self) -> None:
        with _env("", allow_clear=True), self.assertNoLogs(LOGGER_NAME):
            self.assertEqual(sb.decrypt_secret(TOKEN, context="component 1"), TOKEN)

    def test_clear_value_flag_off_is_unreadable(self) -> None:
        with _env(self.key(), allow_clear=False):
            with self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
                self.assertIsNone(sb.decrypt_secret(TOKEN, context="component 7"))
        msg = self.messages(cm)[0]
        self.assertIn("component 7", msg)
        self.assertIn("AIRTABLE_PAT_ALLOW_CLEAR", msg)

    # Row 2: an enc:v1: value, key matches.
    def test_encrypted_matching_key_flag_on(self) -> None:
        k = self.key()
        with _env(k, allow_clear=True):
            stored = self.encrypt()
            self.assertEqual(sb.decrypt_secret(stored, context="c"), TOKEN)

    def test_encrypted_matching_key_flag_off(self) -> None:
        k = self.key()
        with _env(k, allow_clear=False):
            stored = self.encrypt()
            self.assertEqual(sb.decrypt_secret(stored, context="c"), TOKEN)

    # Row 3: an enc:v1: value with no key / wrong key / corrupt.
    def test_encrypted_no_key_flag_on_is_unreadable(self) -> None:
        k = self.key()
        with _env(k):
            stored = self.encrypt()
        with _env("", allow_clear=True):
            with self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
                self.assertIsNone(sb.decrypt_secret(stored, context="component 3"))
        msg = self.messages(cm)[0]
        self.assertIn("component 3", msg)
        self.assertIn(sb.key_id(k), msg)
        self.assertIn("no AIRTABLE_PAT_ENCRYPTION_KEYS", msg)

    # (flag off with no key cannot happen: Settings refuses to load, see
    # SettingsTests.test_flag_off_without_key_fails.)

    def _wrong_key(self, allow_clear: bool) -> None:
        k1, k2 = self.key(), self.key()
        with _env(k1):
            stored = self.encrypt()
        with _env(k2, allow_clear=allow_clear):
            with self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
                self.assertIsNone(sb.decrypt_secret(stored, context="component 4"))
        msg = self.messages(cm)[0]
        self.assertIn(f"encrypted with key {sb.key_id(k1)}, not configured here", msg)
        self.assertIn("component 4", msg)

    def test_encrypted_wrong_key_flag_on_is_unreadable(self) -> None:
        self._wrong_key(allow_clear=True)

    def test_encrypted_wrong_key_flag_off_is_unreadable(self) -> None:
        self._wrong_key(allow_clear=False)

    def _corrupt(self, allow_clear: bool) -> None:
        k = self.key()
        with _env(k, allow_clear=allow_clear):
            stored = self.encrypt()
            head, token = stored.rsplit(":", 1)
            # Flip a character in the middle of the ciphertext.
            mid = len(token) // 2
            flipped = token[:mid] + ("A" if token[mid] != "A" else "B") + token[mid + 1 :]
            damaged = f"{head}:{flipped}"
            self.remember(damaged, flipped)
            with self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
                self.assertIsNone(sb.decrypt_secret(damaged, context="component 5"))
        msg = self.messages(cm)[0]
        self.assertIn("corrupt", msg)
        self.assertIn(sb.key_id(k), msg)
        self.assertNotIn("not configured here", msg)

    def test_encrypted_corrupt_flag_on_is_unreadable(self) -> None:
        self._corrupt(allow_clear=True)

    def test_encrypted_corrupt_flag_off_is_unreadable(self) -> None:
        self._corrupt(allow_clear=False)

    # Row 4: write a new token, key set.
    def test_write_with_key_flag_on_encrypts(self) -> None:
        k = self.key()
        with _env(k, allow_clear=True), self.assertNoLogs(LOGGER_NAME):
            stored = self.encrypt()
        self.assertTrue(stored.startswith(f"enc:v1:{sb.key_id(k)}:"))

    def test_write_with_key_flag_off_encrypts(self) -> None:
        k = self.key()
        with _env(k, allow_clear=False), self.assertNoLogs(LOGGER_NAME):
            stored = self.encrypt()
        self.assertTrue(stored.startswith(f"enc:v1:{sb.key_id(k)}:"))

    # Row 5: write a new token, no key.
    def test_write_without_key_flag_on_stores_clear_and_warns(self) -> None:
        with _env("", allow_clear=True):
            with self.assertLogs(LOGGER_NAME, level="WARNING") as cm:
                self.assertEqual(sb.encrypt_secret(TOKEN), TOKEN)
        self.assertEqual(cm.records[0].levelno, logging.WARNING)
        self.assertIn("AIRTABLE_PAT_ENCRYPTION_KEYS", self.messages(cm)[0])

    def test_write_without_key_flag_off_cannot_happen(self) -> None:
        with _env("", allow_clear=False):
            with self.assertRaises(ValidationError):
                sb.encrypt_secret(TOKEN)


# ── blank values ──────────────────────────────────────────────────────────


class BlankTests(_Base):
    def test_none_empty_and_whitespace_give_none_without_log(self) -> None:
        for flag in (True, False):
            with _env(self.key(), allow_clear=flag), self.assertNoLogs(LOGGER_NAME):
                for blank in (None, "", "   ", "\n\t"):
                    self.assertIsNone(sb.decrypt_secret(blank, context="component 1"))
                    read = sb.read_secret(blank, context="component 1")
                    self.assertEqual(read.status, sb.ABSENT)
                    self.assertIsNone(read.value)
                    self.assertFalse(sb.is_readable(blank, context="component 1"))


# ── malformed and unknown formats ─────────────────────────────────────────


class MalformedTests(_Base):
    def _check_unreadable(self, stored: str, allow_clear: bool = True) -> list[str]:
        self.remember(stored)
        sb.reset_log_state()
        with _env(self.key(), allow_clear=allow_clear):
            with self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
                result = sb.decrypt_secret(stored, context="component 9")
        self.assertIsNone(result, f"{stored[:12]!r} must be unreadable, never clear text")
        return self.messages(cm)

    def test_truncated_value(self) -> None:
        k = self.key()
        with _env(k):
            stored = self.encrypt()
        truncated = stored[: len(stored) - 10]
        self.remember(truncated)
        with _env(k), self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
            self.assertIsNone(sb.decrypt_secret(truncated, context="component 9"))
        self.assertIn("corrupt", self.messages(cm)[0])

    def test_unknown_version(self) -> None:
        k = self.key()
        token = sb.encrypt_with_keys(TOKEN, [k]).rsplit(":", 1)[-1]
        self.remember(token)
        msgs = self._check_unreadable(f"enc:v2:{sb.key_id(k)}:{token}")
        self.assertIn("unsupported", msgs[0])

    def test_malformed_prefixes(self) -> None:
        for stored in (
            "enc:",
            "enc:v1",
            "enc:v1:",
            "enc:v1:abcd1234",
            "enc:v1:abcd1234:",
            "enc:v1::sometoken",
            "enc:v1:NOTHEX!!:sometoken",
            "enc:v1:abc:sometoken",
            f"enc:{TOKEN}",
            "enc:v1:abcd1234:gAAAAA:extra",
        ):
            with self.subTest(stored=stored[:20]):
                for flag in (True, False):
                    self._check_unreadable(stored, allow_clear=flag)

    def test_malformed_never_raises(self) -> None:
        with _env(self.key()):
            for stored in ("enc:\x00\x01", "enc:v1:abcd1234:é漢字", "enc:v1:abcd1234:" + "A" * 5000):
                self.remember(stored)
                try:
                    self.assertIsNone(sb.decrypt_secret(stored, context=f"c{len(stored)}"))
                except Exception as exc:  # pragma: no cover - the failure itself
                    self.fail(f"decrypt_secret raised {type(exc).__name__}")


# ── key id (D9) ────────────────────────────────────────────────────────────


class KidTests(_Base):
    def test_stored_key_id(self) -> None:
        k = self.key()
        with _env(k):
            stored = self.encrypt()
        self.assertEqual(sb.stored_key_id(stored), sb.key_id(k))
        self.assertIsNone(sb.stored_key_id(TOKEN))
        self.assertIsNone(sb.stored_key_id(None))
        self.assertIsNone(sb.stored_key_id("enc:v2:abcd1234:x"))
        self.assertIsNone(sb.stored_key_id("enc:v1:NOTHEX!!:x"))

    def test_every_key_is_tried_but_the_kid_is_bound(self) -> None:
        # Every configured key is tried, in any order (rotation); the kid is
        # not used to pick one. But the prefix is the AES-GCM associated
        # data (owner, 2026-12-09): a relabelled value is unreadable.
        k, other = self.key(), self.key()
        with _env(k):
            stored = self.encrypt()
        with _env(f"{other},{k}"):
            self.assertEqual(sb.decrypt_secret(stored, context="c"), TOKEN)
            relabelled = "enc:v1:00000000:" + stored.rsplit(":", 1)[-1]
            self.remember(relabelled)
            with self.assertLogs(LOGGER_NAME, level="ERROR"):
                self.assertIsNone(sb.decrypt_secret(relabelled, context="c2"))

    def test_unknown_kid_log_names_the_kid(self) -> None:
        old, new = self.key(), self.key()
        with _env(old):
            stored = self.encrypt()
        with _env(new), self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
            sb.decrypt_secret(stored, context="component 11")
        self.assertIn(f"encrypted with key {sb.key_id(old)}, not configured here", self.messages(cm)[0])

    def test_matching_kid_damaged_logs_corrupt(self) -> None:
        k = self.key()
        with _env(k):
            stored = self.encrypt()
            damaged = stored[:-6] + ("AAAAAA" if not stored.endswith("AAAAAA") else "BBBBBB")
            self.remember(damaged)
            with self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
                self.assertIsNone(sb.decrypt_secret(damaged, context="component 12"))
        msg = self.messages(cm)[0]
        self.assertIn("corrupt", msg)
        self.assertIn(sb.key_id(k), msg)


# ── rotation (D2) ──────────────────────────────────────────────────────────


class RotationTests(_Base):
    def test_old_key_decrypts_new_key_encrypts(self) -> None:
        old, new = self.key(), self.key()
        with _env(old):
            under_old = self.encrypt()
        with _env(f"{new},{old}"), self.assertNoLogs(LOGGER_NAME):
            self.assertEqual(sb.decrypt_secret(under_old, context="c"), TOKEN)
            fresh = self.encrypt(OTHER_TOKEN)
            self.assertEqual(sb.stored_key_id(fresh), sb.key_id(new))
            self.assertEqual(sb.decrypt_secret(fresh, context="c"), OTHER_TOKEN)
        # Once the old key is gone, the old value is unreadable.
        with _env(new), self.assertLogs(LOGGER_NAME, level="ERROR"):
            self.assertIsNone(sb.decrypt_secret(under_old, context="c2"))


# ── key list parsing ──────────────────────────────────────────────────────


class KeyParsingTests(_Base):
    def test_parse(self) -> None:
        a, b = self.key(), self.key()
        self.assertEqual(parse_encryption_key_list(f" {a} , {b} "), [a, b])
        self.assertEqual(parse_encryption_key_list(f"{a},{b},"), [a, b])
        self.assertEqual(parse_encryption_key_list(f",{a},,{b}, ,"), [a, b])
        self.assertEqual(parse_encryption_key_list(""), [])
        self.assertEqual(parse_encryption_key_list("   "), [])
        self.assertEqual(parse_encryption_key_list(" , ,"), [])
        self.assertEqual(parse_encryption_key_list(None), [])
        self.assertIs(sb.parse_keys, parse_encryption_key_list)

    def test_settings_property_and_round_trip_with_spaces(self) -> None:
        a, b = self.key(), self.key()
        with _env(f"  {a} ,  {b} ,"):
            self.assertEqual(Settings().airtable_pat_encryption_keys, [a, b])
            stored = self.encrypt()
            self.assertEqual(sb.stored_key_id(stored), sb.key_id(a))
            self.assertEqual(sb.decrypt_secret(stored, context="c"), TOKEN)

    def test_empty_string_means_no_key(self) -> None:
        with _env("", allow_clear=True):
            self.assertEqual(Settings().airtable_pat_encryption_keys, [])
        with _env("  ", allow_clear=True):
            self.assertEqual(Settings().airtable_pat_encryption_keys, [])


# ── settings validation ───────────────────────────────────────────────────


class SettingsTests(_Base):
    def _error_text(self, keys: str | None, allow_clear: bool) -> str:
        with _env(keys, allow_clear=allow_clear):
            with self.assertRaises(ValidationError) as ctx:
                Settings()
        return str(ctx.exception)

    def test_malformed_key_fails_without_echoing_values(self) -> None:
        good = self.key()
        bad = "not-a-fernet-key-but-has-some-length-1234567"
        self.remember(bad)
        text = self._error_text(f"{good},{bad}", allow_clear=True)
        self.assertIn("AIRTABLE_PAT_ENCRYPTION_KEYS", text)
        self.assertIn("second", text)
        self.assertNotIn(bad, text)
        self.assertNotIn(bad[4:20], text)
        self.assertNotIn(good, text)
        self.assertNotIn(good[4:20], text)
        self.assertNotIn("input_value", text)

    def test_malformed_first_entry_named_first(self) -> None:
        good = self.key()
        bad = good[:-2] + "!!"  # right length, not valid base64
        self.remember(bad)
        text = self._error_text(f"{bad}, {good}", allow_clear=True)
        self.assertIn("first", text)
        self.assertNotIn(bad, text)
        self.assertNotIn(good, text)
        self.assertNotIn(good[4:20], text)

    def test_valid_length_wrong_content_fails(self) -> None:
        # 44 characters of valid base64, but 31 bytes, not 32: a length
        # check alone would accept it.
        import base64

        bad = base64.urlsafe_b64encode(b"k" * 31).decode("ascii")
        self.assertEqual(len(bad), 44)
        self.remember(bad)
        text = self._error_text(bad, allow_clear=True)
        self.assertIn("AIRTABLE_PAT_ENCRYPTION_KEYS", text)
        self.assertNotIn(bad, text)

    def test_flag_off_without_key_fails(self) -> None:
        for keys in ("", "  ", " , "):
            with self.subTest(keys=keys):
                text = self._error_text(keys, allow_clear=False)
                self.assertIn("AIRTABLE_PAT_ALLOW_CLEAR", text)
                self.assertIn("required", text)

    def test_flag_on_without_key_loads(self) -> None:
        with _env("", allow_clear=True):
            s = Settings()
        self.assertTrue(s.AIRTABLE_PAT_ALLOW_CLEAR)
        self.assertEqual(s.airtable_pat_encryption_keys, [])

    def test_flag_off_with_key_loads(self) -> None:
        with _env(self.key(), allow_clear=False):
            self.assertFalse(Settings().AIRTABLE_PAT_ALLOW_CLEAR)

    def test_defaults(self) -> None:
        self.assertIsNone(Settings.model_fields["AIRTABLE_PAT_ENCRYPTION_KEYS"].default)
        self.assertIs(Settings.model_fields["AIRTABLE_PAT_ALLOW_CLEAR"].default, True)


# ── once-only logging ──────────────────────────────────────────────────────


class OnceTests(_Base):
    def test_no_key_warning_once_per_process(self) -> None:
        with _env("", allow_clear=True):
            with self.assertLogs(LOGGER_NAME, level="WARNING") as cm:
                sb.encrypt_secret(TOKEN)
                sb.encrypt_secret(OTHER_TOKEN)
                sb.encrypt_secret(TOKEN)
            self.assertEqual(len(cm.records), 1)
            sb.reset_log_state()
            with self.assertLogs(LOGGER_NAME, level="WARNING") as cm:
                sb.encrypt_secret(TOKEN)
            self.assertEqual(len(cm.records), 1)

    def test_unreadable_error_once_per_context(self) -> None:
        k1, k2 = self.key(), self.key()
        with _env(k1):
            stored = self.encrypt()
        with _env(k2):
            with self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
                for _ in range(3):
                    sb.decrypt_secret(stored, context="component 21")
                sb.is_readable(stored, context="component 21")
                sb.read_secret(stored, context="component 21")
                sb.decrypt_secret(stored, context="component 22")
                sb.decrypt_secret(stored, context="component 22")
            msgs = self.messages(cm)
        self.assertEqual(len(msgs), 2)
        self.assertIn("component 21", msgs[0])
        self.assertIn("component 22", msgs[1])

    def test_reset_log_state_logs_again(self) -> None:
        with _env(self.key(), allow_clear=False):
            with self.assertLogs(LOGGER_NAME, level="ERROR") as cm:
                sb.decrypt_secret(TOKEN, context="component 23")
                sb.reset_log_state()
                sb.decrypt_secret(TOKEN, context="component 23")
        self.assertEqual(len(cm.records), 2)


# ── one-call read for P2's config view ────────────────────────────────────


class ReadSecretTests(_Base):
    def test_three_states(self) -> None:
        k = self.key()
        with _env(k):
            stored = self.encrypt()
            self.assertEqual(sb.read_secret(stored, context="c"), sb.SecretRead(sb.READABLE, TOKEN))
            self.assertEqual(sb.read_secret(TOKEN, context="c"), sb.SecretRead(sb.READABLE, TOKEN))
            self.assertEqual(sb.read_secret(None, context="c"), sb.SecretRead(sb.ABSENT, None))
            self.assertTrue(sb.is_readable(stored, context="c"))
        with _env(self.key()):
            with self.assertLogs(LOGGER_NAME, level="ERROR"):
                read = sb.read_secret(stored, context="c")
            self.assertEqual(read, sb.SecretRead(sb.UNREADABLE, None))
            self.assertFalse(sb.is_readable(stored, context="c"))


# ── explicit-key functions (for the P3 scripts) ───────────────────────────


class ExplicitKeyTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        # "Without any setting present": reading the settings now fails.
        patcher = mock.patch.object(sb, "get_settings", side_effect=AssertionError("settings read"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_round_trip_and_rotation(self) -> None:
        old, new = self.key(), self.key()
        stored = sb.encrypt_with_keys(TOKEN, [old])
        self.remember(stored)
        self.assertTrue(stored.startswith(f"enc:v1:{sb.key_id(old)}:"))
        self.assertEqual(sb.decrypt_with_keys(stored, [new, old]), TOKEN)
        fresh = sb.encrypt_with_keys(TOKEN, [new, old])
        self.remember(fresh)
        self.assertEqual(sb.stored_key_id(fresh), sb.key_id(new))
        throwaway = sb.generate_throwaway_key()
        self.remember(throwaway)
        self.assertEqual(sb.decrypt_with_keys(sb.encrypt_with_keys(TOKEN, [throwaway]), [throwaway]), TOKEN)

    def test_failures_raise_secret_unreadable_without_values(self) -> None:
        k1, k2 = self.key(), self.key()
        stored = sb.encrypt_with_keys(TOKEN, [k1])
        self.remember(stored)
        damaged = stored[:-6] + ("AAAAAA" if not stored.endswith("AAAAAA") else "BBBBBB")
        self.remember(damaged)
        cases = [
            (stored, [], sb.REASON_NO_KEY, sb.key_id(k1)),
            (stored, [k2], sb.REASON_UNKNOWN_KEY, sb.key_id(k1)),
            (damaged, [k1], sb.REASON_CORRUPT, sb.key_id(k1)),
            ("enc:v1:", [k1], sb.REASON_MALFORMED, None),
            ("enc:v2:abcd1234:x", [k1], sb.REASON_UNSUPPORTED_VERSION, None),
            (TOKEN, [k1], sb.REASON_NOT_ENCRYPTED, None),
        ]
        for value, keys, reason, kid in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(sb.SecretUnreadable) as ctx:
                    sb.decrypt_with_keys(value, keys)
                exc = ctx.exception
                self.assertEqual(exc.reason, reason)
                self.assertEqual(exc.kid, kid)
                self.assertIsNone(exc.__cause__)
                self.assertTrue(exc.__suppress_context__ or exc.__context__ is None)
                text = str(exc) + repr(exc)
                for secret in (value, k1, k2, *TOKEN_PARTS, stored.rsplit(":", 1)[-1]):
                    if len(secret) > 8:
                        self.assertNotIn(secret, text)

    def test_encrypt_without_keys_raises(self) -> None:
        with self.assertRaises(ValueError):
            sb.encrypt_with_keys(TOKEN, [])

    def test_key_ids(self) -> None:
        k = self.key()
        self.assertEqual(len(sb.key_id(k)), 8)
        int(sb.key_id(k), 16)
        self.assertEqual(sb.stored_key_id(sb.encrypt_with_keys(TOKEN, [k])), sb.key_id(k))


class ReadWithKeysTests(_Base):
    """P2: `read_with_keys`, the scripts' one-call read with explicit keys
    and flag, never a settings read, never a log line (the scripts report)."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(sb, "get_settings", side_effect=AssertionError("settings read"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_states_without_settings_or_logs(self) -> None:
        k1, k2 = self.key(), self.key()
        stored = sb.encrypt_with_keys(TOKEN, [k1])
        self.remember(stored)
        cases = [
            (None, [k1], True, sb.SecretRead(sb.ABSENT, None)),
            ("  ", [k1], False, sb.SecretRead(sb.ABSENT, None)),
            (TOKEN, [], True, sb.SecretRead(sb.READABLE, TOKEN)),
            (TOKEN, [k1], False, sb.SecretRead(sb.UNREADABLE, None)),
            (stored, [k2, k1], False, sb.SecretRead(sb.READABLE, TOKEN)),
            (stored, [k2], True, sb.SecretRead(sb.UNREADABLE, None)),
            (stored, [], True, sb.SecretRead(sb.UNREADABLE, None)),
            ("enc:v1:", [k1], True, sb.SecretRead(sb.UNREADABLE, None)),
            (stored[:-6], [k1], True, sb.SecretRead(sb.UNREADABLE, None)),
        ]
        logger = logging.getLogger(LOGGER_NAME)
        with mock.patch.object(logger, "error") as error, mock.patch.object(logger, "warning") as warning:
            for value, keys, allow_clear, expected in cases:
                with self.subTest(value=(value or "")[:10], allow_clear=allow_clear):
                    self.assertEqual(sb.read_with_keys(value, keys, allow_clear=allow_clear), expected)
        error.assert_not_called()
        warning.assert_not_called()


# ── the cipher: AES-256-GCM (D2, owner 2026-12-09) ─────────────────────────


class AesGcmTests(_Base):
    """The stored value is AES-256-GCM: url-safe base64 of nonce (12) ||
    ciphertext || tag (16), the `enc:v1:<kid>:` prefix as associated data.
    Checked against `cryptography`'s AESGCM directly, not through the
    helper, so a change of algorithm, key size, layout or associated data
    fails here."""

    def _blob(self, stored: str) -> bytes:
        import base64

        token = stored.rsplit(":", 1)[-1]
        return base64.urlsafe_b64decode(token)

    def test_the_value_is_aes_256_gcm_with_the_prefix_as_associated_data(self) -> None:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        k = self.key()
        stored = sb.encrypt_with_keys(TOKEN, [k])
        self.remember(stored, stored.rsplit(":", 1)[-1])
        blob = self._blob(stored)
        self.assertEqual(len(blob), 12 + len(TOKEN.encode()) + 16)
        key_bytes = decode_encryption_key(k)
        self.assertEqual(len(key_bytes), 32, "AES-256")
        prefix = f"enc:v1:{sb.key_id(k)}:"
        self.assertTrue(stored.startswith(prefix))
        clear = AESGCM(key_bytes).decrypt(blob[:12], blob[12:], prefix.encode("ascii"))
        self.assertEqual(clear.decode(), TOKEN)

    def test_a_value_moved_under_another_kid_is_unreadable(self) -> None:
        k1, k2 = self.key(), self.key()
        stored = sb.encrypt_with_keys(TOKEN, [k1])
        moved = stored.replace(f":{sb.key_id(k1)}:", f":{sb.key_id(k2)}:", 1)
        self.remember(stored, moved)
        # Both keys configured: only the associated data can refuse it.
        with self.assertRaises(sb.SecretUnreadable) as ctx:
            sb.decrypt_with_keys(moved, [k1, k2])
        self.assertEqual(ctx.exception.reason, sb.REASON_CORRUPT)
        self.assertEqual(sb.decrypt_with_keys(stored, [k2, k1]), TOKEN)

    def test_every_value_gets_a_fresh_nonce(self) -> None:
        k = self.key()
        nonces = {self._blob(sb.encrypt_with_keys(TOKEN, [k]))[:12] for _ in range(20)}
        self.assertEqual(len(nonces), 20)

    def test_a_fernet_value_is_unreadable(self) -> None:
        # The format used before 2026-12-09 (never stored on a real DB):
        # under the same prefix it fails like any damaged value.
        from cryptography.fernet import Fernet

        k = self.key()
        fernet = Fernet(k.encode()).encrypt(TOKEN.encode()).decode()
        stored = f"enc:v1:{sb.key_id(k)}:{fernet}"
        self.remember(fernet, stored)
        with self.assertRaises(sb.SecretUnreadable) as ctx:
            sb.decrypt_with_keys(stored, [k])
        self.assertEqual(ctx.exception.reason, sb.REASON_CORRUPT)

    def test_short_or_non_base64_values_are_corrupt_not_errors(self) -> None:
        k = self.key()
        kid = sb.key_id(k)
        for token in ("QUJD", "!!!!", "a", "A" * 40):
            with self.subTest(token=token[:6]):
                with self.assertRaises(sb.SecretUnreadable) as ctx:
                    sb.decrypt_with_keys(f"enc:v1:{kid}:{token}", [k])
                self.assertEqual(ctx.exception.reason, sb.REASON_CORRUPT)

    def test_key_format(self) -> None:
        import base64

        k = sb.generate_throwaway_key()
        self.remember(k)
        self.assertEqual(len(k), 44)
        self.assertTrue(k.endswith("="))
        self.assertEqual(len(decode_encryption_key(f"  {k} ")), 32)
        bad_keys = {
            "AES-128 size": base64.urlsafe_b64encode(b"k" * 16).decode(),
            "AES-192 size": base64.urlsafe_b64encode(b"k" * 24).decode(),
            "no padding": k[:-1],
            "standard alphabet": base64.b64encode(b"\xfb" * 32).decode(),
            "33 bytes": base64.urlsafe_b64encode(b"k" * 33).decode(),
        }
        for name, bad in bad_keys.items():
            with self.subTest(name):
                self.remember(bad)
                with self.assertRaises(ValueError) as ctx:
                    decode_encryption_key(bad)
                self.assertNotIn(bad, str(ctx.exception))
                with _env(bad), self.assertRaises(ValidationError) as settings_ctx:
                    Settings()
                self.assertNotIn(bad, str(settings_ctx.exception))
                self.assertIn("AES-256", str(settings_ctx.exception))


if __name__ == "__main__":
    unittest.main()
