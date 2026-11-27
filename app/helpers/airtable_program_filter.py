"""
Program filter for Airtable components: does a row's program field name one
of the viewer's programs? (plan_airtable_program_filter_2026-11-25.md §4.2)

Pure, no DB and no Airtable. Who holds which programs is computed by
`app/services/program_access_service.py`; this module only compares a cell
value with a set of already-normalized names.

Deliberately NOT part of `airtable_personalize.py`: that module is a
line-for-line port of an Airtable formula and must stay identical to its
twin (landmine L4). The program filter has no formula twin that decides
visibility. The live path's formula clause (PF-3, §4.5) is only a coarse
pre-filter; `program_match` here is the only thing that decides.

Matching rules (D5, D6, A4):

* Names are compared WHOLE, after `normalize_program` (Unicode NFC,
  invisible zero-width/BOM/soft-hyphen characters removed, every run of
  whitespace including non-breaking spaces collapsed to one space, trimmed,
  casefolded). "AI" never matches "AI Lab". No aliases, no fuzzy
  matching, accents are kept ("Educacion" does not match "Educación").
* **String** values (single line text, long text, single select, formula,
  rollup): comma, semicolon, pipe and new line (any Unicode line break) are
  all separators. Both the
  cell and each name go through the same conversion, so a program whose own
  name contains a comma still matches a cell that names it.
* **List** values (multi select, lookup): each element is compared whole,
  never split, so an element "AI, Data" does not match program "AI". Empty
  and non-string elements are ignored.
* Anything else (None, number, bool, dict such as a formula error): no match.
* Rich long text comes back as markdown, so when nothing matched, a leading
  bullet (`-`, `*`, `•`, `1.`) is stripped from each entry and the match is
  tried once more. Names are not otherwise cleaned.

Known limit: a single select arrives as a plain string, so an option
literally named "A, B" would also match program "B". No such program exists.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable

# D6: comma, semicolon, pipe, new line. "New line" is every line break
# `str.splitlines` knows, not only \r and \n: U+2028/U+2029/U+0085 and the
# \v \f \x1c-\x1e breaks are also whitespace to `\s`, so without this they
# would silently JOIN two lines into one entry ("AI Bio" -> "ai bio").
_SEPARATORS = re.compile("[,;|\n\r\v\f\x1c\x1d\x1e\x85  ]")

# Python's `\s` on str is Unicode aware: it covers NBSP (U+00A0), the other
# Zs spaces and tabs, which is what "collapse all whitespace" needs.
_WHITESPACE = re.compile(r"\s+")

# Invisible format characters that pasted text often carries and that `\s`
# does NOT match: zero width space, word joiner, BOM, soft hyphen. Removed,
# not turned into a space, so "AI​" is "ai". Not fuzzy matching: a
# reader can't see them, so a cell and a scope name that look identical
# must compare equal. ZWJ/ZWNJ (U+200C/U+200D) are kept, since they change
# how some scripts and emoji read.
_INVISIBLE = re.compile("[​⁠﻿­]")

# A leading markdown/list bullet on one entry, tried only as a fallback.
# Symbol bullets may be glued to the name ("•AI"); a numbered bullet needs
# the space after it, so a name like "2.0 Fund" is never cut to "0 fund".
_LEADING_BULLET = re.compile(r"^(?:[-*•]\s*|\d+\.\s+)")

# Joins entries inside a haystack/needle. U+001F is whitespace to `\s`, so
# `normalize_program` turns any copy of it in a cell or a name into a space:
# it can only ever appear as the delimiter itself, never create a false
# boundary inside an entry.
_DELIM = "\x1f"


@dataclass(frozen=True)
class ProgramAccess:
    """What one viewer may see through a program filter.

    `unrestricted`: holds All Scopes (D2, A6), so the program filter does
    not apply at all, rows with an empty or unknown program included.
    `names`: the normalized names (`normalize_program`) of every program and
    cluster scope the viewer reaches. Empty means zero rows (A1).
    """

    unrestricted: bool = False
    names: frozenset[str] = field(default_factory=frozenset)


def normalize_program(text: Any) -> str:
    """Canonical form of one program name or one cell entry.

    NFC, invisible format characters removed (`_INVISIBLE`), whitespace
    collapsed to one space, trimmed, casefolded. NFC is applied again after
    casefolding, since casefolding can leave a string that is no longer
    composed. Non-strings normalize to "".
    """
    if not isinstance(text, str):
        return ""
    result = unicodedata.normalize("NFC", text)
    result = _INVISIBLE.sub("", result)
    result = _WHITESPACE.sub(" ", result).strip()
    return unicodedata.normalize("NFC", result.casefold())


def _cell_parts(text: str, *, bullets: bool) -> list[tuple[str, str, str]]:
    """Every part of a string cell between D6 separators, as
    `(raw, entry, bulletless)`: the raw text, its normalized form, and,
    only when `bullets` is asked for, its normalized form with a leading
    bullet stripped ("" when nothing is left; always "" without `bullets`,
    so `program_match`'s first pass, the hot path, does no extra work).
    The ONE place a cell is split, shared by `program_match` (through
    `_entries`) and `program_unmatched_entries`, so both always agree."""
    out: list[tuple[str, str, str]] = []
    for part in _SEPARATORS.split(text):
        entry = normalize_program(part)
        bulletless = (
            normalize_program(_LEADING_BULLET.sub("", entry)) if bullets and entry else ""
        )
        out.append((part, entry, bulletless))
    return out


def _entries(text: str, *, strip_bullets: bool = False) -> list[str]:
    """Split on the D6 separators, normalize each part, drop empty ones."""
    out: list[str] = []
    for _raw, entry, bulletless in _cell_parts(text, bullets=strip_bullets):
        if strip_bullets:
            entry = bulletless
        if entry:
            out.append(entry)
    return out


def _bounded(entries: Iterable[str]) -> str:
    return _DELIM + _DELIM.join(entries) + _DELIM


@lru_cache(maxsize=256)
def _prepared(names: frozenset[str]) -> tuple[frozenset[str], tuple[str, ...]]:
    """The name set made safe for both paths, cached per set (one viewer's
    set is reused for every row of a request):

    * every name re-normalized, blanks dropped, for the list path, so a
      caller passing raw scope names gets the same answer on a list as on a
      string (normalizing twice is a no-op);
    * each name through the same separator conversion as a cell, bounded by
      the delimiter on both sides, for the string path.
    """
    whole: set[str] = set()
    needles: list[str] = []
    for name in names:
        normalized = normalize_program(name)
        if not normalized:
            continue
        whole.add(normalized)
        parts = _entries(normalized)
        if parts:
            needles.append(_bounded(parts))
    return frozenset(whole), tuple(needles)


def _string_match(text: str, names: frozenset[str]) -> bool:
    _whole, needles = _prepared(names)
    if not needles:
        return False
    haystack = _bounded(_entries(text))
    if any(needle in haystack for needle in needles):
        return True
    # Long text fallback: rich text arrives as markdown bullets.
    stripped = _bounded(_entries(text, strip_bullets=True))
    if stripped == haystack:
        return False
    return any(needle in stripped for needle in needles)


def program_match(value: Any, names: frozenset[str] | set[str]) -> bool:
    """Does `value` (one cell of the program field) name at least one of
    `names`? `ProgramAccess.names` is already normalized; raw names work too,
    since they are normalized again here (cached).

    Fail closed: an empty name set, or a value of any other shape, is False.
    The caller decides beforehand whether the filter applies at all
    (`ProgramAccess.unrestricted`, `resolve_program_gate`).
    """
    if not names:
        return False
    name_set = names if isinstance(names, frozenset) else frozenset(names)

    if isinstance(value, str):
        return _string_match(value, name_set)

    if isinstance(value, (list, tuple)):
        whole, _needles = _prepared(name_set)
        for element in value:
            if not isinstance(element, str):
                continue
            entry = normalize_program(element)
            if entry and entry in whole:
                return True
        return False

    return False


# ── Field types the filter can use (D7, plan §5.3, PF-4) ─────────────────

# Airtable field types (pyairtable 3.4 `FieldType` values) whose cells are
# names: text and selects. Rich text is long text with formatting.
PROGRAM_FILTER_TEXT_TYPES = frozenset(
    {"singleSelect", "multipleSelects", "singleLineText", "multilineText", "richText"}
)
# Computed types, offered only when their result is one of the text types
# (owner, 2026-11-26: a rollup summing amounts must not be offered). Formula
# and rollup with no result type in the schema are offered (it can't be
# told); a lookup needs a known text or select result (plan §5.3).
_RESULT_OPTIONAL_TYPES = frozenset({"formula", "rollup"})
_LOOKUP_TYPE = "multipleLookupValues"


def _result_type(field_schema: Any) -> str | None:
    """`options.result.type` of a computed field (pyairtable models, or a
    plain dict as some test fakes pass), or None when absent."""
    options = getattr(field_schema, "options", None)
    if isinstance(options, dict):
        result = options.get("result")
    else:
        result = getattr(options, "result", None)
    if isinstance(result, dict):
        kind = result.get("type")
    else:
        kind = getattr(result, "type", None)
    return str(getattr(kind, "value", kind)) if kind is not None else None


def program_filter_field_usable(field_schema: Any) -> bool:
    """Can the program filter use this Airtable field (D7)? Text and
    selects; formula, rollup and lookup by their result type. Linked
    records and every other type: no."""
    kind = getattr(field_schema, "type", None)
    if kind is None:
        return False
    kind = str(getattr(kind, "value", kind))
    if kind in PROGRAM_FILTER_TEXT_TYPES:
        return True
    if kind in _RESULT_OPTIONAL_TYPES or kind == _LOOKUP_TYPE:
        result = _result_type(field_schema)
        if result is None:
            return kind in _RESULT_OPTIONAL_TYPES
        return result in PROGRAM_FILTER_TEXT_TYPES
    return False


# ── Unrecognized names (plan §5.3, PF-4) ─────────────────────────────────

# How many unmatched entries the editor preview lists by name.
UNMATCHED_SAMPLE_LIMIT = 20
# Longest shown entry: a long text field holding sentences would otherwise
# send up to 20 whole paragraphs to the panel.
UNMATCHED_DISPLAY_MAX_CHARS = 100


def _shown(text: str) -> str:
    if len(text) <= UNMATCHED_DISPLAY_MAX_CHARS:
        return text
    return text[:UNMATCHED_DISPLAY_MAX_CHARS].rstrip() + "..."


@lru_cache(maxsize=64)
def _needle_parts(
    names: frozenset[str],
) -> tuple[frozenset[str], frozenset[tuple[str, ...]], tuple[int, ...]]:
    """`_prepared(names)` as entry sequences: the whole names (list path),
    each string-path needle split back into its entries, and the distinct
    needle lengths. Derived from `_prepared`'s own needles, so a name is
    split exactly as `program_match` splits it."""
    whole, needles = _prepared(names)
    parts = frozenset(tuple(needle[1:-1].split(_DELIM)) for needle in needles)
    return whole, parts, tuple(sorted({len(p) for p in parts}))


def _covered(
    seq: list[tuple[int, str]],
    parts: frozenset[tuple[str, ...]],
    lengths: tuple[int, ...],
) -> set[int]:
    """Indexes of the cell parts that belong to a match: a run of
    CONSECUTIVE entries equal to one name's entries. That is exactly the
    delimiter-bounded substring test of `_string_match`, so a name with a
    separator in it ("Arts, Culture") covers both of its entries."""
    entries = [entry for _index, entry in seq]
    covered: set[int] = set()
    for start in range(len(entries)):
        for length in lengths:
            end = start + length
            if end <= len(entries) and tuple(entries[start:end]) in parts:
                covered.update(index for index, _entry in seq[start:end])
    return covered


def _cell_unmatched(
    value: Any,
    whole: frozenset[str],
    parts: frozenset[tuple[str, ...]],
    lengths: tuple[int, ...],
) -> list[tuple[str, str]]:
    """`(shown text, dedupe key)` of every entry of one cell that no name
    covers, in cell order. An entry is covered when it is part of a match
    of `program_match`'s string pass, or of its bullet-stripped pass (rich
    long text). A bulleted entry is shown and keyed WITHOUT its bullet, so
    "- Ghost" in one cell and "Ghost" in another are one name. Lists: each
    element whole. Other shapes (None, numbers, booleans, objects) and empty
    entries are never reported."""
    out: list[tuple[str, str]] = []
    if isinstance(value, str):
        cell = _cell_parts(value, bullets=True)
        plain = [(i, entry) for i, (_raw, entry, _b) in enumerate(cell) if entry]
        bulletless = [(i, b) for i, (_raw, _entry, b) in enumerate(cell) if b]
        covered = _covered(plain, parts, lengths) | _covered(bulletless, parts, lengths)
        for index, entry in plain:
            if index in covered:
                continue
            raw, _entry, stripped = cell[index]
            shown = raw.strip()
            if stripped and stripped != entry:
                shown = _LEADING_BULLET.sub("", shown).strip() or shown
                entry = stripped
            out.append((shown, entry))
        return out
    if isinstance(value, (list, tuple)):
        for element in value:
            if not isinstance(element, str):
                continue
            entry = normalize_program(element)
            if entry and entry not in whole:
                out.append((element.strip(), entry))
    return out


def program_unmatched_entries(
    values: Iterable[Any],
    names: frozenset[str] | set[str],
    *,
    limit: int = UNMATCHED_SAMPLE_LIMIT,
) -> tuple[list[str], int]:
    """Entries of the program field's cells (`values`, one per row) that
    match none of `names` (raw or normalized; the caller passes EVERY
    program and cluster scope name, not one viewer's).

    Agrees with `program_match` entry by entry: an entry is reported exactly
    when `program_match` with `names` would reject it as a cell of its own,
    except that entries forming a multi-entry name together ("Arts" and
    "Culture" for a program "Arts, Culture") are covered as a run, as
    `program_match` matches them.

    Returns `(shown, count)`: up to `limit` entries as they appear in the
    cells (trimmed, a leading bullet removed, cut to
    `UNMATCHED_DISPLAY_MAX_CHARS` with "..."), deduplicated by normalized
    form (bullet-less for bulleted entries), in first-seen order; `count` is
    the number of distinct unmatched entries."""
    name_set = names if isinstance(names, frozenset) else frozenset(names)
    whole, parts, lengths = _needle_parts(name_set)
    shown: list[str] = []
    seen: set[str] = set()
    for value in values:
        for text, key in _cell_unmatched(value, whole, parts, lengths):
            if key in seen:
                continue
            seen.add(key)
            if len(shown) < limit:
                shown.append(_shown(text))
    return shown, len(seen)


def resolve_program_gate(*, enabled: bool, column: str | None) -> bool:
    """True when the request is BLOCKED (A3): the program filter is on but no
    field is chosen. The caller must then return zero rows for everyone, All
    Scopes holders included, and must not read the cache. False when the
    filter is off, or on with a field."""
    if not enabled:
        return False
    return not (column or "").strip()
