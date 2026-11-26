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


def _entries(text: str, *, strip_bullets: bool = False) -> list[str]:
    """Split on the D6 separators, normalize each part, drop empty ones."""
    out: list[str] = []
    for part in _SEPARATORS.split(text):
        entry = normalize_program(part)
        if strip_bullets and entry:
            entry = normalize_program(_LEADING_BULLET.sub("", entry))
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


def resolve_program_gate(*, enabled: bool, column: str | None) -> bool:
    """True when the request is BLOCKED (A3): the program filter is on but no
    field is chosen. The caller must then return zero rows for everyone, All
    Scopes holders included, and must not read the cache. False when the
    filter is off, or on with a field."""
    if not enabled:
        return False
    return not (column or "").strip()
