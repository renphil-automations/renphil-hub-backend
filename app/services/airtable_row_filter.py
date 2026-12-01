"""
Per-viewer row filtering for the Airtable components (Table, Metric, Chart).

One `RowFilter` carries everything that decides which rows ONE viewer may
see: the email filter ("Personalize Results": `personalizeEnabled`,
`personalizeColumn`, the caller's email) and the program filter
(`programFilterEnabled`, `programFilterColumn`, the caller's
`ProgramAccess`). plan_airtable_program_filter_2026-11-25.md §4.4.

It owns the two operations every row path used to repeat inline:

* `blocked()`: fail closed BEFORE the cache or Airtable is touched. The email
  half is exactly `airtable_personalize.resolve_personalize_gate`; the
  program half is `resolve_program_gate` (A3: on with no field blocks
  everyone, All Scopes holders included) plus "on but no access was
  computed", which can only be a caller bug and must never serve rows.
* `apply(rows)`: keep only the rows this viewer may see. The email half is
  exactly the old `personalize_match` loop (`airtable_personalize.py` stays
  untouched, it is the formula twin, L4). The program half keeps a row only
  if `program_match(row[column], access.names)`, unless the viewer holds
  All Scopes (D2). With both on, a row must pass both (D3, AND).

Pure: no DB, no Airtable, no cache. Who holds which programs is computed by
`program_access_service.program_access_for_user` in the router.

The live path (§4.5) cannot run `apply` before Airtable answers, so it also
gets `program_coarse_clause`: a formula pre-filter that only ever narrows
what is FETCHED and never decides visibility (Python still runs `apply`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from app.helpers import airtable_formulas as af
from app.helpers import airtable_personalize as ap
from app.helpers.airtable_program_filter import (
    ProgramAccess,
    normalize_program,
    program_match,
    resolve_program_gate,
)


# `blocked_reason` on a widget response when the program filter's saved field
# no longer exists in the Airtable table (renamed or deleted). Owner
# decision 2026-11-26 (PF-3 review): blocked for EVERYONE, All Scopes holders
# included, like A3, so the people who can fix it notice; the editor sees a
# specific message (PF-5). Replaces plan §2 "Related case".
PROGRAM_FIELD_MISSING = "program_field_missing"


def program_cache_column(enabled: bool, column: str | None) -> str | None:
    """The program field as it enters the Table cache key and the cache walk
    (§4.6): the trimmed column when the filter is on and has a field, else
    None. The ONE place this is decided, so every reader and every warmer
    builds the same key (plan_warm_key_divergence_2026-08-14.md). None means
    the key is byte-identical to the key before the program filter existed.
    """
    if not enabled:
        return None
    name = (column or "").strip()
    return name or None


@dataclass(frozen=True)
class ProgramFilter:
    """One component's program filter settings plus the viewer's access.

    `access` is None only when nobody computed it; with `enabled` that is a
    blocked request (fail closed), never "no filter".
    """

    enabled: bool = False
    column: str | None = None
    access: ProgramAccess | None = None

    @classmethod
    def from_config(
        cls, config: dict[str, Any] | None, access: ProgramAccess | None
    ) -> "ProgramFilter | None":
        """Read the stored settings (`bundle.config`). None when the filter
        is off, so callers can pass the result straight through."""
        config = config or {}
        if not bool(config.get("programFilterEnabled")):
            return None
        return cls(
            enabled=True,
            column=config.get("programFilterColumn"),
            access=access,
        )

    @property
    def cache_column(self) -> str | None:
        return program_cache_column(self.enabled, self.column)


@dataclass(frozen=True)
class RowFilter:
    """Everything that decides which rows one viewer sees. See the module
    docstring."""

    personalize_enabled: bool = False
    personalize_column: str | None = None
    caller_email: str = ""
    program: ProgramFilter | None = None

    # ── construction ────────────────────────────────────────────────────
    @classmethod
    def build(
        cls,
        *,
        personalize_enabled: bool,
        personalize_column: str | None,
        caller_email: str | None,
        program_filter: ProgramFilter | None = None,
    ) -> "RowFilter":
        return cls(
            personalize_enabled=bool(personalize_enabled),
            personalize_column=personalize_column,
            caller_email=caller_email or "",
            program=program_filter if program_filter and program_filter.enabled else None,
        )

    # ── program helpers ─────────────────────────────────────────────────
    @property
    def program_enabled(self) -> bool:
        return self.program is not None and self.program.enabled

    @property
    def program_column(self) -> str | None:
        """The trimmed program field when the filter is on, else None."""
        if not self.program_enabled:
            return None
        return program_cache_column(True, self.program.column)

    @property
    def program_active(self) -> bool:
        """The program filter actually removes rows for THIS viewer: on, and
        the viewer does not hold All Scopes (D2). Only meaningful once
        `blocked()` is False."""
        if not self.program_enabled:
            return False
        access = self.program.access
        return access is None or not access.unrestricted

    @property
    def program_names(self) -> frozenset[str]:
        if not self.program_enabled or self.program.access is None:
            return frozenset()
        return self.program.access.names

    @property
    def program_has_no_names(self) -> bool:
        """Active and the viewer reaches no program at all: zero rows, a
        normal empty result (A1), never a call to Airtable on the live path."""
        return self.program_active and not self.program_names

    @property
    def program_cache_column(self) -> str | None:
        """What the Table cache key and the cache walk carry (§4.6). Viewer
        independent: All Scopes holders and restricted viewers share one
        entry, so it depends only on the component's settings."""
        return self.program_column

    # ── gate ────────────────────────────────────────────────────────────
    def personalize_blocked(self) -> bool:
        return ap.resolve_personalize_gate(
            personalize_enabled=self.personalize_enabled,
            personalize_column=self.personalize_column,
            email=self.caller_email,
        )

    def program_blocked(self) -> bool:
        if not self.program_enabled:
            return False
        if resolve_program_gate(enabled=True, column=self.program.column):
            return True
        # On, with a field, but nobody computed the viewer's access: a caller
        # bug. Fail closed rather than read it as "no filter".
        return self.program.access is None

    def blocked(self) -> bool:
        """True: return zero rows with the blocked flag, and do not read the
        cache or call Airtable."""
        return self.personalize_blocked() or self.program_blocked()

    def blocked_by(self) -> str:
        """Which filter blocked, for log lines only."""
        if self.personalize_blocked():
            return "personalization"
        if self.program_blocked():
            return "program filter"
        return "no filter"

    # ── filtering ───────────────────────────────────────────────────────
    def program_row_ok(self, row: dict[str, Any]) -> bool:
        if not self.program_active:
            return True
        return program_match(row.get(self.program_column), self.program_names)

    def apply(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The rows this viewer may see, in their original order. Callers
        check `blocked()` first; `apply` on a blocked filter returns []."""
        if self.blocked():
            return []
        if self.personalize_enabled:
            column = self.personalize_column
            email = self.caller_email
            rows = [row for row in rows if ap.personalize_match(row.get(column), email)]
        if self.program_active:
            names = self.program_names
            if not names:
                return []
            column = self.program_column
            rows = [row for row in rows if program_match(row.get(column), names)]
        return rows

    def apply_program_only(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The program half alone, for the live path, where the email half
        already ran inside Airtable's formula."""
        if not self.program_active:
            return rows
        names = self.program_names
        if not names:
            return []
        column = self.program_column
        return [row for row in rows if program_match(row.get(column), names)]

    # ── live path (§4.5) ────────────────────────────────────────────────
    def program_live_clause(self) -> str | None:
        """The coarse formula pre-filter for the live path, or None for "no
        clause" (fetch unnarrowed; Python still decides). Raises
        `FormulaFieldError` for an unusable field name; the live path treats
        that as blocked."""
        if not self.program_active:
            return None
        return program_coarse_clause(self.program_column or "", self.program_names)

    def fetch_columns(
        self, selected_columns: list[str] | None, *, with_email_field: bool = False
    ) -> list[str] | None:
        """The Airtable `fields` projection for a live fetch: the admin's
        selection plus the program field whenever the program filter is on
        and the admin didn't select it. None (= every field) stays None. The
        caller strips the extra column from the response.

        `with_email_field` (a read by field ID, plan_airtable_field_ids F10):
        the email filter's field is added too, so `apply` can check each row
        in Python; without it (the name path) the request is as before.

        Added for All Scopes holders too, who don't need its value: naming
        the field is what makes Airtable reject the read when the field was
        renamed or deleted, so the widget is blocked for everyone
        (`PROGRAM_FIELD_MISSING`) instead of only for restricted viewers."""
        if not selected_columns:
            return None
        columns = list(selected_columns)
        extra = self.program_column
        if extra and extra not in columns:
            columns.append(extra)
        if with_email_field and self.personalize_enabled:
            email_column = self.personalize_column
            if email_column and email_column not in columns:
                columns.append(email_column)
        return columns


# ══════════════════════════════════════════════════════════════════════
#   Coarse live clause (§4.5)
#
#   Airtable's formula language can't compare multi select options whole or
#   reproduce `normalize_program`, so the live path asks Airtable only for
#   rows whose field CONTAINS every word of at least one of the viewer's
#   names, then `program_match` decides. The clause must never drop a row
#   `program_match` would accept. Why it can't:
#
#   * Names are ASCII here (any non-ASCII name: no clause at all). A row is
#     accepted only if one entry of the cell, normalized, EQUALS a name (or
#     the name's own separator-split parts, consecutively). So the
#     normalized entry is the name's ASCII text, and every ASCII letter or
#     digit run of the name (a "word") appears in it.
#   * The clause looks for each word, as a substring, in `LOWER({col} & '')`:
#     the raw cell coerced to text (an array is joined with commas, so every
#     element is in it) and lowercased. Normalization's other steps only
#     ever ADD or move characters that are not ASCII letters or digits
#     (whitespace collapse, separator split, bullet strip), so the raw text
#     still holds every word, as long as no character between two letters
#     of a word was REMOVED by normalization, or turned INTO letters.
#   * The characters that can do that are a short, fixed list: the
#     invisible ones `normalize_program` removes (zero width space etc.),
#     and the few whose NFC or casefold form contains ASCII letters or
#     digits (ß -> ss, the ﬁ ligatures, the Kelvin sign...).
#     `_DANGER_CHARS` holds exactly that list (a test recomputes it over
#     all of Unicode). A cell containing any of them is let through by its
#     own `OR` branch, so Python sees it.
#
#   Uses only FIND, LOWER and `& ''`, the same functions the email clause
#   already runs in production. Over-long formulas fall back to POST
#   (`_list_records_page`).
# ══════════════════════════════════════════════════════════════════════

# Every non-ASCII character c for which the ASCII words of
# `normalize_program("x" + c + "x")` differ from the ASCII words of the raw
# text lowercased (by Python, or by an ASCII-only LOWER). Some entries are
# harmless over-inclusions (a combining mark that composes with the letter
# before it makes the entry non-ASCII, so it can never equal a name); being
# in this list only stops the clause from narrowing such a cell.
# `tests.test_airtable_program_filter_paths` recomputes the list over all
# of Unicode (`test_danger_chars_are_complete`) and fails if it is ever
# incomplete for the running Python's Unicode tables (15.1 at writing).
_DANGER_CHARS: tuple[str, ...] = (
    "­",  # soft hyphen (removed)
    "ß",  # ß -> ss
    "İ",  # İ
    "ŉ",  # ŉ
    "ſ",  # ſ -> s
    "̇",  # combining dot above
    "̈",  # combining diaeresis
    "̈́",  # combining greek dialytika tonos
    "ẚ",  # ẚ
    "ẞ",  # ẞ -> ss
    "​",  # zero width space (removed)
    "⁠",  # word joiner (removed)
    "K",  # Kelvin sign -> k
    "ﬀ",  # ﬀ -> ff
    "ﬁ",  # ﬁ -> fi
    "ﬂ",  # ﬂ -> fl
    "ﬃ",  # ﬃ -> ffi
    "ﬄ",  # ﬄ -> ffl
    "ﬅ",  # ﬅ -> st
    "ﬆ",  # ﬆ -> st
    "﻿",  # BOM / zero width no-break space (removed)
)

_WORD = re.compile(r"[a-z0-9]+")


def _is_ascii(text: str) -> bool:
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        return False
    return True


def program_coarse_clause(column: str, names: Iterable[str]) -> str | None:
    """`OR` over the viewer's names of "the field contains every word of the
    name", ignoring case and spacing, plus one branch per `_DANGER_CHARS`
    character. See the block comment above for why it never drops a row
    `program_match` accepts.

    Returns None (no clause: fetch unnarrowed) when there are no names, when
    any name has non-ASCII characters (§4.5), or when a name has no ASCII
    letter or digit at all (it would match on punctuation alone, which the
    word test can't express). Raises `airtable_formulas.FormulaFieldError`
    for an unusable field name.
    """
    field = af.validate_field_name(column)
    prepared = sorted({normalize_program(name) for name in names} - {""})
    if not prepared:
        return None
    if any(not _is_ascii(name) for name in prepared):
        return None

    haystack = f"LOWER({af.field_ref(field)} & '')"
    branches: list[str] = []
    for name in prepared:
        words = list(dict.fromkeys(_WORD.findall(name)))
        if not words:
            return None
        branches.append(
            af.AND(*(f"FIND('{af.escape(word)}', {haystack}) > 0" for word in words))
        )

    raw = f"({af.field_ref(field)} & '')"
    for char in _DANGER_CHARS:
        branches.append(f"FIND('{af.escape(char)}', {raw}) > 0")

    return af.OR(*branches)
